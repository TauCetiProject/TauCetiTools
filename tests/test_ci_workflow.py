"""Exercise the reusable workflow's identity handoff without GitHub or Git traffic."""

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/pr-build.yml"


def shell_for(name, workflow=WORKFLOW):
    lines = workflow.read_text().splitlines()
    start = lines.index("      - name: " + name)
    run = next(i for i in range(start, len(lines)) if lines[i] == "        run: |")
    end = run + 1
    while end < len(lines) and (not lines[end] or lines[end].startswith("          ")):
        end += 1
    return "\n".join(line[10:] for line in lines[run + 1 : end]) + "\n"


def env_for(name, values, workflow=WORKFLOW):
    """The step's (and its job's) environment, each `${{ expr }}` value taken from `values`.

    An expression missing from `values` evaluates to the empty string, as an unset output does.
    """
    jobs = yaml.safe_load(workflow.read_text())["jobs"]
    for job in jobs.values():
        for step in job.get("steps", []):
            if step.get("name") == name:
                merged = {**job.get("env", {}), **step.get("env", {})}
                result = {}
                for key, value in merged.items():
                    match = re.fullmatch(r"\$\{\{\s*(.*?)\s*\}\}", str(value))
                    if match is None:
                        result[key] = str(value)
                    else:
                        result[key] = values.get(match[1], "")
                return result
    raise KeyError(name)


class WorkflowIdentityTests(unittest.TestCase):
    def test_failed_batch_reports_without_waiting_for_a_finalizer(self):
        report = shell_for("Report build and bump-guard statuses to the PR head commit")
        start = report.index("# Failed batches and PR heads are reported immediately.")
        block = report[start : report.index("# scope:", start)]
        for batch in ("true", "false"):
            for state in ("failure", "success"):
                with self.subTest(batch=batch, state=state):
                    shell = block
                    result = subprocess.run(
                        [
                            "bash",
                            "-euo",
                            "pipefail",
                            "-c",
                            'post_status() { echo "$1=$2"; }; state="$1"; desc=verdict\n' + shell,
                            "test",
                            state,
                        ],
                        capture_output=True,
                        text=True,
                        env={**os.environ, "IS_BATCH": batch},
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    expected = "" if batch == "true" and state == "success" else f"build={state}\n"
                    self.assertEqual(result.stdout, expected)

    def test_required_batch_status_failure_remains_visible_to_retry_workflow(self):
        report = shell_for("Report build and bump-guard statuses to the PR head commit")
        start = report.index('if [ "${SOURCE_CANDIDATE:-false}" != true ]; then\n  # Scope')
        tail = report[start:]
        self.assertIn("CI_STATUS_MAX_WAIT=600", tail)
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "python3"
            executable.write_text('#!/bin/sh\nexit "${STATUS_RC}"\n')
            executable.chmod(0o755)
            for rc in (0, 1):
                env = dict(
                    os.environ,
                    PATH=directory + os.pathsep + os.environ["PATH"],
                    STATUS_RC=str(rc),
                    IS_BATCH="true",
                    RUNNER_TEMP=directory,
                    SOURCE_CANDIDATE="false",
                )
                run = subprocess.run(
                    ["bash", "-eu", "-c", "post_fail=0; state=success\n" + tail],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(run.returncode, rc, run.stdout + run.stderr)
        trigger = yaml.safe_load((ROOT / ".github/workflows/retry-ci-status.yml").read_text())["jobs"]["publish"]["if"]
        self.assertIn("workflow_run.conclusion == 'failure'", trigger)
        self.assertIn("workflow_run.conclusion == 'success'", trigger)
        self.assertIn("startsWith(github.event.workflow_run.display_title, 'bors branch=')", trigger)

    def resolve(self, event, *, git_fails=False, requested_pr="123", overrides=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        scripts = root / "gate/scripts"
        scripts.mkdir(parents=True)
        stub = """import json, os, sys
from pathlib import Path
with Path("calls.jsonl").open("a") as f:
 f.write(json.dumps([Path(sys.argv[0]).name, *sys.argv[1:]]) + "\\n")
name = Path(sys.argv[0]).name
if name == "github_api.py":
 print(json.dumps({"head":{"sha":"a"*40,"repo":{"full_name":"fork/Project"}},"base":{"ref":"main"},"user":{"login":"author"}}))
elif name == "bors_train_identity.py":
 print("bors/staging/main/123")
else:
 if os.environ.get("CI_GIT_FAIL"): sys.exit(7)
 print(json.dumps({"base_sha":"b"*40,"mergebase":"c"*40}))
"""
        for name in ("ci_git.py", "github_api.py", "bors_train_identity.py"):
            (scripts / name).write_text(stub)
        values = {
            "github.event_name": event,
            "github.event.action": "tauceti-bors-staging" if event == "repository_dispatch" else "",
            "github.repository": "owner/Project",
            "github.event.merge_group.head_sha": "a" * 40,
            "github.event.merge_group.base_sha": "b" * 40,
            "github.event.pull_request.number": "123",
            "github.event.pull_request.head.sha": "a" * 40,
            "github.event.pull_request.head.repo.full_name": "fork/Project",
            "github.event.pull_request.base.ref": "main",
            "github.event.pull_request.user.login": "author",
            "inputs.lean_root": "Project",
            "inputs.roadmap_dir": "ProjectRoadmap",
            **(overrides or {}),
        }
        shell = shell_for("Resolve PR head")
        self.assertNotIn("${{", shell)
        step_env = env_for("Resolve PR head", values)
        output, environment = root / "output", root / "environment"
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", shell],
            cwd=root,
            text=True,
            capture_output=True,
            env={
                **os.environ,
                **step_env,
                "GITHUB_OUTPUT": str(output),
                "GITHUB_ENV": str(environment),
                "RUNNER_TEMP": str(root),
                "REQUESTED_PR": requested_pr,
                "BORS_HEAD_SHA": "a" * 40,
                "BORS_BASE_SHA": "b" * 40,
                "BORS_BATCH_ID": "123",
                "BORS_BASE_REF": "main",
                "CI_GIT_FAIL": "1" if git_fails else "",
            },
        )
        calls = (
            [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
            if (root / "calls.jsonl").exists()
            else []
        )
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
        return result, calls, outputs

    def test_manual_dispatch_fetches_pr_once_and_passes_git_identity(self):
        result, calls, outputs = self.resolve("workflow_dispatch")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[0], ["github_api.py", "repos/owner/Project/pulls/123"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][0:2], ["ci_git.py", "resolve"])
        self.assertIn("fork/Project", calls[1])
        self.assertEqual(outputs["base_sha"], "b" * 40)
        self.assertEqual(outputs["mergebase"], "c" * 40)
        self.assertEqual(outputs["status_sha"], "a" * 40)

    def test_event_payloads_avoid_pr_metadata_read(self):
        for event in ("pull_request_target", "merge_group", "repository_dispatch"):
            with self.subTest(event=event):
                result, calls, outputs = self.resolve(event)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("github_api.py", [c[0] for c in calls])
                self.assertEqual(outputs["sha"], "a" * 40)
                if event == "repository_dispatch":
                    self.assertEqual(calls[0][0], "bors_train_identity.py")
                    self.assertEqual(calls[-1][-2:], ["--staging-ref", "bors/staging/main/123"])

    def test_failed_git_identity_retains_head_for_failure_reporting_without_authorizing_build(self):
        for event in ("workflow_dispatch", "pull_request_target", "repository_dispatch"):
            with self.subTest(event=event):
                result, _, outputs = self.resolve(event, git_fails=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(outputs["status_sha"], "a" * 40)
                self.assertEqual(outputs["sha"], "a" * 40)
                self.assertNotIn("base_sha", outputs)
                self.assertNotIn("mergebase", outputs)
                self.assertIn("reporting failure", result.stdout)

    def test_invalid_manual_pr_stops_before_any_request(self):
        result, calls, outputs = self.resolve("workflow_dispatch", requested_pr="123;bad")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])
        self.assertEqual(outputs, {})

    def test_complete_source_fetch_is_separate_and_retains_known_identity_on_failure(self):
        shell = shell_for("Fetch complete immutable source histories")
        self.assertIn("exec python3 gate/scripts/ci_checkout.py fetch", shell)
        self.assertNotIn("$(python3", shell)
        report = shell_for("Report build and bump-guard statuses to the PR head commit")
        self.assertLess(report.index("$SOURCE_FETCH_OUTCOME"), report.index('elif [ "$identity_ok" != 1 ]'))
        for failed in (False, True):
            with self.subTest(failed=failed), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "gate/scripts").mkdir(parents=True)
                script = root / "gate/scripts/ci_checkout.py"
                script.write_text(
                    "import json,os,sys\nfrom pathlib import Path\n"
                    'if os.environ.get("FETCH_FAIL"):sys.exit(7)\n'
                    'assert sys.argv[1]=="fetch"\n'
                    'assert sys.argv[sys.argv.index("--head")+1]=="a"*40\n'
                    'with open(sys.argv[sys.argv.index("--github-env")+1],"a") as f:\n'
                    ' f.write("CI_SOURCE_OBJECTS="+str(Path(os.environ["GITHUB_WORKSPACE"]).resolve()/".ci-source.git/objects")+"\\n")\n'
                    'print(json.dumps({"store":str(Path(os.environ["GITHUB_WORKSPACE"]).resolve()/".ci-source.git")}))\n'
                )
                environment = root / "environment"
                environment.write_text("existing=kept\n")
                result = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", shell],
                    cwd=root,
                    env={
                        **os.environ,
                        "GITHUB_WORKSPACE": str(root),
                        "GITHUB_ENV": str(environment),
                        "SOURCE_REPOSITORY": "owner/Project",
                        "SOURCE_HEAD_REPOSITORY": "fork/Project",
                        "SOURCE_HEAD": "a" * 40,
                        "SOURCE_BASE": "b" * 40,
                        "SOURCE_MERGEBASE": "c" * 40,
                        "FETCH_FAIL": "1" if failed else "",
                    },
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 7 if failed else 0, result.stderr)
                text = environment.read_text()
                self.assertNotIn("INFRA=1", text)
                self.assertEqual("CI_SOURCE_OBJECTS=" in text, not failed)
                self.assertIn("existing=kept", text)

    def test_all_sandboxes_mount_source_objects_for_frozen_and_ordinary_candidates(self):
        steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["sandboxed-build"]["steps"]
        phases = {s["run"] for s in steps if "SANDBOX_PHASE" in s.get("env", {})}
        self.assertEqual(len(phases), 1)
        (build,) = phases
        probes = [s["run"] for s in steps if "probe_mounts=(" in s.get("run", "")]
        self.assertEqual(len(probes), 2)
        for batch in ("true", "false"):
            for text, name, end in [
                (build, "object_mounts", "progress_observer=()"),
                *((probe, "probe_mounts", "# Sandbox output is candidate output") for probe in probes),
            ]:
                with self.subTest(batch=batch, name=name), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    for p in (
                        root / ".ci-source.git/objects",
                        root / "pr-raw-head/.git/objects",
                        root / "base/.git/objects",
                    ):
                        p.mkdir(parents=True)
                    start = text.index(name + "=(")
                    # YAML has already removed indentation from the shell body.
                    stop = text.find(end.strip(), start)
                    self.assertGreater(stop, start)
                    snippet = text[start:stop]
                    snippet += f'\nprintf "%s\\0" "${{{name}[@]}}"\n'
                    result = subprocess.run(
                        ["bash", "-euo", "pipefail", "-c", snippet],
                        cwd=root,
                        env={
                            **os.environ,
                            "CI_SOURCE_OBJECTS": str(root / ".ci-source.git/objects"),
                            "IS_BATCH": batch,
                            "CI_RESOURCE_EXPERIMENT": "0",
                            "RUNNER_TEMP": str(root),
                            "BASE_SHIM_REGISTRY": "",
                            "BASE_SHIM_ROOT": "",
                        },
                        capture_output=True,
                        check=True,
                    )
                    args = result.stdout.decode().split("\0")[:-1]
                    self.assertEqual(
                        args[:3],
                        ["--ro-bind", str(root / ".ci-source.git/objects"), str(root / ".ci-source.git/objects")],
                    )
                    self.assertEqual(len(args), 3 if batch == "true" else 9)

    def test_retry_discovery_accepts_only_small_unique_original_run_intents(self):
        workflow = ROOT / ".github/workflows/retry-ci-status.yml"
        shell = shell_for("Discover retained intents from this exact original run", workflow)
        for rows, count, expected in (
            ([{"id": 41, "name": "ci-status-intents-sandbox-1", "size_in_bytes": 100}], 1, True),
            ([{"id": 41, "name": "unrelated", "size_in_bytes": 100}], 1, True),
            ([{"id": 41, "name": "ci-status-intents-sandbox-1", "size_in_bytes": 2**20 + 1}], 1, False),
            ([{"id": 41, "name": "ci-status-intents-sandbox-1", "expired": True}], 1, False),
            (
                [{"id": 41, "name": "ci-status-intents-sandbox-1"}, {"id": 42, "name": "ci-status-intents-sandbox-1"}],
                2,
                False,
            ),
            ([], 101, False),
        ):
            with self.subTest(rows=rows, count=count), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp)
                (directory / "scripts").mkdir()
                data = json.dumps({"artifacts": rows, "total_count": count})
                run = dict(
                    id=99,
                    path=".github/workflows/pr-build.yml",
                    event="repository_dispatch",
                    status="completed",
                    conclusion="success",
                    repository={"full_name": "owner/Project"},
                    head_repository={"full_name": "owner/Project"},
                )
                (directory / "scripts/github_api.py").write_text(
                    "import sys\nprint("
                    + repr(data)
                    + ' if "/artifacts?" in sys.argv[1] else '
                    + repr(json.dumps(run))
                    + ")\n"
                )
                output = directory / "output"
                result = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", shell],
                    cwd=directory,
                    capture_output=True,
                    text=True,
                    env={
                        **os.environ,
                        "CI_STATUS_SOURCE_RUN_ID": "99",
                        "CI_STATUS_SOURCE_ATTEMPT": "1",
                        "GITHUB_REPOSITORY": "owner/Project",
                        "DEFAULT_BRANCH": "main",
                        "RUNNER_TEMP": temp,
                        "GITHUB_OUTPUT": str(output),
                    },
                )
                self.assertEqual(result.returncode == 0, expected, result.stderr)
                if expected:
                    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
                    self.assertEqual(outputs["ids"], "41" if rows[0]["name"] == "ci-status-intents-sandbox-1" else "")

    def test_reporting_replay_rejects_untrusted_original_runs_before_credentials(self):
        shell = shell_for(
            "Discover retained intents from this exact original run", ROOT / ".github/workflows/retry-ci-status.yml"
        )
        trusted = dict(
            id=99,
            path=".github/workflows/pr-build.yml",
            event="repository_dispatch",
            status="completed",
            conclusion="success",
            repository={"full_name": "owner/Project"},
            head_repository={"full_name": "owner/Project"},
        )
        fork_pr = {"event": "pull_request_target", "head_repository": {"full_name": "fork/Project"}}
        cases = (
            ("workflow_dispatch", {}, True),
            ("workflow_dispatch", {"event": "pull_request"}, False),
            ("workflow_dispatch", {"path": ".github/workflows/other.yml"}, False),
            ("workflow_dispatch", {"head_repository": {"full_name": "fork/Project"}}, False),
            ("workflow_dispatch", {"status": "in_progress"}, False),
            ("workflow_dispatch", {"id": 100}, False),
            ("workflow_dispatch", {"event": "workflow_dispatch", "head_branch": "untrusted"}, False),
            ("workflow_dispatch", {"event": "workflow_dispatch", "head_branch": "main"}, True),
            ("workflow_dispatch", fork_pr, False),
            ("workflow_run", fork_pr, True),
            ("workflow_run", dict(fork_pr, repository={"full_name": "fork/Project"}), False),
        )
        for event, changes, allowed in cases:
            with self.subTest(event=event, changes=changes), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "scripts").mkdir()
                run = dict(trusted, **changes)
                artifacts = dict(
                    total_count=1, artifacts=[dict(id=41, name="ci-status-intents-sandbox-1", size_in_bytes=100)]
                )
                (root / "scripts/github_api.py").write_text(
                    "import json,sys\nprint(json.dumps("
                    + repr(artifacts)
                    + ' if "/artifacts?" in sys.argv[1] else '
                    + repr(run)
                    + "))\n"
                )
                env = dict(
                    os.environ,
                    CI_STATUS_SOURCE_RUN_ID="99",
                    CI_STATUS_SOURCE_ATTEMPT="1",
                    GITHUB_REPOSITORY="owner/Project",
                    GITHUB_EVENT_NAME=event,
                    DEFAULT_BRANCH="main",
                    RUNNER_TEMP=directory,
                    GITHUB_OUTPUT=str(root / "out"),
                )
                result = subprocess.run(["bash", "-eu", "-c", shell], cwd=root, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, allowed, result.stderr)
                self.assertEqual((root / "out").exists(), allowed)

    def test_generated_wrapper_exposes_optional_credential_configuration(self):
        wrapper = (ROOT / "tauceti_tools/assets/project/.github/workflows/pr-build.yml").read_text()
        source = WORKFLOW.read_text()
        # Reusable workflow titles are ignored: the generated caller must carry the identity too.
        title = next(line for line in source.splitlines() if line.startswith("run-name:"))
        self.assertIn(title, wrapper)
        for name in ("CI_READ_APP_ID", "CI_READ_APP_PRIVATE_KEY", "CI_STATUS_APP_ID", "CI_STATUS_APP_PRIVATE_KEY"):
            self.assertIn(name + ": {required: false}", source)
            self.assertIn(name + ": ${{ secrets." + name + " }}", wrapper)
        self.assertNotIn("TOOLS_CI_REVISION", source)
        self.assertIn("uses: ./.tauceti-tools/.github/actions/ci-credentials", source)
        self.assertNotIn("gh api", source)
        self.assertIn("inputs.source_candidate_enabled && fromJSON(inputs.source_candidate_control_runner)", source)
        retry = (ROOT / "tauceti_tools/assets/project/.github/workflows/retry-ci-status.yml").read_text()
        self.assertIn("workflows: [pr-build]", retry)
        self.assertIn("__TOOLS_REPO__/.github/workflows/retry-ci-status.yml@__TOOLS_REF__", retry)
        self.assertNotIn("now=$(python3 gate/scripts/github_api.py", source)


class ParsingContextWorkflowTests(unittest.TestCase):
    def test_pr_restores_context_before_candidate_execution_and_never_saves_it(self):
        text = WORKFLOW.read_text()
        restore = text.index("      - name: Restore dot-notation parsing context")
        lint = text.index("      - name: Dot-notation namespace lint")
        build = text.index("      - name: Build exact candidate under bwrap")
        self.assertLess(restore, lint)
        self.assertLess(lint, build)
        self.assertIn("hashFiles('gate/scripts/lean_source.py')", text[restore:lint])
        self.assertIn("steps.pr.outputs.base_sha", text[restore:lint])
        self.assertIn(
            '--context-cache ".ci-dot-notation-context/context.json"',
            shell_for("Dot-notation namespace lint (Mathlib type namespaces stay at root)"),
        )
        self.assertNotIn("Save main's dot-notation", text)

    def test_template_saves_context_only_from_the_default_branch(self):
        text = (ROOT / "tauceti_tools/assets/project/.github/workflows/ci.yml").read_text()
        start = text.index("      - name: Save main's dot-notation parsing context")
        step = text[start:].split("\n      - name:", 1)[0]
        self.assertIn("if: github.ref_name == github.event.repository.default_branch", step)
        self.assertIn("uses: actions/cache/save@v4", step)
        self.assertIn("continue-on-error: true", step)
        self.assertLess(start, text.index("      - name: Build\n"))
        self.assertLess(start, text.index("      - name: Environment lint"))
        self.assertIn("hashFiles('scripts/lean_source.py')", step)
        self.assertIn('--context-cache ".ci-dot-notation-context/context.json"', text)


class DotContextProducerTests(unittest.TestCase):
    def test_main_produces_fresh_context_before_building(self):
        workflow = ROOT / "tauceti_tools/assets/project/.github/workflows/ci.yml"
        text = workflow.read_text()
        self.assertNotIn("Restore dot-notation parsing context", text)
        self.assertIn("rm -rf .ci-dot-notation-context", text)
        self.assertLess(text.index("Save main's dot-notation parsing context"), text.index("      - name: Build"))
        self.assertNotIn("Save main's dot-notation parsing context", WORKFLOW.read_text())


class UntrustedValueTests(unittest.TestCase):
    """Scripts never paste expressions into shell, and candidate output cannot issue workflow commands."""

    FILES = sorted(
        [
            *(ROOT / ".github/workflows").glob("*.yml"),
            *(ROOT / ".github/actions").glob("*/action.yml"),
            *(ROOT / "tauceti_tools/assets/project/.github/workflows").glob("*.yml"),
        ]
    )

    def runs(self, path):
        document = yaml.safe_load(path.read_text())
        steps = [step for job in (document.get("jobs") or {}).values() for step in job.get("steps", [])]
        steps += (document.get("runs") or {}).get("steps", [])
        return [(step.get("id") or step.get("name"), step["run"]) for step in steps if "run" in step]

    def test_no_run_script_contains_an_expression(self):
        self.assertTrue(self.FILES)
        for path in self.FILES:
            for name, run in self.runs(path):
                with self.subTest(file=path.name, step=name):
                    self.assertNotIn("${{", run)

    def test_candidate_output_runs_without_workflow_commands(self):
        steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["sandboxed-build"]["steps"]
        wrapper = "bash gate/scripts/without-workflow-commands.sh "
        # Every sandbox that mounts the candidate tree.
        sandboxes = [s for s in steps if "env -i /usr/bin/bwrap" in s.get("run", "")
                     and '--ro-bind "$PWD/pr" "$PWD/pr"' in s["run"]]
        self.assertEqual(len({s["run"] for s in sandboxes}), 3)
        for step in sandboxes:
            with self.subTest(step=step.get("id")):
                run = step["run"]
                self.assertRegex(run, re.escape(wrapper) + r'(?:"\$\{time_limit\[@\]\}" .*)?env -i /usr/bin/bwrap')
        # Host steps that print candidate text or read what the sandbox wrote.
        for name, command in (
            ("Scope guard", "cat \"$RUNNER_TEMP/scope-files\""),
            ("Import-boundary guard", "grep -rIn"),
            ("Reject option overrides", "python3 gate/scripts/check_source_options.py"),
            ("Preflight exact-candidate import headers", "python3 gate/scripts/check-imports.py"),
            ("Dot-notation namespace lint", "python3 gate/scripts/lint-dot-notation.py"),
            ("Attest exact-head Lake configuration", "bash gate/scripts/attest-pr-config.sh"),
            ("Attest integrated Lake configuration", "bash gate/scripts/attest-pr-config.sh"),
            ("Decide the environment-lint scope", "bash gate/scripts/lint-scope.sh"),
            ("Prepare merge-group cache artifact metadata", "python3 gate/scripts/lake_cache_publish.py stage"),
            ("Prepare merge-group cache artifact metadata", "python3 gate/scripts/lake_cache_publish.py split"),
            ("Summarise CI telemetry", "python3 gate/scripts/ci_telemetry.py"),
            ("Prepare raw failure logs", "python3 gate/scripts/ci_failure_logs.py"),
        ):
            with self.subTest(step=name, command=command):
                (run,) = [s["run"] for s in steps if s.get("name", "").startswith(name)]
                self.assertIn(wrapper + command, run)
        self.assertNotIn("stop-commands", WORKFLOW.read_text())

    def test_wrapper_stops_commands_for_both_streams_and_keeps_the_status(self):
        script = ROOT / "tauceti_tools/assets/scripts/without-workflow-commands.sh"
        result = subprocess.run(
            ["bash", str(script), "bash", "-c", 'echo "::set-output name=x::y"; echo "##[add-mask]z" >&2; exit 3'],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stderr, "")
        lines = result.stdout.splitlines()
        token = lines[0].removeprefix("::stop-commands::")
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        self.assertEqual(lines[1:], ["::set-output name=x::y", "##[add-mask]z", f"::{token}::"])
        self.assertNotIn(token, os.environ.values())

    def test_thread_exhaustion_verdict_is_a_host_file_not_a_step_output(self):
        text = WORKFLOW.read_text()
        self.assertNotIn("outputs.infra", text)
        self.assertNotIn("infra=thread-exhaustion", text)
        report = shell_for("Report build and bump-guard statuses to the PR head commit")
        self.assertIn('[ -s "$RUNNER_TEMP/thread-exhaustion" ]', report)
        (build,) = {s["run"] for s in yaml.safe_load(text)["jobs"]["sandboxed-build"]["steps"]
                    if "SANDBOX_PHASE" in s.get("env", {})}
        self.assertIn('echo thread-exhaustion > "$threads_marker"', build)

    def test_resolved_identifiers_are_checked_before_they_become_outputs(self):
        for field, value, output in (
            ("github.event.pull_request.head.repo.full_name", "fork/x;id", "repo"),
            ("github.event.pull_request.base.ref", "main..x", "base_ref"),
            ("github.event.pull_request.user.login", "a'b", "author"),
            ("github.event.pull_request.number", "1 2", "num"),
        ):
            with self.subTest(field=field):
                result, calls, outputs = WorkflowIdentityTests.resolve(
                    self, "pull_request_target", overrides={field: value})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])
                self.assertEqual(outputs[output], "")
                self.assertEqual(outputs["status_sha"], "a" * 40)
        # Git accepts shell syntax in branch names; it stays inert text.
        result, _, outputs = WorkflowIdentityTests.resolve(
            self, "pull_request_target", overrides={"github.event.pull_request.base.ref": "main$(id)`id`;x"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outputs["base_ref"], "main$(id)`id`;x")


class PreflightScopeTests(unittest.TestCase):
    def test_pr_scope_and_full_gate_fallbacks(self):
        for batch, bump, scoped, unmatched in [
            (False, False, True, ""),
            (True, False, True, ""),
            (False, True, True, ""),
            (False, False, False, ""),
            (False, False, True, "web/Main.lean\n"),
            (False, False, True, None),
        ]:
            with self.subTest(batch=batch, bump=bump, scoped=scoped, unmatched=unmatched):
                with tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    modules = root / "modules"
                    modules.write_text("TauCeti.Changed\n")
                    if unmatched is not None:
                        (root / "unmatched.txt").write_text(unmatched)
                    envfile = root / "env"
                    shell = shell_for("Decide the audit scope")
                    out = subprocess.run(
                        ["bash", "-euo", "pipefail", "-c", shell],
                        text=True,
                        capture_output=True,
                        env={
                            **os.environ,
                            "GITHUB_ENV": str(envfile),
                            "IS_BATCH": "true" if batch else "false",
                            "LINT_SCOPE_DIR": str(root),
                            "LINT_ONLY_MODULES": str(modules) if scoped else "",
                            "BUMP": "1" if bump else "0",
                        },
                    )
                    self.assertEqual(out.returncode, 0, out.stderr)
                    values = dict(line.split("=", 1) for line in envfile.read_text().splitlines())
                    fast = not batch and not bump and scoped and unmatched == ""
                    self.assertEqual(values["LINT_CHANGED_ONLY"], "1" if fast else "0")
                    self.assertEqual(values["AXIOMS_ONLY_MODULES"], str(modules) if fast else "")
                    self.assertEqual(values["DOT_ONLY_MODULES"], str(modules) if fast else "")
                    # Preserve the inventory for staging's downstream driver and
                    # advisory declaration-name records, even when preflight is disabled.
                    self.assertNotIn("LINT_ONLY_MODULES", values)



def evaluate(expression, context):
    """Evaluate a GitHub Actions expression built from `==`, `!=`, `&&`, `||`, `!`, string literals
    and dotted context names, with GitHub's value-returning `&&`/`||` and case-insensitive `==`."""

    class Text(str):
        def __eq__(self, other):
            return str(self).lower() == str(other).lower()

        def __ne__(self, other):
            return not self == other

        __hash__ = str.__hash__

    names = {}

    def name(match):
        key = f"_v{len(names)}"
        names[key] = Text(context.get(match[0], ""))
        return key

    python = re.sub(r"'([^']*)'", lambda m: f"Text({m[1]!r})", expression)
    python = re.sub(r"(?<![\w.'])(github|inputs|vars|needs|steps|env)\.[\w.-]+", name, python)
    python = python.replace("&&", " and ").replace("||", " or ")
    python = re.sub(r"!(?!=)", " not ", python)
    return eval(python, {"Text": Text, **names})  # noqa: S307 - trusted workflow text


class PickerJobKindTests(unittest.TestCase):
    """A dispatched PR build routes through the Fleet PR picker like a pull_request_target build."""

    def setUp(self):
        job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["pick-runner"]
        step = next(s for s in job["steps"] if s.get("id") == "pick")
        self.kind = re.fullmatch(r"\$\{\{\s*(.*?)\s*\}\}", step["env"]["FLEET_JOB_KIND"])[1]
        self.runs_on = re.fullmatch(r"\$\{\{\s*(.*?)\s*\}\}", job["runs-on"])[1]

    def classify(self, **context):
        kind = evaluate(self.kind, context)
        # The picker's own runner: the control runner, the Fleet PR runner, or GitHub-hosted.
        control = evaluate(self.runs_on.replace("fromJSON(inputs.control_runner)", "'control'")
                           .replace("fromJSON(inputs.fleet_pr_runner)", "'fleet'"), context)
        return kind, control

    def test_a_recovery_or_manual_dispatch_of_a_pr_is_a_pr_job(self):
        dispatch = {"github.event_name": "workflow_dispatch", "inputs.pr": "7"}
        # Its picker runs on the control runner, never waiting in the Fleet PR queue it routes to.
        self.assertEqual(self.classify(**dispatch, **{"vars.FLEET_CI_ENABLED": "true"}), ("pr", "control"))
        self.assertEqual(self.classify(**dispatch, **{"vars.FLEET_CI_ENABLED": "true",
                                                      "vars.PICKER_GITHUB_FALLBACK": "true"}),
                         ("pr", "control"))

    def test_a_dispatch_naming_no_pr_keeps_the_ordinary_picker_runner(self):
        dispatch = {"github.event_name": "workflow_dispatch"}
        self.assertEqual(self.classify(**dispatch, **{"vars.FLEET_CI_ENABLED": "true"}), ("other", "fleet"))
        self.assertEqual(self.classify(**{"github.event_name": "merge_group",
                                          "vars.FLEET_CI_ENABLED": "true"}), ("other", "fleet"))

    def test_a_label_dispatch_and_a_pull_request_event_stay_pr_jobs(self):
        self.assertEqual(self.classify(**{"github.event_name": "workflow_dispatch", "inputs.pr": "7",
                                          "inputs.label_head": "a" * 40}), ("pr", "control"))
        self.assertEqual(self.classify(**{"github.event_name": "pull_request_target"}), ("pr", "control"))

    def test_other_events_keep_their_kinds(self):
        self.assertEqual(self.classify(**{"github.event_name": "merge_group"})[0], "other")
        self.assertEqual(self.classify(**{"github.event_name": "workflow_dispatch"})[0], "other")
        self.assertEqual(self.classify(**{"github.event_name": "repository_dispatch",
                                          "github.event.action": "tauceti-bors-staging"})[0], "staging")
        self.assertEqual(self.classify(**{"github.event_name": "repository_dispatch",
                                          "github.event.action": "tauceti-main-integration"})[0], "main-integration")


class MaintenanceRunnerTests(unittest.TestCase):
    """A maintenance build waits on the priority class while priority routing is on."""

    PRIORITY = re.compile(r"vars\.FLEET_PRIORITY_LABEL != '' && format\('(\{\{.*?\}\})', "
                          r"toJSON\(fromJSON\(inputs\.fleet_pr_runner\)\.group\)\) \|\| inputs\.fleet_pr_runner")

    def test_the_maintenance_target_is_the_pickers_priority_target(self):
        from tauceti_tools.assets.scripts.fleet_runner import PRIORITY_LABELS
        runs_on = yaml.safe_load(WORKFLOW.read_text())["jobs"]["sandboxed-build"]["runs-on"]
        match = self.PRIORITY.search(runs_on)
        self.assertIsNotNone(match, "maintenance builds no longer switch to the priority class")
        # GitHub's format(): doubled braces are literal, {0} is the caller's group as JSON.
        rendered = match[1].replace("{{", "{").replace("}}", "}").replace("{0}", json.dumps("TauCetiFleet"))
        self.assertEqual(json.loads(rendered), {"group": "TauCetiFleet", "labels": PRIORITY_LABELS})


class MaintenanceTimeoutTests(unittest.TestCase):
    """Only a maintenance build routed to Fleet gets the 720-minute job limit."""

    MAINTENANCE = ("(inputs.maintenance || (github.event.pull_request.user.type == 'Bot' && "
                   "github.event.pull_request.head.repo.full_name == github.repository && "
                   "(startsWith(github.event.pull_request.head.ref, 'bump-mathlib/') || "
                   "startsWith(github.event.pull_request.head.ref, 'lint-repair/'))))")

    def setUp(self):
        job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["sandboxed-build"]
        self.runs_on = job["runs-on"]
        self.timeout = re.fullmatch(r"\$\{\{\s*(.*?)\s*\}\}", job["timeout-minutes"])[1]

    def minutes(self, ref="bump-mathlib/abc", **context):
        expression = (self.timeout
                      .replace("startsWith(github.event.pull_request.head.ref, 'bump-mathlib/')", "env.bump_ref")
                      .replace("startsWith(github.event.pull_request.head.ref, 'lint-repair/')", "env.lint_ref"))
        base = {"inputs.fleet_routing": "true", "vars.FLEET_CI_ENABLED": "true",
                "github.event_name": "pull_request_target",
                "github.event.pull_request.user.type": "Bot",
                "github.event.pull_request.head.repo.full_name": "o/r", "github.repository": "o/r",
                "env.bump_ref": "true" if ref.startswith("bump-mathlib/") else "",
                "env.lint_ref": "true" if ref.startswith("lint-repair/") else ""}
        return evaluate(expression, {**base, **context})

    def test_the_condition_is_the_runs_on_maintenance_condition(self):
        self.assertIn(self.MAINTENANCE, self.runs_on)
        self.assertIn(self.MAINTENANCE, self.timeout)

    def test_fleet_maintenance_builds_get_720_minutes(self):
        self.assertEqual(self.minutes(), 720)
        self.assertEqual(self.minutes(ref="lint-repair/x"), 720)
        self.assertEqual(self.minutes(ref="feature", **{"inputs.maintenance": "true",
                                                         "github.event_name": "workflow_dispatch"}), 720)

    def test_every_other_build_keeps_360_minutes(self):
        self.assertEqual(self.minutes(ref="feature"), 360)
        self.assertEqual(self.minutes(**{"github.event.pull_request.user.type": "User"}), 360)
        self.assertEqual(self.minutes(**{"github.event.pull_request.head.repo.full_name": "fork/r"}), 360)
        self.assertEqual(self.minutes(**{"vars.FLEET_CI_ENABLED": "false"}), 360)
        self.assertEqual(self.minutes(**{"vars.PICKER_GITHUB_FALLBACK": "true"}), 360)
        self.assertEqual(self.minutes(**{"inputs.fleet_routing": ""}), 360)
        self.assertEqual(self.minutes(**{"inputs.source_candidate_enabled": "true"}), 360)
        self.assertEqual(self.minutes(**{"github.event_name": "repository_dispatch",
                                         "github.event.action": "tauceti-bors-staging"}), 360)


# Each runner setup step's id, and the name the classifier gives it when it fails.
SETUP_STEPS = {
    "head_checkout": "candidate head checkout",
    "install_elan": "elan install",
    "install_bwrap": "bubblewrap install",
    "lean_toolchain": "Lean toolchain install",
    "watchdog_toolchain": "watchdog toolchain",
    "mathlib_ltars": "Mathlib cache restore",
    "mathlib_fetch": "Mathlib fetch",
    "root_cache": "Lake cache fetch",
}
CLASSIFIER = "Name the runner setup step that failed, if any"


class SetupFailureTests(unittest.TestCase):
    """A failed runner setup step is reported as infrastructure, never as the candidate's failure."""

    def setUp(self):
        self.steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["sandboxed-build"]["steps"]
        self.index = {step.get("id") or step["name"]: i for i, step in enumerate(self.steps)}

    def test_the_classifier_runs_after_every_setup_step_and_before_the_build(self):
        classifier = self.index[CLASSIFIER]
        self.assertTrue(all(self.index[step] < classifier for step in SETUP_STEPS))
        self.assertLess(classifier, self.index["sandbox_build"])
        self.assertTrue(self.steps[classifier]["if"].startswith("${{ always() "))

    def test_the_classifier_names_the_failed_step(self):
        expression = re.fullmatch(r"\$\{\{\s*(.*?)\s*\}\}", self.steps[self.index[CLASSIFIER]]["env"]["FAILED_SETUP"])[1]
        for failed, label in SETUP_STEPS.items():
            with self.subTest(failed=failed):
                # A failed step skips every later one.
                order = list(SETUP_STEPS)
                outcomes = {f"steps.{step}.outcome": "success" if order.index(step) < order.index(failed) else "skipped"
                            for step in order}
                outcomes[f"steps.{failed}.outcome"] = "failure"
                self.assertEqual(evaluate(expression, outcomes), label)
        self.assertEqual(evaluate(expression, {f"steps.{step}.outcome": "success" for step in SETUP_STEPS}), "")

    def test_a_failed_candidate_checkout_reaches_the_classifier_unchanged(self):
        # Every step between the checkout and the classifier keeps the implicit success() condition,
        # so after a failed checkout none runs: none can set INFRA or record another verdict first.
        checkout, classifier = self.index["head_checkout"], self.index[CLASSIFIER]
        self.assertLess(checkout, classifier)
        self.assertFalse(self.steps[checkout].get("continue-on-error"))
        for step in self.steps[checkout + 1 : classifier]:
            with self.subTest(step=step.get("id") or step["name"]):
                self.assertIsNone(re.search(r"\b(always|failure|cancelled)\(", str(step.get("if", ""))))

    def test_the_shim_probe_is_skipped_after_a_setup_failure(self):
        # It runs `lake` under bwrap, so without them it exits 127 and reads as a probe failure.
        self.assertIn("&& !env.SETUP_FAILED }}", self.steps[self.index["shim_expiry"]]["if"])

    def verdict(self, identity_ok, **env):
        report = shell_for("Report build and bump-guard statuses to the PR head commit")
        chain = report[report.index("source_check=success\n") : report.index("# Say whether the build started")]
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", f"identity_ok={identity_ok}\n{chain}echo \"$state|$desc\""],
            capture_output=True,
            text=True,
            env={**os.environ, "SOURCE_FETCH_OUTCOME": "success", "IMPORT_HEADERS_OUTCOME": "", "DOT_NOTATION_OUTCOME": "",
                 "SANDBOX_BUILD_OUTCOME": "", "BUILD_OUTCOME": "", "SHIM_COVERAGE_OUTCOME": "success",
                 "SHIM_EXPIRY_OUTCOME": "", "IS_BATCH": "false", **env},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return tuple(result.stdout.strip().split("|", 1))

    def test_a_pr_gets_the_failure_ci_recovery_retries_once(self):
        from tauceti_tools.self_tested import INFRASTRUCTURE_DESCRIPTIONS, SETUP_DESCRIPTION
        self.assertIn(SETUP_DESCRIPTION, INFRASTRUCTURE_DESCRIPTIONS)
        # elan and bwrap install before the tested identity is recorded; the cache fetches after.
        for identity_ok, failed in ((0, "elan install"), (1, "Mathlib fetch")):
            with self.subTest(failed=failed):
                self.assertEqual(self.verdict(identity_ok, SETUP_FAILED=failed), ("failure", SETUP_DESCRIPTION))

    def test_a_failed_candidate_checkout_gets_the_failure_ci_recovery_retries_once(self):
        # The checkout comes before the tested identity is recorded. Without it named, the report fell
        # through to the cut-off description, which recovery retries only for a cancelled run.
        from tauceti_tools.self_tested import CUT_OFF_DESCRIPTIONS, SETUP_DESCRIPTION, red_build
        self.assertEqual(self.verdict(0, SETUP_FAILED="candidate head checkout"), ("failure", SETUP_DESCRIPTION))
        state, desc = self.verdict(0, SETUP_FAILED="candidate head checkout", IS_BATCH="true")
        self.assertEqual((state, desc), ("failure", "build not run \u2014 runner setup failed (candidate head checkout)"))
        self.assertFalse(desc.startswith(CUT_OFF_DESCRIPTIONS))
        self.assertFalse(red_build("failure", SETUP_DESCRIPTION))

    def test_a_batch_gets_a_terminal_failure_naming_the_step(self):
        from tauceti_tools.self_tested import INFRASTRUCTURE_DESCRIPTIONS
        state, desc = self.verdict(1, SETUP_FAILED="Mathlib fetch", IS_BATCH="true")
        self.assertEqual((state, desc), ("failure", "build not run \u2014 runner setup failed (Mathlib fetch)"))
        self.assertFalse(desc.startswith(INFRASTRUCTURE_DESCRIPTIONS))

    def test_a_candidate_rejected_before_the_setup_failure_keeps_its_verdict(self):
        # The source guards and the shim metadata check run before the toolchain and cache downloads.
        for failed in ("Lean toolchain install", "Mathlib fetch", "Lake cache fetch"):
            with self.subTest(failed=failed):
                self.assertEqual(self.verdict(1, SETUP_FAILED=failed, SHIM_COVERAGE_OUTCOME="failure"),
                                 ("failure", "shim expiry metadata invalid \u2014 see failed checker step"))
                self.assertEqual(self.verdict(1, SETUP_FAILED=failed, SHIM_COVERAGE_RC="1"),
                                 ("failure", "shim expiry metadata invalid \u2014 see failed checker step"))
                self.assertEqual(self.verdict(1, SETUP_FAILED=failed, SOURCE_REJECTED="1"),
                                 ("failure", "a pre-build source check failed; see the failed guard step"))
                self.assertEqual(self.verdict(1, SETUP_FAILED=failed, SOURCE_REJECTED="1", IS_BATCH="true"),
                                 ("failure", "a pre-build source check failed; see the failed guard step"))

    def test_a_failed_git_fetch_gets_the_failure_ci_recovery_retries_once(self):
        from tauceti_tools.self_tested import GIT_FETCH_DESCRIPTION, INFRASTRUCTURE_DESCRIPTIONS
        self.assertIn(GIT_FETCH_DESCRIPTION, INFRASTRUCTURE_DESCRIPTIONS)
        # The identity fetch sets INFRA too, which would otherwise read as a scope failure.
        self.assertEqual(self.verdict(0, GIT_FETCH_FAILED="Git identity fetch", INFRA="1"),
                         ("failure", GIT_FETCH_DESCRIPTION))
        self.assertEqual(self.verdict(0, SOURCE_FETCH_OUTCOME="failure", SOURCE_TRANSFER_FAILED="1"),
                         ("failure", GIT_FETCH_DESCRIPTION))

    def test_a_source_fetch_that_failed_after_its_transfer_is_not_retried(self):
        # A merge-base mismatch or a local write failure fails the step without SOURCE_TRANSFER_FAILED.
        self.assertEqual(self.verdict(0, SOURCE_FETCH_OUTCOME="failure"),
                         ("failure", "build not run \u2014 complete source fetch failed; re-run pr-build"))

    def test_main_integration_keeps_its_terminal_git_fetch_failure(self):
        self.assertEqual(self.verdict(0, GIT_FETCH_FAILED="Git identity fetch", INFRA="1", MAIN_INTEGRATION="true"),
                         ("failure", "build not run \u2014 see the scope check"))
        self.assertEqual(self.verdict(0, SOURCE_FETCH_OUTCOME="failure", SOURCE_TRANSFER_FAILED="1",
                                      MAIN_INTEGRATION="true"),
                         ("failure", "build not run \u2014 complete source fetch failed; re-run pr-build"))

    def test_a_batch_keeps_its_terminal_git_fetch_failure(self):
        self.assertEqual(self.verdict(0, GIT_FETCH_FAILED="Git identity fetch", INFRA="1", IS_BATCH="true"),
                         ("failure", "build not run \u2014 see the scope check"))
        self.assertEqual(self.verdict(0, SOURCE_FETCH_OUTCOME="failure", SOURCE_TRANSFER_FAILED="1", IS_BATCH="true"),
                         ("failure", "build not run \u2014 complete source fetch failed; re-run pr-build"))

    def test_a_rejected_identity_is_not_retried(self):
        # ci_git.py exits 1 for a rejected identity, so the step sets INFRA without GIT_FETCH_FAILED.
        self.assertEqual(self.verdict(0, INFRA="1"), ("failure", "build not run \u2014 see the scope check"))
        resolver = shell_for("Resolve PR head")
        self.assertIn('if [ "$identity_rc" = 75 ]; then echo \'GIT_FETCH_FAILED=Git identity fetch\'', resolver)

    def test_without_a_setup_failure_the_verdicts_are_unchanged(self):
        from tauceti_tools.self_tested import CUT_OFF_DESCRIPTION
        self.assertEqual(self.verdict(0), ("failure", CUT_OFF_DESCRIPTION))
        self.assertEqual(self.verdict(1, SHIM_EXPIRY_OUTCOME="failure"),
                         ("failure", "shim expiry probe failed \u2014 see failed checker step"))



class CancelledBuildTests(unittest.TestCase):
    """A sandboxed phase cancelled while it ran (the job's six-hour timeout) is no verdict on the head."""

    verdict = SetupFailureTests.verdict
    GENERIC = ("failure", "sandboxed build, audit, or simp-NF lint failed")

    def cut(self, outcomes, **env):
        with tempfile.TemporaryDirectory() as runner_temp:
            return self.verdict(1, SANDBOX_PHASE_OUTCOMES=outcomes, RUNNER_TEMP=runner_temp, **env)

    def test_a_pr_gets_the_cut_off_description(self):
        from tauceti_tools.self_tested import CANCELLED_DESCRIPTION, CUT_OFF_DESCRIPTIONS, red_build
        self.assertIn(CANCELLED_DESCRIPTION, CUT_OFF_DESCRIPTIONS)
        self.assertFalse(red_build("failure", CANCELLED_DESCRIPTION))
        self.assertLessEqual(len(CANCELLED_DESCRIPTION), 140)
        # The build phase cut off, or a later phase after the build passed.
        for outcomes in ("cancelled skipped skipped skipped skipped skipped",
                         "success cancelled skipped skipped skipped skipped",
                         "success success success cancelled skipped skipped"):
            with self.subTest(outcomes=outcomes):
                self.assertEqual(self.cut(outcomes, SANDBOX_BUILD_OUTCOME=outcomes.split()[0]),
                                 ("failure", CANCELLED_DESCRIPTION))

    def test_a_batch_and_a_completed_failure_keep_their_verdicts(self):
        self.assertEqual(self.cut("cancelled skipped skipped skipped skipped skipped", IS_BATCH="true"), self.GENERIC)
        self.assertEqual(self.cut("failure skipped skipped skipped skipped skipped", SANDBOX_BUILD_OUTCOME="failure",
                                  BUILD_OUTCOME="failure"), self.GENERIC)
        self.assertEqual(self.cut("success failure cancelled skipped skipped skipped", BUILD_OUTCOME="failure"),
                         self.GENERIC)
        self.assertEqual(self.cut("cancelled skipped skipped skipped skipped skipped", SOURCE_REJECTED="1"),
                         ("failure", "a pre-build source check failed; see the failed guard step"))

    def test_completed_shim_rejections_keep_their_verdicts(self):
        cancelled = "cancelled skipped skipped skipped skipped skipped"
        for env in (dict(SHIM_COVERAGE_OUTCOME="failure"), dict(SHIM_COVERAGE_RC="1")):
            with self.subTest(env=env):
                self.assertEqual(self.cut(cancelled, **env),
                                 ("failure", "shim expiry metadata invalid \u2014 see failed checker step"))
        self.assertEqual(self.cut(cancelled, SHIM_EXPIRY_RC="3"),
                         ("failure", "Mathlib replacements landed \u2014 autonomous shim migration required"))

if __name__ == "__main__":
    unittest.main()
