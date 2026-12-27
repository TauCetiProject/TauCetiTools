"""Local entry points use the shared checks without GitHub or a second build."""

import contextlib
import importlib.util
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "tauceti_tools/assets/scripts"
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("local_checks", SCRIPTS / "local_checks.py")
checks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checks)


class LocalChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, self.previous)
        self.env = patch.dict(os.environ, TAUCETI_PROJECT_ROOT=str(self.root))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.org")
        (self.root / "TauCeti").mkdir()
        (self.root / "TauCeti.lean").write_text("module\n")
        (self.root / "TauCeti/A.lean").write_text("module\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("remote", "add", "origin", "https://github.com/TauCetiProject/TauCeti.git")
        self.git("update-ref", "refs/remotes/origin/main", self.base)

    def git(self, *args):
        return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL, text=True).strip()

    def test_verify_orders_sources_before_one_build_and_reuses_ci_helpers(self):
        calls = []
        with (
            patch.object(checks, "run", side_effect=lambda name, *a, **kw: calls.append(name)),
            patch.object(checks, "execute", side_effect=lambda argv, **kw: calls.append(argv[:2]) or 0),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(checks.main(["verify"]), 0)
        self.assertLess(calls.index("check_source_options.py"), calls.index(["lake", "build"]))
        self.assertEqual(calls.count(["lake", "build"]), 1)
        self.assertEqual(calls.count("local_axioms.py"), 1)
        self.assertEqual(calls.count("lint-style.sh"), 1)
        self.assertEqual(calls.count("local_lint.py"), 1)

    def test_new_file_length_and_import_boundary(self):
        selected = checks.scope(self.root, self.base, "ordinary")
        with patch.object(checks, "run"):
            (self.root / "TauCeti/New.lean").write_text("\n" * 1251)
            selected = checks.scope(self.root, self.base, "ordinary")
            with self.assertRaisesRegex(checks.Violation, "1250 lines"):
                checks.sources(self.root, selected)
            (self.root / "TauCeti/New.lean").write_text("public import TauCetiReview\n")
            with self.assertRaisesRegex(checks.Violation, "roadmap/review"):
                checks.sources(self.root, selected)

    def test_lint_runs_the_shared_pr_diff_guards_on_the_working_tree(self):
        selected = checks.scope(self.root, self.base, "ordinary")
        with patch.object(checks, "run"), contextlib.redirect_stdout(io.StringIO()):
            # Untracked scratch outside the library is not PR content.
            (self.root / "NOTES.md").write_text("scratch\n")
            checks.sources(self.root, selected)
            # A tracked edit outside the library is.
            (self.root / "scripts").mkdir()
            (self.root / "scripts/tool.py").write_text("print()\n")
            self.git("add", "scripts/tool.py")
            with self.assertRaisesRegex(checks.Violation, "human merge: scripts/tool.py"):
                checks.sources(self.root, selected)
            self.git("rm", "-q", "--cached", "scripts/tool.py")
            (self.root / "TauCeti/A.lean").write_text("module\n" + "".join(f"-- {i}\n" for i in range(3001)))
            with self.assertRaisesRegex(checks.Violation, "too large to review"):
                checks.sources(self.root, selected)
            # The Lake-pin bump exemption from the line caps applies locally too.
            (self.root / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n")
            self.git("add", "lean-toolchain")
            checks.sources(self.root, selected)
        # Nothing was staged or committed by the measurement.
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "lean-toolchain")

    def test_base_override_measures_from_the_given_revision(self):
        (self.root / "TauCeti/B.lean").write_text("".join(f"-- {i}\n" for i in range(1500)))
        self.git("add", ".")
        self.git("commit", "-qm", "batch parent adds a long file")
        parent = self.git("rev-parse", "HEAD")
        with patch.object(checks, "run"), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(checks.Violation, "1250 lines"):
                checks.sources(self.root, checks.scope(self.root, self.base, "ordinary"))
            checks.sources(self.root, checks.scope(self.root, parent, "ordinary"))

    def test_lint_runs_ci_dot_notation_lint_scoped_like_ci(self):
        calls = []

        def record(name, *args, **kwargs):
            if name == "lint-dot-notation.py":
                base = Path(args[args.index("--base-source-root") + 1]) if "--base-source-root" in args else None
                calls.append((args, base is not None and (base / "A.lean").is_file()))

        (self.root / "TauCeti/A.lean").write_text("module\n-- edited\n")
        with patch.object(checks, "run", side_effect=record), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(checks.main(["dot-notation"]), 0)
            (self.root / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n")
            self.git("add", "lean-toolchain")
            self.assertEqual(checks.main(["dot-notation"]), 0)
        (scoped, base_extracted), (full, _) = calls
        self.assertTrue(base_extracted)
        self.assertEqual(scoped[scoped.index("--source-root") + 1], self.root / "TauCeti")
        self.assertEqual(Path(scoped[scoped.index("--only-modules") + 1]).name, "modules.txt")
        self.assertEqual(scoped[scoped.index("--baseline") + 1], checks.SCRIPTS / "lint-dot-notation-baseline.txt")
        # A Lake-pin change checks the whole library, as CI does.
        self.assertNotIn("--only-modules", full)

    def shims(self, policy="ordinary"):
        """Run the real shim check in local_checks' scope; its exit status, output and arguments."""
        seen = []

        def capture(name, *args, **kwargs):
            command = [sys.executable, str(SCRIPTS / name), *map(str, args)]
            done = subprocess.run(command, capture_output=True, text=True)
            seen.append((done.returncode, done.stdout + done.stderr, args))

        with patch.object(checks, "run", side_effect=capture):
            checks.shims(self.root, checks.scope(self.root, self.base, policy), policy)
        (result,) = seen
        return result

    def commit_shim_registry(self):
        """A base whose registry tracks Old.lean, beside an unregistered shim the base let through."""
        (self.root / "TauCeti/Old.lean").write_text("module\n/-! A temporary Mathlib shim. -/\n")
        (self.root / "TauCeti/Missed.lean").write_text("module\n/-! A temporary Mathlib shim. -/\n")
        entry = '[{"sources": ["TauCeti/Old.lean"], "modules": ["Mathlib.Absent"], "note": "n"}]\n'
        (self.root / "TauCeti/mathlib-shims.json").write_text(entry)
        self.git("add", ".")
        self.git("commit", "-qm", "registry")
        self.base = self.git("rev-parse", "HEAD")

    def test_shims_scan_only_changed_sources(self):
        self.commit_shim_registry()
        (self.root / "TauCeti/A.lean").write_text("module\n-- edited\n")
        status, output, args = self.shims()
        self.assertIn("--changed-paths", args)
        self.assertEqual(status, 0, output)  # Missed.lean is the base's, so it is not read again

    def test_shims_reject_an_unregistered_shim_in_a_changed_source(self):
        self.commit_shim_registry()
        shim = "module\n/-! A temporary Mathlib shim. -/\n"
        for name, tracked in (("A.lean", True), ("New.lean", False)):
            with self.subTest(name):
                (self.root / "TauCeti" / name).write_text(shim)
                status, output, args = self.shims()
                self.assertIn("--changed-paths", args)
                self.assertEqual(status, 2, output)
                self.assertIn(f"TauCeti/{name}", output)
                self.assertNotIn("Missed.lean", output)
                if tracked:
                    self.git("checkout", "-q", "--", f"TauCeti/{name}")

    def test_shims_scan_every_changed_source(self):
        self.commit_shim_registry()
        for name in ("A.lean", "New.lean", "Z.lean"):
            (self.root / "TauCeti" / name).write_text("module\n/-! A temporary Mathlib shim. -/\n")
        status, output, _ = self.shims()
        self.assertEqual(status, 2, output)
        for name in ("A.lean", "New.lean", "Z.lean"):
            self.assertIn(f"TauCeti/{name}", output)

    def test_shims_reject_a_source_dropped_from_the_registry(self):
        self.commit_shim_registry()
        (self.root / "TauCeti/mathlib-shims.json").write_text("[]\n")
        status, output, args = self.shims()
        self.assertIn("--changed-paths", args)
        self.assertEqual(status, 2, output)
        # The coverage scan's own message: the registry ratchet would also reject this, later.
        self.assertIn("missing from TauCeti/mathlib-shims.json", output)
        self.assertIn("TauCeti/Old.lean", output)

    def test_shims_keep_the_full_scan_when_the_diff_is_not_enough(self):
        self.commit_shim_registry()
        with self.subTest("bump policy"):
            status, output, args = self.shims("bump")
            self.assertNotIn("--changed-paths", args)
            self.assertIn("Missed.lean", output)
        with self.subTest("path that is not one line"):
            odd = self.root / "TauCeti/odd\nname.lean"
            odd.write_text("module\n")
            status, output, args = self.shims()
            self.assertNotIn("--changed-paths", args)
            self.assertIn("Missed.lean", output)
            odd.unlink()
        with self.subTest("dependency pin"):
            (self.root / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n")
            self.git("add", "lean-toolchain")
            status, output, args = self.shims()
            self.assertNotIn("--changed-paths", args)
            self.assertIn("Missed.lean", output)

    def test_scratch_directories_are_removed_on_failure_even_when_read_only(self):
        scratch_root = self.root / "scratch"
        scratch_root.mkdir()
        outside = self.root / "outside.txt"
        outside.write_text("not ours\n")
        outside.chmod(0o400)
        with patch.object(tempfile, "tempdir", str(scratch_root)):
            with self.assertRaises(RuntimeError):
                with checks.scratch("local-dot-notation-") as directory:
                    self.assertEqual(directory.parent, scratch_root)  # TMPDIR, through tempfile
                    locked = directory / "TauCeti/Locked"
                    locked.mkdir(parents=True)
                    (locked / "A.lean").write_text("module\n")
                    locked.chmod(0o500)
                    hidden = directory / "TauCeti/Hidden"
                    (hidden / "Deeper").mkdir(parents=True)
                    hidden.chmod(0)
                    (directory / "TauCeti/Outside").symlink_to(outside)
                    raise RuntimeError("check failed")
        self.assertEqual(list(scratch_root.iterdir()), [])
        self.assertEqual(outside.stat().st_mode & 0o777, 0o400)  # removal never chmods through a link

    def test_signal_landing_as_cleanup_starts_still_removes_the_directory(self):
        scratch_root = self.root / "scratch"
        scratch_root.mkdir()
        block = checks._block_termination
        calls = []

        def interrupted():
            calls.append(None)
            if len(calls) == 2:  # the call at the start of cleanup
                raise checks.Terminated(signal.SIGTERM)
            return block()

        with (
            patch.object(tempfile, "tempdir", str(scratch_root)),
            patch.object(checks, "_block_termination", side_effect=interrupted),
        ):
            with self.assertRaises(checks.Terminated):
                with checks.scratch("local-shims-") as directory:
                    (directory / "base").mkdir()
        self.assertEqual(list(scratch_root.iterdir()), [])

    def test_base_tree_streams_without_an_archive_and_failures_leave_nothing(self):
        scratch_root = self.root / "scratch"
        scratch_root.mkdir()
        (self.root / "TauCeti/A.lean").write_text("module\n-- edited\n")
        seen = []

        def record(name, *args, **kwargs):
            base = Path(args[args.index("--base-source-root") + 1])
            seen.append(sorted(p.name for p in base.parent.iterdir()))
            self.assertEqual((base / "A.lean").read_text(), "module\n")

        selected = checks.scope(self.root, self.base, "ordinary")
        with patch.object(tempfile, "tempdir", str(scratch_root)):
            with patch.object(checks, "run", side_effect=record):
                checks.dot_notation(self.root, selected, self.root / "modules.txt")
            self.assertEqual(seen, [["TauCeti"]])  # no base.tar beside the tree
            with self.assertRaises(subprocess.CalledProcessError):
                checks.dot_notation(self.root, dict(selected, merge_base="0" * 40), self.root / "modules.txt")
            with patch.object(checks, "run", side_effect=subprocess.CalledProcessError(1, "lint")):
                with self.assertRaises(subprocess.CalledProcessError):
                    checks.dot_notation(self.root, selected, self.root / "modules.txt")
        self.assertEqual(list(scratch_root.iterdir()), [])

    def terminated_child(self, body, scratch_root):
        """Run `body` under the local checks' signal handling, SIGTERM it once it reports ready."""
        program = "\n".join(
            [
                "import importlib.util, subprocess, sys, time",
                f"sys.path.insert(0, {str(SCRIPTS)!r})",
                f"spec = importlib.util.spec_from_file_location('local_checks', {str(SCRIPTS / 'local_checks.py')!r})",
                "checks = importlib.util.module_from_spec(spec)",
                "spec.loader.exec_module(checks)",
                "checks.handle_termination()",
                "try:",
                textwrap.indent(textwrap.dedent(body).strip("\n"), "    "),
                "except checks.Terminated as stop:",
                "    checks.reap_stopped()",
                "    raise SystemExit(128 + stop.number)",
            ]
        )
        child = subprocess.Popen(
            [sys.executable, "-c", program],
            env=dict(os.environ, TMPDIR=str(scratch_root), PYTHONPATH=str(SCRIPTS.parents[2])),
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(child.stdout.close)
        self.assertEqual(child.stdout.readline().strip(), "ready")
        child.send_signal(signal.SIGTERM)
        return child.wait(timeout=30)

    @unittest.skipUnless(hasattr(signal, "SIGTERM") and os.name == "posix", "POSIX signals")
    def test_sigterm_removes_nested_scratch_directories_and_kills_the_running_check(self):
        scratch_root = self.root / "scratch"
        scratch_root.mkdir()
        code = self.terminated_child(
            """
            with checks.scratch("local-checks-") as outer, checks.scratch("local-dot-notation-") as inner:
                (inner / "TauCeti").mkdir()
                (inner / "TauCeti/A.lean").write_text("module\\n")
                (inner / "TauCeti").chmod(0o500)
                print("ready", flush=True)
                subprocess.run(["sleep", "60"], check=True)
            """,
            scratch_root,
        )
        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assertEqual(list(scratch_root.iterdir()), [])

    @unittest.skipUnless(hasattr(signal, "SIGTERM") and os.name == "posix", "POSIX signals")
    def test_sigterm_lets_the_running_check_finish_its_own_cleanup(self):
        scratch_root = self.root / "scratch"
        scratch_root.mkdir()
        marker = self.root / "trap-ran"
        script = self.root / "check.sh"
        grandchild = self.root / "grandchild.pid"
        script.write_text(f"trap 'touch {marker}' EXIT\nsleep 60 &\necho $! > {grandchild}\necho ready\nwait\n")

        def stop_grandchild():  # a signal to the checks' PID alone does not reach it
            with contextlib.suppress(FileNotFoundError, ValueError, ProcessLookupError):
                os.kill(int(grandchild.read_text()), signal.SIGKILL)

        self.addCleanup(stop_grandchild)
        code = self.terminated_child(
            f"""
            with checks.scratch("local-checks-"):
                checks.execute(["bash", {str(script)!r}])
            """,
            scratch_root,
        )
        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assertTrue(marker.exists())  # not SIGKILLed: lint-style.sh's trap removes its own copy
        self.assertEqual(list(scratch_root.iterdir()), [])

    @unittest.skipUnless(hasattr(signal, "SIGTERM") and os.name == "posix", "POSIX signals")
    def test_sigterm_while_idle_in_python_removes_the_scratch_directory(self):
        scratch_root = self.root / "scratch"
        scratch_root.mkdir()
        code = self.terminated_child(
            """
            with checks.scratch("local-shims-") as directory:
                (directory / "mathlib-shims.json").write_text("{}")
                print("ready", flush=True)
                time.sleep(60)
            """,
            scratch_root,
        )
        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assertEqual(list(scratch_root.iterdir()), [])

    def test_unknown_scope_never_runs_checks(self):
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        with patch.object(checks, "run") as run:
            with self.assertRaisesRegex(ValueError, "no local canonical"):
                checks.main(["test"])
        run.assert_not_called()

    def test_moving_an_existing_long_file_is_not_a_new_file(self):
        (self.root / "TauCeti/A.lean").write_text("module\n" + "-- existing content\n" * 1200)
        self.git("add", ".")
        self.git("commit", "-qm", "existing long module")
        base = self.git("rev-parse", "HEAD")
        self.git("mv", "TauCeti/A.lean", "TauCeti/Moved.lean")
        with patch.object(checks, "run"):
            checks.sources(self.root, checks.scope(self.root, base, "ordinary"))

    def test_broad_policies_keep_whole_library_source_style(self):
        for policy, changed_only in (("ordinary", "1"), ("bump", "0"), ("full-lint", "0")):
            with patch.object(checks, "run") as run, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(checks.main(["style", "--policy", policy]), 0)
                self.assertEqual(run.call_args.kwargs["env"]["LINT_CHANGED_ONLY"], changed_only)

    def test_module_system_audits_the_library_unless_scoped_to_a_list(self):
        modules = self.root / "modules.txt"
        modules.write_text("TauCeti.A\n")
        with patch.object(checks, "execute", return_value=0) as call, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(checks.main(["module-system", "--modules", str(modules)]), 0)
            self.assertEqual(call.call_args.args[0][:4], ["lake", "env", "lean", "--run"])
            self.assertEqual(len(call.call_args.args[0]), 5)  # the whole library, as before: no list is passed
            self.assertEqual(checks.main(["module-system", "--scoped", "--modules", str(modules)]), 0)
            self.assertEqual(call.call_args.args[0][5:], ["--modules", str(modules.resolve())])
            with self.assertRaisesRegex(ValueError, "--scoped needs --modules"):
                checks.main(["module-system", "--scoped"])
            with self.assertRaisesRegex(ValueError, "module-system phase only"):
                checks.main(["axioms", "--scoped", "--modules", str(modules)])

    @unittest.skipUnless(os.environ.get("TAUCETI_LAKE_FIXTURE"), "set TAUCETI_LAKE_FIXTURE for real Lake drivers")
    def test_real_module_system_scoped_to_the_restored_modules(self):
        toolchain = os.environ.get("ELAN_TOOLCHAIN", "leanprover/lean4:v4.36.0-rc2")
        (self.root / "lean-toolchain").write_text(toolchain + "\n")
        (self.root / "lakefile.toml").write_text(
            'name = "fixture"\ndefaultTargets = ["TauCeti"]\n[[lean_lib]]\nname = "TauCeti"\nglobs = ["TauCeti.*"]\n'
        )
        (self.root / "TauCeti/Z.lean").write_text("module\n")
        (self.root / "TauCeti/Plain.lean").write_text("theorem plain : True := trivial\n")
        env = dict(os.environ, LAKE_ARTIFACT_CACHE="false", LAKE_NO_CACHE="true")
        built = subprocess.run(
            ["lake", "build", "--iofail", "+TauCeti.A", "+TauCeti.Plain"], env=env, capture_output=True, text=True
        )
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)  # the root and Z stay unbuilt

        def audit(*names, scoped=True):
            listing = self.root / "audited.txt"
            listing.write_text("".join(f"{name}\n" for name in names))
            argv = ["module-system", *(["--scoped"] if scoped else []), "--modules", str(listing)]
            ran = subprocess.run(
                [sys.executable, str(SCRIPTS / "local_checks.py"), *argv],
                cwd=self.root,
                env=dict(env, TAUCETI_PROJECT_ROOT=str(self.root)),
                capture_output=True,
                text=True,
            )
            return ran.returncode, ran.stdout + ran.stderr

        self.assertEqual(audit("TauCeti.A")[0], 0)
        self.assertEqual(audit()[0], 0)  # an empty list is a valid, empty audit
        code, message = audit("TauCeti.A", "TauCeti.Z")
        self.assertEqual(code, 1)
        self.assertIn("no `.olean` for TauCeti.Z", message)
        code, message = audit("TauCeti.Plain")
        self.assertEqual(code, 1)
        self.assertIn("TauCeti.Plain", message)
        self.assertEqual(audit("TauCeti.A", scoped=False)[0], 1)  # the whole library needs every output

    @unittest.skipUnless(os.environ.get("TAUCETI_LAKE_FIXTURE"), "set TAUCETI_LAKE_FIXTURE for real Lake drivers")
    def test_real_lake_drivers_and_failure_exits(self):
        toolchain = os.environ.get("ELAN_TOOLCHAIN", "leanprover/lean4:v4.36.0-rc2")
        (self.root / "lean-toolchain").write_text(toolchain + "\n")
        (self.root / ".gitignore").write_text(".lake/\n")
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in ("LocalTest.lean", "LocalLintMain.lean"):
            shutil.copyfile(SCRIPTS / name, scripts / name)
        (scripts / "local-checks.sh").write_text(f'exec "{sys.executable}" "{SCRIPTS / "local_checks.py"}" "$@"\n')
        (self.root / "lakefile.toml").write_text(
            'name = "fixture"\ndefaultTargets = ["TauCeti"]\ntestDriver = "localTest"\nlintDriver = "localLint"\n'
            '[[lean_lib]]\nname = "TauCeti"\nglobs = ["TauCeti.*"]\n'
            '[[lean_exe]]\nname = "localTest"\nroot = "scripts.LocalTest"\n'
            '[[lean_exe]]\nname = "localLint"\nroot = "scripts.LocalLintMain"\n'
        )
        env = dict(os.environ, LAKE_ARTIFACT_CACHE="false", LAKE_NO_CACHE="true")

        def lake(*args, cwd=None):
            return subprocess.run(["lake", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=120)

        built = lake("build", "--iofail")
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        tested = lake("test")
        self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)
        outside = lake("-d", str(self.root), "test", cwd=self.root.parent)
        self.assertEqual(outside.returncode, 0, outside.stdout + outside.stderr)
        (self.root / "TauCeti/A.lean").write_text("module\npublic axiom bad : False\n")
        self.assertEqual(lake("build", "--iofail").returncode, 0)
        bad = lake("test")
        self.assertNotEqual(bad.returncode, 0, bad.stdout + bad.stderr)
        self.assertIn("axiom declaration", bad.stdout + bad.stderr)
        (self.root / "TauCeti/A.lean").write_text("module\nset_option maxHeartbeats 0\n")
        lint = lake("-d", str(self.root), "lint", cwd=self.root.parent)
        self.assertNotEqual(lint.returncode, 0, lint.stdout + lint.stderr)
        self.assertIn("set_option", lint.stdout + lint.stderr)
        (self.root / "TauCeti/A.lean").write_text("module\n#check Nat\n")
        self.assertNotEqual(lake("build", "--iofail").returncode, 0)


if __name__ == "__main__":
    unittest.main()
