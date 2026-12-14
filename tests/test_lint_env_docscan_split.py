"""lint-env.sh can run its docstring scan on its own and a later full run can reuse that output.

The queue worker runs `--docscan-only` in its first, parallel stage of checks, so a docString
finding is reported with the other first-stage findings, and the whole-library run that follows
reads the saved scan instead of spending its minutes again. The saved output is validated again,
so one from other sealed inputs fails, and the digest line the scan prints lets the caller refuse
one that candidate code rewrote after the save.
"""
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / 'tauceti_tools/assets/scripts'
MODULES = ['A', 'B']

# `lake env lean <docscan source>` stands for the docstring scan: it prints one documented
# declaration per module, plus the undocumented ones named in UNDOCUMENTED, and counts its runs.
LAKE = textwrap.dedent('''\
    import os, pathlib, re, sys
    if not sys.argv[2].endswith('lean'):
        os.execv(sys.argv[2], sys.argv[2:])
    source = pathlib.Path(sys.argv[-1]).read_text()
    runs = pathlib.Path(os.environ['SCANS'])
    runs.write_text(runs.read_text() + 'scan\\n' if runs.exists() else 'scan\\n')
    marker = re.search(r'DOCSCAN-COMPLETE-[a-f0-9]+', source)[0]
    linter = re.search(r'LINTERSET-COMPLETE-[a-f0-9]+', source)[0]
    documented = ['TauCeti.a', 'TauCeti.b']
    undocumented = os.environ.get('UNDOCUMENTED', '').split()
    print('LINTERSET base ' + linter)
    for name in documented:
        print(f'DOCSCAN-ALL {name} documented')
    for name in undocumented:
        print(f'DOCSCAN-ALL {name} undocumented')
        print(f'DOCSCAN {name} /- definition missing documentation string -/')
    print(f'DOCSCAN-SUMMARY scanned={len(documented) + len(undocumented)} documented={len(documented)} '
          f'undocumented={len(undocumented)} nolints=0 {marker}')
    bad_terms = [t for t in os.environ.get('BAD_TERMS', '').split(',') if t]
    for term in bad_terms:
        print(f'DOCTERM TauCeti/A.lean:3: {{forward_lean}}`{term}`: Unknown identifier `{term}`')
    print(f'DOCTERM-SUMMARY checked={len(bad_terms) + 2} failed={len(bad_terms)} {marker}')
    if os.environ.get('REWRITE_SAVED') and os.fork() == 0:
        # Candidate code that outlives the scan: once the output is saved, rewrite it keeping every
        # tally, as a downgrade of the selected linter set would.
        import time
        os.setsid()
        saved = pathlib.Path(os.environ['REWRITE_SAVED'])
        for _ in range(1000):
            if saved.exists() and 'DOCSCAN-SUMMARY' in saved.read_text():
                saved.write_text(saved.read_text().replace('TauCeti.b documented', 'TauCeti.z documented'))
                pathlib.Path(os.environ['REWRITTEN']).write_text('')
                break
            time.sleep(0.005)
        os._exit(0)
    ''')

# The compiled `#lint` driver: a clean report.
DRIVER = textwrap.dedent('''\
    import pathlib, sys
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    tag, marker, modules, *linters = args
    print(f'-- Found 0 errors in 1 declarations (plus 0 automatically generated ones) in TauCeti with {len(linters)} linters')
    print(pathlib.Path(marker).read_text().strip())
    ''')


class DocscanSplit(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(lambda: subprocess.run(['chmod', '-R', 'u+w', temporary.name]))
        self.root = root = Path(temporary.name)
        (root / 'pr/TauCeti').mkdir(parents=True)
        (root / 'pr/.lake/tmp').mkdir(parents=True)
        for module in MODULES:
            (root / f'pr/TauCeti/{module}.lean').write_text('def x : Nat := 0\n')
        self.trusted = trusted = root / 'trusted'
        trusted.mkdir()
        for name in ('lint-env.sh', 'source-modules.sh', 'lint_env_locations.py'):
            (trusted / name).symlink_to(SCRIPTS / name)
        (trusted / 'lint-baseline.txt').write_text('')
        (trusted / 'lint-nolints-allowlist.txt').write_text('')
        for name, text in (('bin/lake', LAKE), ('drivers/lint-env-driver', DRIVER)):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'#!{sys.executable}\n' + text)
            path.chmod(0o755)
        self.saved = root / 'host/docscan/docscan.txt'
        self.saved.parent.mkdir(parents=True)
        self.env = {**os.environ, 'PATH': f"{root / 'bin'}:{os.environ['PATH']}",
                    'TAUCETI_PROJECT_ROOT': str(root / 'pr'), 'TAUCETI_TRUSTED_SCRIPTS': str(trusted),
                    'TMPDIR': str(root / 'pr/.lake/tmp'), 'LINT_ONLY_MODULES': '',
                    'LINT_CHANGED_ONLY': '0', 'LINT_ENV_INPUTS': '', 'WATCHDOG_TOOLCHAIN': '',
                    'LINT_DOCSCAN_SAVE': '', 'LINT_DOCSCAN_RESULT': '', 'UNDOCUMENTED': '',
                    'LINT_DRIVER_EXE': str(root / 'drivers/lint-env-driver'),
                    'SCANS': str(root / 'scans.txt')}
        self.inputs = self.prepare('lint-env-inputs')

    def lint(self, *args, **env):
        return subprocess.run(['bash', str(self.trusted / 'lint-env.sh'), *args], text=True,
                              capture_output=True, env={**self.env, **env})

    def prepare(self, name):
        inputs = self.root / 'host' / name
        result = self.lint('--prepare', str(inputs))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return inputs

    def scans(self):
        path = self.root / 'scans.txt'
        return len(path.read_text().split()) if path.exists() else 0

    def save(self, **env):
        result = self.lint('--docscan-only', LINT_ENV_INPUTS=str(self.inputs),
                           LINT_DOCSCAN_SAVE=str(self.saved), **env)
        return result

    def seal(self):
        self.saved.chmod(0o444)
        self.saved.parent.chmod(0o555)

    def digests(self, stdout):
        return re.findall(r'^LINT-ENV-DOCSCAN-SHA256 ([0-9a-f]{64})$', stdout, re.M)

    def test_the_full_run_reuses_a_saved_scan(self):
        result = self.save()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('LINT-ENV: DOCSCAN PASS', result.stdout)
        self.assertIn('DOCSCAN-SUMMARY', self.saved.read_text())
        # One digest line, of the saved bytes, for the caller to check them against.
        self.assertEqual(self.digests(result.stdout), [hashlib.sha256(self.saved.read_bytes()).hexdigest()])
        self.seal()
        result = self.lint(LINT_ENV_INPUTS=str(self.inputs), LINT_DOCSCAN_RESULT=str(self.saved))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('reusing the docstring scan', result.stdout)
        self.assertIn('docstring scan: 2 scanned', result.stdout)
        self.assertIn('LINT-ENV: PASS', result.stdout)
        self.assertEqual(self.scans(), 1)

    def test_docscan_only_reports_new_docstring_violations_and_saves_nothing(self):
        result = self.save(UNDOCUMENTED='TauCeti.c')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('[docString]', result.stdout)
        self.assertIn('#check TauCeti.c /- definition missing documentation string -/', result.stdout)
        self.assertIn('LINT-ENV-LOCATIONS ', result.stdout)
        self.assertIn('LINT-ENV: FAIL — 1 new violation(s)', result.stdout)
        self.assertFalse(self.saved.exists())
        self.assertEqual(self.digests(result.stdout), [])

    def test_docstring_terms_that_do_not_elaborate_fail_both_runs(self):
        result = self.save(BAD_TERMS='Foo.nope n')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('  TauCeti/A.lean:3: {forward_lean}`Foo.nope n`: Unknown identifier', result.stdout)
        self.assertIn('LINT-ENV: FAIL — 1 of 3 {forward_lean} docstring term(s) do not elaborate', result.stdout)
        self.assertFalse(self.saved.exists())
        result = self.lint(LINT_ENV_INPUTS=str(self.inputs), BAD_TERMS='Foo.nope n')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('{forward_lean} docstring term(s) do not elaborate', result.stdout)
        self.assertNotIn('saved docstring scan was rejected', result.stdout)

    def test_docstring_term_lines_must_match_their_summary(self):
        # An initializer can add DOCTERM lines but cannot forge the nonce-marked summary's count.
        lake = self.root / 'bin/lake'
        lake.write_text(lake.read_text().replace("print(f'DOCTERM-SUMMARY checked={len(bad_terms) + 2} failed={len(bad_terms)} {marker}')",
                                                 "print(f'DOCTERM-SUMMARY checked=2 failed=0 {marker}')"))
        result = self.save(BAD_TERMS='Foo.nope n')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('driver failure: docstring-term summary claims 0 failure(s) but 1 DOCTERM line(s) parsed',
                      result.stdout)

    def test_docscan_only_accepts_baselined_docstring_violations(self):
        (self.trusted / 'lint-baseline.txt').write_text('docString TauCeti.c\nsimpNF TauCeti.z\n')
        result = self.save(UNDOCUMENTED='TauCeti.c')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.saved.exists())

    def test_a_scan_saved_under_other_inputs_fails_as_a_driver_failure(self):
        self.assertEqual(self.save().returncode, 0)
        self.seal()
        other = self.prepare('other-inputs')
        result = self.lint(LINT_ENV_INPUTS=str(other), LINT_DOCSCAN_RESULT=str(self.saved))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('driver failure', result.stdout)

    def test_a_writable_or_unsealed_result_is_refused_before_anything_runs(self):
        self.assertEqual(self.save().returncode, 0)
        before = self.scans()
        result = self.lint(LINT_ENV_INPUTS=str(self.inputs), LINT_DOCSCAN_RESULT=str(self.saved))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('must be read-only', result.stdout)
        self.assertIn('driver failure: the saved docstring scan was rejected', result.stdout)
        self.seal()
        link = self.root / 'host/link.txt'
        link.symlink_to(self.saved)
        cases = [
            ({'LINT_DOCSCAN_RESULT': str(link), 'LINT_ENV_INPUTS': str(self.inputs)}, 'not a regular file'),
            ({'LINT_DOCSCAN_RESULT': str(self.saved)}, 'needs sealed LINT_ENV_INPUTS'),
        ]
        for env, message in cases:
            with self.subTest(message=message):
                result = self.lint(**env)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(message, result.stdout)
        result = self.lint('--docscan-only', LINT_ENV_INPUTS=str(self.inputs), LINT_DOCSCAN_RESULT=str(self.saved))
        self.assertEqual(result.returncode, 1)
        self.assertIn('for a full check only', result.stdout)
        self.assertEqual(self.scans(), before)

    def test_saving_needs_docscan_only_and_sealed_inputs(self):
        result = self.lint(LINT_ENV_INPUTS=str(self.inputs), LINT_DOCSCAN_SAVE=str(self.saved))
        self.assertEqual(result.returncode, 1)
        self.assertIn('needs --docscan-only', result.stdout)
        result = self.lint('--docscan-only', LINT_DOCSCAN_SAVE=str(self.saved))
        self.assertEqual(result.returncode, 1)
        self.assertIn('needs sealed LINT_ENV_INPUTS', result.stdout)
        self.assertEqual(self.scans(), 0)

    def test_an_edited_saved_scan_fails_its_tallies(self):
        self.assertEqual(self.save().returncode, 0)
        text = self.saved.read_text().replace('DOCSCAN-ALL TauCeti.b documented\n', '')
        self.saved.write_text(text)
        self.seal()
        result = self.lint(LINT_ENV_INPUTS=str(self.inputs), LINT_DOCSCAN_RESULT=str(self.saved))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('driver failure: the saved docstring scan was rejected', result.stdout)

    def test_a_rewrite_after_the_save_never_matches_the_digest(self):
        # An edit that keeps every tally passes the full run's validation; the digest is what catches it.
        rewritten = self.root / 'rewritten'
        result = self.save(REWRITE_SAVED=str(self.saved), REWRITTEN=str(rewritten))
        for _ in range(1000):
            if rewritten.exists():
                break
            time.sleep(0.005)
        self.assertTrue(rewritten.exists())
        self.assertIn('TauCeti.z documented', self.saved.read_text())
        if result.returncode == 0:
            [digest] = self.digests(result.stdout)
            self.assertNotEqual(digest, hashlib.sha256(self.saved.read_bytes()).hexdigest())
        else:
            self.assertIn('changed while it was validated', result.stdout)
            self.assertEqual(self.digests(result.stdout), [])
        self.seal()
        result = self.lint(LINT_ENV_INPUTS=str(self.inputs), LINT_DOCSCAN_RESULT=str(self.saved))
        self.assertEqual(result.returncode, 0, 'the tallies alone accept the rewrite: ' + result.stdout)


if __name__ == '__main__':
    unittest.main()
