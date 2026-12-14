"""lint-env.sh's LINT_IMPORT_ALL: a changed-only lint with every module imported.

The queue worker's early lint of a prepared batch lints only the changed modules, but some
verdicts depend on what else is imported: a simpNF check that stops at its typeclass heartbeat
limit in the whole library passes in the changed modules' closure. With LINT_IMPORT_ALL=1 the
driver imports the whole module list (`--import-all`) and still lints only the selected modules.
"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / 'tauceti_tools/assets/scripts'
MODULES = ['A', 'B', 'C']

# `lake env lean <docscan source>` stands for the docstring scan: a passing scan.
LAKE = textwrap.dedent('''\
    import os, pathlib, re, sys
    if not sys.argv[2].endswith('lean'):
        os.execv(sys.argv[2], sys.argv[2:])
    source = pathlib.Path(sys.argv[-1]).read_text()
    marker = re.search(r'DOCSCAN-COMPLETE-[a-f0-9]+', source)[0]
    linter = re.search(r'LINTERSET-COMPLETE-[a-f0-9]+', source)[0]
    print('LINTERSET base ' + linter)
    print('DOCSCAN-SUMMARY scanned=0 documented=0 undocumented=0 nolints=0 ' + marker)
    print('DOCTERM-SUMMARY checked=0 failed=0 ' + marker)
    ''')

# The compiled `#lint` driver: records its flags, the modules it lints and the modules the
# `--import-all` file names, and passes.
DRIVER = textwrap.dedent('''\
    import json, os, pathlib, sys
    args = sys.argv[1:]
    flags, imported = [], None
    while args and args[0].startswith('--'):
        flag = args.pop(0)
        flags.append(flag)
        if flag in ('--import-all', '--downstream-unused-arguments'):
            imported = pathlib.Path(args.pop(0)).read_text().split()
    tag, marker, modules, *linters = args
    pathlib.Path(os.environ['CALLED']).write_text(json.dumps(
        {'flags': flags, 'linted': pathlib.Path(modules).read_text().split(), 'imported': imported}))
    print(f'-- Found 0 errors in 1 declarations (plus 0 automatically generated ones) in TauCeti with {len(linters)} linters')
    print(pathlib.Path(marker).read_text().strip())
    ''')


class ImportAll(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = root = Path(temporary.name)
        (root / 'pr/TauCeti').mkdir(parents=True)
        (root / 'pr/.lake/tmp').mkdir(parents=True)
        for module in MODULES:
            (root / f'pr/TauCeti/{module}.lean').write_text('theorem t : True := trivial\n')
        trusted = root / 'trusted'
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
        scope = root / 'scope.txt'
        scope.write_text('TauCeti.B\n')
        self.env = {**os.environ, 'PATH': f"{root / 'bin'}:{os.environ['PATH']}",
                    'TAUCETI_PROJECT_ROOT': str(root / 'pr'), 'TAUCETI_TRUSTED_SCRIPTS': str(trusted),
                    'TMPDIR': str(root / 'pr/.lake/tmp'), 'LINT_ONLY_MODULES': str(scope),
                    'LINT_CHANGED_ONLY': '1', 'LINT_ENV_INPUTS': '', 'WATCHDOG_TOOLCHAIN': '',
                    'LINT_IMPORT_ALL': '', 'LINT_DRIVER_EXE': str(root / 'drivers/lint-env-driver'),
                    'CALLED': str(root / 'called.json')}

    def lint(self, **env):
        return subprocess.run(['bash', str(self.root / 'trusted/lint-env.sh')], text=True,
                              capture_output=True, env={**self.env, **env})

    def called(self):
        return json.loads((self.root / 'called.json').read_text())

    def test_import_all_imports_every_module_and_lints_the_selected_ones(self):
        result = self.lint(LINT_IMPORT_ALL='1')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('LINT-ENV: PASS', result.stdout)
        self.assertIn('linting 1 selected module(s) with all 3 modules imported', result.stdout)
        called = self.called()
        self.assertEqual(called['flags'], ['--only-listed', '--import-all'])
        self.assertEqual(called['linted'], ['TauCeti.B'])
        self.assertEqual(called['imported'], [f'TauCeti.{m}' for m in MODULES])

    def test_without_it_the_changed_only_lint_imports_only_its_selection(self):
        for value in ('', '0'):
            result = self.lint(LINT_IMPORT_ALL=value)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn('modules imported', result.stdout)
            called = self.called()
            self.assertEqual(called['flags'], ['--only-listed'])
            self.assertEqual(called['linted'], ['TauCeti.B'])
            self.assertIsNone(called['imported'])

    def test_it_needs_a_changed_only_run(self):
        result = self.lint(LINT_IMPORT_ALL='1', LINT_CHANGED_ONLY='0')
        self.assertEqual(result.returncode, 1)
        self.assertIn('LINT_IMPORT_ALL requires LINT_CHANGED_ONLY=1', result.stderr)
        result = self.lint(LINT_IMPORT_ALL='yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('invalid LINT_IMPORT_ALL', result.stderr)
        self.assertFalse((self.root / 'called.json').exists())


if __name__ == '__main__':
    unittest.main()
