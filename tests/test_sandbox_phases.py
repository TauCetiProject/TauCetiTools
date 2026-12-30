"""The sandboxed build's phases, run one per workflow step, behave as the single invocation did."""
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'tauceti_tools/assets/scripts/sandbox-build.sh'
WORKFLOW = ROOT / '.github/workflows/pr-build.yml'

STUB = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
with open(os.environ['CALLS'], 'a') as f:
    f.write(json.dumps([name, *sys.argv[1:], 'cache=' + os.environ.get('LAKE_ARTIFACT_CACHE', ''),
                        'rayon=' + os.environ.get('RAYON_NUM_THREADS', '')]) + '\\n')
def status(key):
    return int(os.environ.get(key, '0'))
if name == 'lake':
    if sys.argv[1] == 'build':
        if '-o' in sys.argv:
            Path(sys.argv[sys.argv.index('-o') + 1]).write_text('{}\\n')
        sys.stdout.write(os.environ.get('BUILD_OUTPUT', ''))
        sys.exit(status('BUILD_STATUS'))
    if sys.argv[1:3] == ['cache', 'stage']:
        sys.exit(status('STAGE_STATUS'))
    os.execvp(sys.argv[2], sys.argv[2:])
if name == 'audit-driver':
    sys.exit(status('DUPLICATE_STATUS' if '--duplicates-only' in sys.argv else 'FULL_STATUS'))
if name == 'local-axioms':
    sys.exit(status('LOCAL_STATUS'))
if name == 'lean':
    sys.exit(status('MODULE_SYSTEM_STATUS'))
'''


def phases():
    text = SCRIPT.read_text()
    return re.search(r'^PHASES=\(([^)]*)\)$', text, re.M)[1].split()


class SandboxPhases(unittest.TestCase):
    def run_sandbox(self, invocations, *, scoped=True, staging=False, cache=False, batch=False, **statuses):
        """Run sandbox-build.sh once per argument list, stopping at the first failure as the
        workflow's consecutive steps do. Returns the last status, the calls and the phase names."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ('bin', 'trusted', 'drivers', 'watchdog/bin', '.lake/tmp'):
                (root / name).mkdir(parents=True)
            scope = root / 'modules.txt'
            scope.write_text('TauCeti.Changed\n')
            (root / 'lakefile.toml').write_text('platformIndependent = true\n')
            for name, key in (('lint-env.sh', 'LINT_ENV_STATUS'), ('lint-style.sh', 'LINT_STYLE_STATUS'),
                              ('declaration-names.sh', None)):
                (root / 'trusted' / name).write_text(
                    "python3 -c 'import json, os, sys; open(os.environ[\"CALLS\"], \"a\")"
                    f".write(json.dumps([\"{name}\", *sys.argv[1:]]) + \"\\n\")' \"$@\"\n"
                    + (f'exit "${{{key}:-0}}"\n' if key else 'exit 0\n'))
            (root / 'trusted/ci_log_filter.py').write_text('import sys\nsys.stdout.write(sys.stdin.read())\n')
            (root / 'trusted/thread_exhaustion.py').write_text(
                (SCRIPT.parent / 'thread_exhaustion.py').read_text())
            # Exits with the next of the comma-separated OUTPUT_CHECK_STATUSES (0 once they run out).
            (root / 'trusted/lake_output_check.py').write_text(
                'import json, os, sys\nfrom pathlib import Path\n'
                'with open(os.environ["CALLS"], "a") as f: f.write(json.dumps(["lake_output_check", *sys.argv[1:]]) + "\\n")\n'
                'counter = Path(os.environ["CALLS"] + ".checks")\n'
                'n = int(counter.read_text()) if counter.exists() else 0\ncounter.write_text(str(n + 1))\n'
                'statuses = [s for s in os.environ.get("OUTPUT_CHECK_STATUSES", "").split(",") if s]\n'
                'sys.exit(int(statuses[n]) if n < len(statuses) else 0)\n')
            # Writes a map of PARTIAL_ENTRIES modules (default 2) to its second argument.
            (root / 'trusted/partial_outputs_map.py').write_text(
                'import json, os, sys\n'
                'with open(os.environ["CALLS"], "a") as f: f.write(json.dumps(["partial_outputs_map", *sys.argv[1:]]) + "\\n")\n'
                'n = int(os.environ.get("PARTIAL_ENTRIES", "2"))\n'
                'open(sys.argv[2], "w").write("\\n".join([json.dumps("2026-03-17")] + [json.dumps([f"{i:016x}", f"{i:016x}.ltar"]) for i in range(n)]) + "\\n")\n')
            for name in ('bin/lake', 'drivers/audit-driver', 'drivers/local-axioms',
                         'drivers/lint-env-driver', 'watchdog/bin/lean'):
                path = root / name
                path.write_text(STUB)
                path.chmod(0o755)
            # The sandbox starts from `env -i`, so nothing outside sets the leantar thread count.
            inherited = {key: value for key, value in os.environ.items() if key != 'RAYON_NUM_THREADS'}
            env = dict(inherited, PATH=str(root / 'bin') + ':' + os.environ['PATH'],
                       CALLS=str(root / 'calls.jsonl'), TAUCETI_TRUSTED_SCRIPTS=str(root / 'trusted'),
                       WATCHDOG_TOOLCHAIN=str(root / 'watchdog'),
                       LINT_DRIVER_EXE=str(root / 'drivers/lint-env-driver'),
                       AXIOMS_ONLY_MODULES=str(scope) if scoped else '',
                       LINT_ONLY_MODULES=str(scope) if scoped else '',
                       STAGE_LAKE_CACHE='1' if staging else '',
                       IS_BATCH='true' if batch else '',
                       LAKE_ARTIFACT_CACHE='true' if cache else '',
                       LAKE_RESTORE_ARTIFACTS='true' if cache else '',
                       **{key: str(value) for key, value in statuses.items()})
            status = 0
            for arguments in invocations:
                result = subprocess.run(['bash', str(SCRIPT), *arguments], cwd=root, env=env,
                                        text=True, capture_output=True)
                status = result.returncode
                if status != 0:
                    break
            calls_file = root / 'calls.jsonl'
            calls = [json.loads(line.replace(str(root), '<root>')) for line in calls_file.read_text().splitlines()] if calls_file.exists() else []
            phases_file = root / '.lake/telemetry/phases.tsv'
            names = [line.split('\t')[0] for line in phases_file.read_text().splitlines()] \
                if phases_file.exists() else []
            return status, calls, names

    def test_phase_steps_match_the_single_invocation(self):
        scenarios = [
            {}, {'scoped': False}, {'cache': True}, {'staging': True, 'scoped': False},
            {'BUILD_STATUS': 3}, {'DUPLICATE_STATUS': 7}, {'LOCAL_STATUS': 9},
            {'scoped': False, 'FULL_STATUS': 11}, {'MODULE_SYSTEM_STATUS': 4},
            {'LINT_ENV_STATUS': 5}, {'LINT_STYLE_STATUS': 6}, {'staging': True, 'STAGE_STATUS': 8},
        ]
        for scenario in scenarios:
            with self.subTest(**scenario):
                whole = self.run_sandbox([[]], **scenario)
                split = self.run_sandbox([[phase] for phase in phases()], **scenario)
                self.assertEqual(split, whole)
                if not any(key.endswith('_STATUS') for key in scenario):
                    self.assertEqual(whole[0], 0)
                    self.assertEqual(whole[2][-1], 'end')

    def test_a_build_failed_by_thread_exhaustion_exits_75(self):
        # pr-build.yml turns status 75 from the build phase into an infrastructure failure.
        unpacking = ('✖ [2/3] Unpacking TauCeti.B\nThreadPoolBuildError { kind: IOError(Os { code: 11, '
                     'kind: WouldBlock, message: "Resource temporarily unavailable" }) }\n')
        for output, expected in ((unpacking, 75), (unpacking + '✖ [3/3] Building TauCeti.C\n', 1), ('', 1)):
            with self.subTest(output=output):
                status, _, _ = self.run_sandbox([['build']], BUILD_STATUS=1, BUILD_OUTPUT=output)
                self.assertEqual(status, expected)

    def test_only_a_staged_batch_build_fails_fast(self):
        # A landing candidate stops at its first failure: the queue's repair worker builds the
        # whole library itself. Every other build reports every broken module.
        for scenario, expected in (
            ({}, False), ({'staging': True}, False), ({'batch': True}, False),
            ({'staging': True, 'batch': True}, True),
        ):
            with self.subTest(**scenario):
                _, calls, _ = self.run_sandbox([['build']], **scenario)
                builds = [call for call in calls if call[:2] == ['lake', 'build']]
                self.assertEqual(len(builds), 1)
                self.assertEqual('--fail-fast' in builds[0], expected)
                self.assertIn('--iofail', builds[0])

    def test_staged_outputs_are_checked_against_their_traces(self):
        # Batch 506 attempt 339: a truncated restored .olean.private kept its trace, so Lake trusted
        # it. A staging build checks every output and compiles the damaged modules from source.
        def run(statuses="", **scenario):
            status, calls, names = self.run_sandbox([['build']], staging=True, batch=True,
                                                    OUTPUT_CHECK_STATUSES=statuses, **scenario)
            return status, [call[:2] for call in calls if call[0] in ('lake', 'lake_output_check')], names

        build, check = ['lake', 'build'], ['lake_output_check', 'discard']
        self.assertEqual(run(), (0, [build, check], ['build', 'output-check']))
        self.assertEqual(run('3'), (0, [build, check, build, check],
                                    ['build', 'output-check', 'build', 'output-check']))
        # A rebuild that reaches further damage repairs that too, at most twice.
        self.assertEqual(run('3,3')[:2], (0, [build, check, build, check, build, check]))
        self.assertEqual(run('3,3,3')[0], 1)
        # A failed build is checked too (a damaged module can fail its dependents' compilation) and
        # keeps its own status; a check that cannot run blocks only a passing build's publication.
        self.assertEqual(run(BUILD_STATUS=5)[:2], (5, [build, check]))
        self.assertEqual(run('2')[0], 1)
        self.assertEqual(run('2', BUILD_STATUS=5)[0], 5)
        # Ordinary PR builds publish nothing and skip the check.
        _, calls, _ = self.run_sandbox([['build']], cache=True)
        self.assertNotIn('lake_output_check', [call[0] for call in calls])

    def test_a_failed_staging_build_stages_what_it_finished(self):
        # The `partial` phase maps the modules the failed build finished, checks them against their
        # traces (re-mapping after any it drops) and stages them for the unaudited scope.
        def run(statuses="", **scenario):
            scenario = {'staging': True, 'batch': True, **scenario}
            status, calls, names = self.run_sandbox([['partial']], OUTPUT_CHECK_STATUSES=statuses, **scenario)
            interesting = ('partial_outputs_map', 'lake_output_check', 'lake')
            return status, [call[:3] if call[0] == 'lake' else call[:2] for call in calls if call[0] in interesting], names

        mapped, check = ['partial_outputs_map', '.'], ['lake_output_check', 'discard']
        stage = ['lake', 'cache', 'stage']
        self.assertEqual(run(), (0, [mapped, check, stage], ['stage-partial', 'end']))
        self.assertEqual(run('3')[:2], (0, [mapped, check, mapped, check, stage]))
        self.assertEqual(run('3,3')[:2], (0, [mapped, check, mapped, check, mapped, check, stage]))
        self.assertEqual(run('3,3,3')[:2], (1, [mapped, check, mapped, check, mapped, check]))
        self.assertEqual(run('2')[:2], (1, [mapped, check]))
        self.assertEqual(run(PARTIAL_ENTRIES=0)[:2], (1, [mapped, check]))
        # Only a queue staging build: never an ordinary PR, nor an attested landing.
        self.assertEqual(run(batch=False)[:2], (2, []))
        self.assertEqual(run(staging=False)[:2], (2, []))
        self.assertNotIn('partial', phases(), 'never part of the default sequence')

    def test_only_the_build_caps_leantar_threads(self):
        # Stock Lake runs one leantar per cached module, about one per CPU at once; each one's
        # rayon pool is capped so a large guest does not start thousands of threads.
        for scenario in ({}, {'cache': True}, {'staging': True, 'batch': True}):
            with self.subTest(**scenario):
                _, calls, _ = self.run_sandbox([[]], **scenario)
                builds = [call for call in calls if call[:2] == ['lake', 'build']]
                self.assertEqual([call[-1] for call in builds], ['rayon=4'])
                others = [call for call in calls if call[0] in ('lake', 'audit-driver', 'local-axioms', 'lean')
                          and call[:2] != ['lake', 'build']]
                self.assertTrue(others)
                self.assertTrue(all(call[-1] == 'rayon=' for call in others))

    def test_every_build_saves_base_headers_before_lake_restores(self):
        # declaration-names.sh decides whether to record; it reads the base headers from the
        # cache before `lake build`, and stock Lake restores everything, with no bulk unpack.
        for scenario in ({'cache': True}, {'cache': True, 'scoped': False}, {},
                         {'cache': True, 'batch': True}, {'staging': True, 'batch': True}):
            with self.subTest(**scenario):
                _, calls, _ = self.run_sandbox([['build']], **scenario)
                names = [call[0] for call in calls]
                self.assertEqual(names[:2], ['declaration-names.sh', 'lake'])
                self.assertEqual(calls[0][1], 'save')
                self.assertEqual(calls[1][:2], ['lake', 'build'])

    def test_each_phase_runs_only_its_own_work(self):
        _, calls, names = self.run_sandbox([['lint-style']])
        self.assertEqual([call[0] for call in calls], ['lint-style.sh'])
        self.assertEqual(names, ['lint-style'])

    def test_an_attested_build_restores_without_building_and_stages_the_outputs(self):
        status, calls, names = self.run_sandbox([['build'], ['finish']], scoped=False, staging=True, cache=True,
                                                batch=True, ATTESTED_BUILD='1')
        self.assertEqual(status, 0)
        [build] = [call for call in calls if call[:2] == ['lake', 'build']]
        self.assertIn('--no-build', build)
        self.assertEqual(build[build.index('-o') + 1], '.lake/outputs.jsonl')
        self.assertIn(['lake', 'cache', 'stage', '.lake/outputs.jsonl', '.lake/publication-stage',
                       'cache=true', 'rayon='], calls)

    def test_an_attested_build_fails_when_anything_needs_building(self):
        status, calls, _ = self.run_sandbox([['build']], scoped=False, staging=True, cache=True, batch=True,
                                            ATTESTED_BUILD='1', BUILD_STATUS=3)
        self.assertEqual(status, 3)

    def test_an_attested_build_needs_the_staged_cache_and_runs_no_check(self):
        status, calls, _ = self.run_sandbox([['build']], scoped=False, ATTESTED_BUILD='1')
        self.assertEqual((status, calls), (1, []))
        for phase in ('audits', 'module-system', 'lint-env', 'lint-style'):
            with self.subTest(phase=phase):
                status, calls, _ = self.run_sandbox([[phase]], scoped=False, staging=True, batch=True,
                                                    ATTESTED_BUILD='1')
                self.assertEqual((status, calls), (2, []))

    def test_unknown_phases_run_nothing(self):
        for arguments in (['lint'], ['build', 'audits'], ['']):
            with self.subTest(arguments=arguments):
                status, calls, names = self.run_sandbox([arguments])
                self.assertEqual((status, calls, names), (2, [], []))


class WorkflowPhaseSteps(unittest.TestCase):
    def setUp(self):
        self.steps = yaml.safe_load(WORKFLOW.read_text())['jobs']['sandboxed-build']['steps']
        # The `partial` phase runs only after a failed build and is not part of the verdict.
        self.indices = [i for i, step in enumerate(self.steps)
                        if step.get('env', {}).get('SANDBOX_PHASE') not in (None, 'partial')]
        self.phase_steps = [self.steps[i] for i in self.indices]

    def test_the_partial_step_follows_a_failed_staging_build_and_never_fails_the_job(self):
        partial = [step for step in self.steps if step.get('env', {}).get('SANDBOX_PHASE') == 'partial']
        self.assertEqual(len(partial), 1)
        step, first = partial[0], self.phase_steps[0]
        self.assertEqual(step['run'], first['run'])
        self.assertEqual({k: v for k, v in step['env'].items() if k != 'SANDBOX_PHASE'},
                         {k: v for k, v in first['env'].items() if k != 'SANDBOX_PHASE'})
        self.assertIs(step['continue-on-error'], True)
        self.assertEqual(step['if'], "${{ !cancelled() && env.INFRA != '1' && env.IS_BATCH == 'true' && "
                         "env.STAGE_LAKE_CACHE == '1' && env.ATTESTED != 'true' && "
                         "steps.sandbox_build.outcome == 'failure' }}")
        self.assertNotIn('secrets.', json.dumps(step))
        # After every verdict phase and before the combined outcome, which does not read it.
        index = self.steps.index(step)
        self.assertEqual(index, self.indices[-1] + 1)
        self.assertEqual(self.steps[index + 1]['id'], 'build')

    def test_one_contiguous_step_per_phase_in_order(self):
        self.assertEqual([step['env']['SANDBOX_PHASE'] for step in self.phase_steps], phases())
        self.assertEqual(self.indices, list(range(self.indices[0], self.indices[0] + len(phases()))))
        names = [step['name'] for step in self.phase_steps]
        self.assertEqual(len(set(names)), len(names))
        self.assertEqual([name for name in names if 'Build exact candidate under bwrap' in name],
                         [names[0]])

    def test_phase_steps_share_one_sandbox_invocation_and_environment(self):
        first = self.phase_steps[0]
        self.assertIn('sandbox-build.sh "$1"\' sandbox-build "$SANDBOX_PHASE"', first['run'])
        for step in self.phase_steps:
            with self.subTest(step=step['name']):
                self.assertEqual(step['run'], first['run'])
                # An attested landing (ATTESTED) runs only the build and finish phases.
                skipped = "env.ATTESTED != 'true' && " if step['env']['SANDBOX_PHASE'] not in ('build', 'finish') else ''
                expected = ("${{ env.INFRA != '1' }}" if step is first else
                            f"${{{{ !cancelled() && env.INFRA != '1' && {skipped}(success() || "
                            "(env.IS_BATCH == 'true' && steps.sandbox_build.outcome == 'success')) }}")
                self.assertEqual(step['if'], expected)
                self.assertEqual({k: v for k, v in step['env'].items() if k != 'SANDBOX_PHASE'},
                                 {k: v for k, v in first['env'].items() if k != 'SANDBOX_PHASE'})
                self.assertNotIn('secrets.', json.dumps(step))
                self.assertNotIn('continue-on-error', step)

    def test_build_step_combines_the_phase_outcomes(self):
        build = self.steps[self.indices[-1] + 2]
        self.assertEqual(build['id'], 'build')
        ids = [step['id'] for step in self.phase_steps]
        self.assertEqual(re.findall(r'\$\{\{ steps\.(\w+)\.outcome \}\}', build['env']['OUTCOMES']), ids)
        condition = build['if'].strip()
        self.assertTrue(condition.startswith('${{ always() && ') and condition.endswith('}}'))
        self.assertEqual(sorted(set(re.findall(r'steps\.(\w+)\.outcome', condition))), sorted(ids))

        def runs(outcomes, attested=False):
            """Evaluate the step's `if` (GitHub's && || format contains) for the given outcomes."""
            expression = condition[3:-2].replace('&&', ' and ').replace('||', ' or ').replace('always()', 'True')
            expression = re.sub(r'steps\.(\w+)\.outcome', lambda m: repr(outcomes[m[1]]), expression)
            expression = expression.replace('env.ATTESTED', repr('true' if attested else 'false'))
            return eval(expression, {'contains': lambda text, item: item in text,  # noqa: S307
                                     'format': lambda text, *values: text.format(*values)})

        def combined(outcomes, attested=False):
            """The `build` step's outcome: skipped, or its script's result."""
            if not runs(dict(zip(ids, outcomes, strict=True)), attested):
                return 'skipped'
            result = subprocess.run(['bash', '-e', '-c', build['run']], capture_output=True, text=True,
                                    env=dict(os.environ, OUTCOMES=' '.join(outcomes),
                                             ATTESTED='true' if attested else 'false'))
            return 'success' if result.returncode == 0 else 'failure'

        for outcomes, expected in (
            (['success'] * 6, 'success'),
            (['success', 'failure'] + ['skipped'] * 4, 'failure'),
            (['success'] * 5 + ['failure'], 'failure'),
            (['failure'] + ['skipped'] * 5, 'failure'),
            # A cancellation that interrupts a phase, or comes between two phases.
            (['success', 'cancelled'] + ['skipped'] * 4, 'skipped'),
            (['success', 'success'] + ['skipped'] * 4, 'skipped'),
            # The build never started.
            (['skipped'] * 6, 'skipped'),
        ):
            with self.subTest(outcomes=outcomes):
                self.assertEqual(combined(outcomes), expected)
        # An attested landing: only the build and the finish run, and both must pass.
        restore_only = ['success'] + ['skipped'] * 4 + ['success']
        for outcomes, expected in (
            (restore_only, 'success'),
            (['failure'] + ['skipped'] * 5, 'failure'),
            (['success'] + ['skipped'] * 4 + ['failure'], 'failure'),
            (['success'] + ['skipped'] * 5, 'skipped'),
        ):
            with self.subTest(attested=outcomes):
                self.assertEqual(combined(outcomes, attested=True), expected)
        self.assertEqual(combined(restore_only), 'skipped', 'an ordinary run never passes on two phases')

    def test_reporting_attributes_each_phase_step(self):
        import importlib.util
        import sys
        from unittest import mock

        from tauceti_tools.collector import classify

        scripts = ROOT / 'tauceti_tools/assets/scripts'
        spec = importlib.util.spec_from_file_location('ci_daily_graphs', scripts / 'ci_daily_graphs.py')
        graphs = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, 'path', [str(scripts), *sys.path]):
            spec.loader.exec_module(graphs)
        expected = {'build': 'build', 'audits': 'audits', 'module-system': 'audits',
                    'lint-env': 'lints', 'lint-style': 'lints', 'finish': 'build'}
        for step in self.phase_steps:
            with self.subTest(step=step['name']):
                self.assertEqual(graphs.step_phase(step['name']), expected[step['env']['SANDBOX_PHASE']])
                # A failing phase step is classified from its log lines, as the single step was.
                self.assertEqual(classify.classify('failure', step['name'], ['LINT-ENV: FAIL']), 'lint-env')
        legacy = 'Build exact candidate under bwrap with workflow-pinned audits, offline'
        self.assertEqual(graphs.step_phase(legacy), 'build, audits, lints')

    def reported_classes(self, failures):
        """The class each failed step's (name, log) gets in the database: collected as the log is
        read, archived, and rebuilt from the archive."""
        import sqlite3
        from contextlib import closing
        from unittest import mock

        from tauceti_tools.collector import build_db, collect

        jobs = []
        for number, (step, log) in enumerate(failures):
            job = {'id': number, 'name': 'pr-build / sandboxed-build', 'conclusion': 'failure', 'steps': [
                {'n': 1, 'name': step, 'conclusion': 'failure',
                 'started_at': '2026-12-30T03:27:36Z', 'completed_at': '2026-12-30T03:27:55Z'}]}
            gh = mock.Mock()
            if log is None:
                gh.text.side_effect = OSError('logs expire after 90 days')
            else:
                gh.text.return_value = '\n'.join(f'2026-12-30T03:27:55.5Z {line}' for line in log)
            with mock.patch('sys.stderr'):
                jobs.append({**job, 'failure': collect.Enricher(gh, 'TauCeti').failure(job)})
        run = {'repo': 'TauCeti', 'run_id': 1, 'run_attempt': 1, 'event': 'pull_request_target',
               'trigger': 'pr', 'head_sha': 'a' * 40, 'workflow': '.github/workflows/pr-build.yml',
               'conclusion': 'failure', 'created_at': '2026-12-30T03:00:00Z', 'jobs': jobs}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with mock.patch.multiple(build_db, ROOT=root, RECORDS=root / 'records', records=lambda kind: iter(
                    [json.loads(json.dumps(run))] if kind == 'runs' else [])):
                build_db.build(root / 'ci.sqlite')
            with closing(sqlite3.connect(root / 'ci.sqlite')) as db:
                rebuilt = [row[0] for row in db.execute('SELECT failure_class FROM jobs ORDER BY job_id')]
        self.assertEqual(rebuilt, [job['failure']['class'] for job in jobs])
        return rebuilt

    def test_a_phase_failure_its_log_does_not_explain_is_reported_by_the_phase(self):
        names = {step['env']['SANDBOX_PHASE']: step['name'] for step in self.phase_steps}
        # The step that combines the outcomes starts in the second the phase ends, so its lines are read too.
        end = ['##[error]Process completed with exit code 1.',
               'sandboxed phase outcomes: success success success success failure skipped']
        # The first four logs are from TauCeti Actions jobs 162419444985, 162423049098, 162453176058 and
        # 162373162915, which was stopped at its 3000 s limit. The others are made up.
        cases = [
            ('lint-style', 'lint-style', [
                'TauCeti/Geometry/Manifold/Riemannian/Synge/LocalReplacement/Auxiliary.lean:631: '
                'line has 105 characters, more than 100', *end]),
            ('lint-style', 'lint-style', [
                'header-style: 1 source file(s) have malformed copyright headers.', *end]),
            ('lint-env', 'lint-env', [
                '::error::lint-env: 2 new violation(s); see the list above',
                'LINT-ENV: FAIL — 2 new violation(s); see the list above', *end]),
            ('audits', 'other', ['audit-driver: phase audit-import', *end]),
            ('audits', 'other', [
                'duplicate-declarations: TauCeti.a is declared in both TauCeti.A and TauCeti.B', *end]),
            ('module-system', 'audit-module-system', [
                'module-system: 1 of 9 TauCeti module(s) do not opt into the module system:', *end]),
            ('finish', 'infra-cache', ['lakefile.toml no longer sets platformIndependent = true', *end]),
            ('finish', 'infra-cache', ['error: failed to stage .lake/outputs.jsonl', *end]),
            ('build', 'lean-error', ['error: build failed', *end]),
            # A cause the log does name still wins.
            ('lint-style', 'process-killed', ['error: Lean exited with code 137', *end]),
            ('finish', 'timeout', ['error: operation timed out', *end]),
            # Without a log only the step name is left.
            ('lint-style', 'lint-style', None),
            ('lint-env', 'lint-env', None),
            ('audits', 'other', None),
            ('module-system', 'audit-module-system', None),
            ('finish', 'infra-cache', None),
            ('build', 'build-unknown', None),
        ]
        reported = self.reported_classes([(names[phase], log) for phase, _, log in cases])
        for (phase, expected, log), actual in zip(cases, reported):
            with self.subTest(phase=phase, log=log):
                self.assertEqual(actual, expected)


if __name__ == '__main__':
    unittest.main()
