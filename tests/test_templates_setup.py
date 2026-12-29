"""Exercise setup previews and PR creation against local Git repositories."""

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tauceti_tools.cli import main
from tauceti_tools.credentials import app_setup
from tauceti_tools.deployment import app_manifest
from tauceti_tools.doctor import Finding
from tauceti_tools.project import CANONICAL, ConfigError, load
from tauceti_tools.templates import ASSETS, configuration_pr, materialize, run_script, write_project


class SetupFixture(unittest.TestCase):
    def setUp(self):
        from tauceti_tools.scaffold import initial_configuration

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "tauceti.toml"
        self.config.write_text(initial_configuration("one/Project", "human") +
                               '\n[tools.tools]\nrepo="TauCetiProject/TauCetiTools"\nref="' + "a" * 40 +
                               '"\n[tools.review]\nrepo="TauCetiProject/TauCetiReview"\nref="' + "b" * 40 + '"\n')
        self.project = load(str(self.config))


class SetupTemplateTests(SetupFixture):
    def test_import_notices_stay_scoped_to_the_canonical_repository(self):
        shared = self.root / "shared"
        materialize(self.project, shared)
        subprocess.run(
            [sys.executable, "-c",
             "import conflicts; assert conflicts.REPO == 'one/Project'; "
             "assert conflicts.stale_imports.REPO == 'taucetiproject/tauceti'; "
             "conflicts.open_prs = lambda: []; "
             "conflicts.warn_stale_imports = lambda *a: calls.append(a); "
             "calls = []; conflicts.sweep(); assert not calls"],
            cwd=shared / "pr_status", env={**os.environ, "GH_REPO": "one/Project"}, check=True,
        )

    def test_runtime_environment_exports_the_configured_merge_backend(self):
        self.assertEqual(self.project.environment()["TAUCETI_MERGE_BACKEND"], "github-queue")
        self.project.raw["merge"] = {"backend": "bors"}
        self.assertEqual(self.project.environment()["TAUCETI_MERGE_BACKEND"], "bors")

    def test_generated_content_and_roadmap_ignore_lake_without_replacing_rules(self):
        for role in ("content", "roadmap"):
            with self.subTest(role=role):
                checkout = self.root / role
                checkout.mkdir()
                subprocess.run(["git", "init", "-q", str(checkout)], check=True)
                ignore = checkout / ".gitignore"
                ignore.write_text("existing-rule")
                self.assertIn(".gitignore", write_project(self.project, checkout, role))
                self.assertEqual(ignore.read_text(), "existing-rule\n/.lake/\n")
                self.assertNotIn(".gitignore", write_project(self.project, checkout, role))
                (checkout / ".lake").mkdir()
                (checkout / ".lake/artifact").touch()
                subprocess.run(["git", "-C", str(checkout), "check-ignore", "-q", ".lake/artifact"], check=True)

    def test_minimal_setup_keeps_lean_and_policy_and_loads_scripts_at_runtime(self):
        checkout = self.root / "checkout"
        checkout.mkdir()
        (checkout / "scripts").mkdir()
        (checkout / "scripts/fleet_runner.py").write_text("existing project customization\n")
        (checkout / "scripts/lint-baseline.txt").write_text("existing baseline\n")
        written = write_project(self.project, checkout)
        self.assertLess(len(written), 35)
        for name in ("Axioms.lean", "ModuleSystem.lean", "lint-nolints-allowlist.txt"):
            self.assertTrue((checkout / "scripts" / name).is_file())
        for name in ("bors_observation.py", "claims_access.py", "fleet_recovery.py", "stack_policy_fixtures.json"):
            self.assertFalse((checkout / "scripts" / name).exists())
        self.assertEqual((checkout / "scripts/fleet_runner.py").read_text(), "existing project customization\n")
        self.assertEqual((checkout / "scripts/lint-baseline.txt").read_text(), "existing baseline\n")
        for name in ("claims-access.yml", "pick-runner.yml", "roadmap-label.yml"):
            self.assertFalse((checkout / ".github/workflows" / name).exists())
        shared = self.root / "shared"
        materialize(self.project, shared, policy_dir=checkout / "scripts")
        for name in ("ci_status.py", "housekeeping.py", "prepare_docs.py", "lint-env.sh"):
            self.assertTrue((shared / name).is_file())
        self.assertEqual((shared / "lint-baseline.txt").read_text(), "existing baseline\n")
        self.assertIn("Prepare pinned shared tools", (checkout / ".github/workflows/ci.yml").read_text())

    def test_enabled_templates_and_shared_entrypoints_pin_external_actions(self):
        self.project.raw["features"].update(docs=True, progress=True, claims=True, zulip=True,
                                            fleet=True, security_audit=True)
        self.project.raw["tools"]["progress"] = {"repo": "TauCetiProject/TauCetiProgress", "ref": "c" * 40}
        for role in ("content", "roadmap", "ci"):
            checkout = self.root / role
            checkout.mkdir()
            write_project(self.project, checkout, role)
            for path in checkout.rglob("*.yml"):
                for action, ref in re.findall(r"uses:\s+((?:actions/|leanprover/)[^@\s]+)@([^\s#]+)", path.read_text()):
                    self.assertRegex(ref, r"^[0-9a-f]{40}$", f"{path}: {action}")
        for path in (".github/actions/setup/action.yml", ".github/workflows/pr-build.yml",
                     ".github/workflows/publish-lake-cache.yml"):
            text = (ASSETS.parent.parent / path).read_text()
            self.assertNotRegex(text, r"uses:\s+actions/[^@\s]+@v\d")
        self.assertTrue((self.root / "content/.github/workflows/claims-access.yml").is_file())
        self.assertTrue((self.root / "content/.github/workflows/pick-runner.yml").is_file())

    def test_pr_status_has_no_zulip_sink_with_announcements_enabled_or_disabled(self):
        for enabled in (False, True):
            with self.subTest(zulip=enabled):
                self.project.raw["features"]["zulip"] = enabled
                checkout = self.root / f"posting-{enabled}"
                checkout.mkdir()
                write_project(self.project, checkout)
                workflow = (checkout / ".github/workflows/pr-status.yml").read_text()
                self.assertNotIn("ZULIP_", workflow)
                self.assertNotIn("--labels-only", workflow)
                self.assertIn("scripts/pr_status/batch.py", workflow)
                self.assertFalse((checkout / ".github/workflows/zulip-healthcheck.yml").exists())

    def test_members_read_is_requested_and_registered_only_to_list_a_signers_team(self):
        from tauceti_tools.project import parse
        from tauceti_tools.scaffold import initial_configuration

        cases = [("one/Project", None, False), ("one/Project", "*", False), ("one/Project", "alice, bob", False),
                 ("one/Project", "@one/reviewers", True), ("TauCetiProject/TauCeti", None, True),
                 ("TauCetiProject/TauCeti", "*", False)]
        pins = self.config.read_text().partition("\n[tools.tools]")
        for index, (repository, signers, expected) in enumerate(cases):
            with self.subTest(repository=repository, signers=signers):
                text = initial_configuration(repository, "human") + "".join(pins[1:])
                if signers:
                    text += f'[review]\nsigners = "{signers}"\n'
                checkout = self.root / f"signers-{index}"
                checkout.mkdir()
                project = parse(text.encode())
                write_project(project, checkout)
                workflow = (checkout / ".github/workflows/pr-status.yml").read_text()
                self.assertEqual(workflow.count("permission-members: read"), int(expected))
                # The App a project is told to register can mint the token its workflow asks for.
                self.assertEqual(app_manifest(project, "automation")["default_permissions"].get("members"),
                                 "read" if expected else None)
                self.assertEqual("Organization permissions: Members: Read-only" in app_setup(project, "automation")[1][1],
                                 expected)
                self.assertNotIn("members", app_manifest(project, "collector")["default_permissions"])

    def test_app_permission_prerequisite_precedes_registration(self):
        _, steps = app_setup(self.project, "automation", organization=True)
        self.assertIn("organization owner or an authorized GitHub App manager", steps[0])
        self.assertIn("404", steps[0])
        self.assertIn("does not itself grant permission to install", steps[0])

    def test_successful_repair_exits_zero_without_running_an_unrelated_report(self):
        for apply in (False, True):
            with self.subTest(apply=apply), patch("tauceti_tools.doctor.repair") as repair, \
                    patch("tauceti_tools.doctor.diagnose") as diagnose, redirect_stdout(io.StringIO()):
                args = ["doctor", "--conf", str(self.config), "--fix", "workflows"]
                self.assertEqual(main(args + (["--apply"] if apply else [])), 0)
                repair.assert_called_once()
                diagnose.assert_not_called()
        with patch("tauceti_tools.doctor.repair", side_effect=ConfigError("push failed")), \
                patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(main(["doctor", "--conf", str(self.config), "--fix", "workflows", "--apply"]), 2)
        with patch("tauceti_tools.doctor.diagnose", return_value=[Finding("test", "failed", "missing", "present")]), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(main(["doctor", "--conf", str(self.config)]), 1)



class BumpGuardDispatchTests(SetupFixture):
    def setUp(self):
        super().setUp()
        self.base = self.root / "base"
        self.candidate = self.root / "candidate with spaces"
        manifest = {"packages": [
            {"name": "cslib", "type": "git", "url": "https://github.com/leanprover/cslib",
             "rev": "a" * 40, "inputRev": "main", "inherited": False},
            {"name": "mathlib", "type": "git",
             "url": "https://github.com/leanprover-community/mathlib4",
             "rev": "b" * 40, "inputRev": "master", "inherited": True},
        ]}
        for directory in (self.base, self.candidate):
            directory.mkdir()
            (directory / "lakefile.toml").write_text('name = "Project"\n')
            (directory / "lean-toolchain").write_text("leanprover/lean4:v4.36.0-rc1\n")
            (directory / "lake-manifest.json").write_text(json.dumps(manifest))
            manifest["packages"][0]["rev"] = "c" * 40
        self.calls = self.root / "guard-call"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        python = bin_dir / "python3"
        python.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = "-m" ] && [ "$2" = "tauceti_tools" ] && '
            '[ "$3" = "upstreams" ] && [ "$4" = "guard" ]; then\n'
            '  printf "%s\\n" "$@" > "$GUARD_CALL"\n'
            '  exit "$GUARD_EXIT"\n'
            'fi\n'
            'exec "$GUARD_PYTHON" "$@"\n'
        )
        python.chmod(0o755)
        self.env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
                        GUARD_PYTHON=sys.executable, GUARD_CALL=str(self.calls),
                        GUARD_EXIT="0", TAUCETI_REPO=self.project.content,
                        TAUCETI_CONF_SNAPSHOT=str(self.config))

    def run_guard(self):
        shared = self.root / "shared"
        materialize(self.project, shared)
        return subprocess.run(
            ["bash", str(shared / "check-bump.sh"), str(self.base), str(self.base), str(self.candidate)],
            env=self.env, capture_output=True, text=True,
        )

    def test_materialized_downstream_dispatches_cslib_only_bump_and_preserves_exit_status(self):
        for status in (0, 7):
            with self.subTest(status=status):
                self.env["GUARD_EXIT"] = str(status)
                result = self.run_guard()
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertEqual(self.calls.read_text().splitlines(), [
                    "-m", "tauceti_tools", "upstreams", "guard", "--conf", str(self.config),
                    "--base", str(self.base), "--merge-base", str(self.base),
                    "--checkout", str(self.candidate),
                ])

    def test_legacy_and_unconfigured_projects_keep_mathlib_guard(self):
        for mode in ("canonical", "no-snapshot", "no-repository"):
            with self.subTest(mode=mode):
                with patch.dict(self.env):
                    self.project.raw["repositories"]["content"] = "one/Project"
                    if mode == "canonical":
                        self.project.raw["repositories"]["content"] = CANONICAL
                        self.env["TAUCETI_REPO"] = CANONICAL
                    elif mode == "no-snapshot":
                        self.env.pop("TAUCETI_CONF_SNAPSHOT")
                    else:
                        self.env.pop("TAUCETI_REPO")
                    result = self.run_guard()
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("mathlib rev unchanged but the manifest changed", result.stdout)
                    self.assertFalse(self.calls.exists())


class SetupPRTests(SetupFixture):
    def setUp(self):
        super().setUp()
        self.remote = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.git("init", "--bare", "--initial-branch=trunk", str(self.remote))
        self.git("clone", str(self.remote), str(self.seed))
        self.git("-C", str(self.seed), "config", "user.name", "Setup Test")
        self.git("-C", str(self.seed), "config", "user.email", "setup@example.com")
        (self.seed / "README.md").write_text("Initial repository\n")
        self.git("-C", str(self.seed), "add", "README.md")
        self.git("-C", str(self.seed), "commit", "-m", "Initial")
        self.git("-C", str(self.seed), "push", "origin", "trunk")
        self.clones = []
        self.prs = []
        self.fail_push = False
        self.fail_pr = False
        self.existing = ""
        self.real_run = subprocess.run

    @staticmethod
    def git(*args):
        return subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=" + os.devnull, *args],
                              check=True, capture_output=True, text=True).stdout

    def mock_run(self, command, **kwargs):
        if command[:3] == ["gh", "api", "--paginate"]:
            return subprocess.CompletedProcess(command, 0, self.existing, "")
        if command[:3] == ["gh", "repo", "clone"]:
            directory = Path(command[4])
            self.clones.append(directory)
            result = self.real_run(["git", "clone", self.remote.as_uri(), str(directory)], check=True, capture_output=True)
            for key, value in (("commit.gpgsign", "false"), ("core.hooksPath", os.devnull)):
                self.real_run(["git", "-C", str(directory), "config", key, value], check=True)
            return result
        if command[:3] == ["gh", "pr", "create"]:
            self.prs.append((command, Path(command[command.index("--body-file") + 1]).read_text()))
            if self.fail_pr:
                raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess(command, 0)
        if command[:3] == ["git", "config", "--get"]:
            value = "Setup Test" if command[-1] == "user.name" else "setup@example.com"
            return subprocess.CompletedProcess(command, 0, value + "\n", "")
        if "push" in command and self.fail_push:
            return subprocess.CompletedProcess(command, 1)
        if "stdout" not in kwargs and not kwargs.get("capture_output"):
            kwargs["stdout"] = subprocess.PIPE
            kwargs["stderr"] = subprocess.PIPE
        return self.real_run(command, **kwargs)

    def prepare(self, apply=False):
        output = io.StringIO()
        with patch("tauceti_tools.templates.subprocess.run", side_effect=self.mock_run), redirect_stdout(output):
            configuration_pr(self.project, apply=apply)
        return output.getvalue()

    def test_preview_apply_reuse_branch_and_clean_temporary_checkouts(self):
        preview = self.prepare()
        self.assertFalse(self.clones[-1].exists())
        self.assertFalse(self.prs)
        applied = self.prepare(apply=True)
        self.assertFalse(self.clones[-1].exists())
        branch = re.search(r"Setup branch: (\S+)", preview)[1]
        self.assertIn("Setup branch: " + branch, applied)
        command, body = self.prs[0]
        self.assertEqual(command[command.index("--repo") + 1], "one/Project")
        self.assertEqual(command[command.index("--base") + 1], "trunk")
        self.assertEqual(command[command.index("--head") + 1], branch)
        self.assertIn("Roadmap: none", body)
        self.assertIn(branch, self.git("--git-dir", str(self.remote), "branch", "--list"))

    def test_changed_configuration_changes_branch(self):
        first = self.prepare()
        self.project.raw["features"]["claims"] = True
        second = self.prepare()
        self.assertNotEqual(re.search(r"Setup branch: (\S+)", first)[1],
                            re.search(r"Setup branch: (\S+)", second)[1])
        self.assertTrue(all(not p.exists() for p in self.clones))

    def test_existing_pr_does_not_create_a_clone(self):
        self.existing = "https://github.com/one/Project/pull/1\n"
        self.assertIn(self.existing.strip(), self.prepare(apply=True))
        self.assertFalse(self.clones)

    def test_merged_setup_needs_no_pr_and_cleans_clone(self):
        applied = self.prepare(apply=True)
        branch = re.search(r"Setup branch: (\S+)", applied)[1]
        self.git("--git-dir", str(self.remote), "update-ref", "refs/heads/trunk", "refs/heads/" + branch)
        self.assertIn("Already configured; no PR needed", self.prepare(apply=True))
        self.assertEqual(len(self.prs), 1)
        self.assertFalse(self.clones[-1].exists())

    def test_preview_failure_cleans_clone(self):
        with patch("tauceti_tools.templates.write_project", side_effect=ValueError("render failed")):
            with self.assertRaisesRegex(ValueError, "render failed"):
                self.prepare()
        self.assertFalse(self.clones[-1].exists())

    def test_failed_push_or_pr_creation_retains_prepared_commit(self):
        for failure in ("fail_push", "fail_pr"):
            with self.subTest(failure=failure):
                setattr(self, failure, True)
                with self.assertRaises((ConfigError, subprocess.CalledProcessError)):
                    self.prepare(apply=True)
                setattr(self, failure, False)
                directory = self.clones[-1]
                self.assertTrue(directory.exists())
                self.assertEqual(self.git("-C", str(directory), "log", "-1", "--format=%s").strip(),
                                 "Configure shared Tau Ceti project tooling")


class RunScriptTests(unittest.TestCase):
    def test_shell_scripts_start_the_bash_found_on_path(self):
        # On Windows a bare "bash" is looked up in System32 before PATH, which starts the WSL
        # launcher when WSL is installed, even when Git Bash is first on PATH.
        for found, expected in (("/opt/first-on-path/bash", "/opt/first-on-path/bash"), (None, "bash")):
            with self.subTest(found=found), patch("tauceti_tools.templates.bootstrap", return_value=None), \
                    patch("tauceti_tools.templates.shutil.which", return_value=found) as which, \
                    patch("tauceti_tools.templates.subprocess.Popen") as call:
                call.return_value.__enter__.return_value.wait.return_value = 0
                self.assertEqual(run_script("lake-cache-get.sh", ["."]), 0)
                command = call.call_args.args[0]
                self.assertEqual(command[0], expected)
                self.assertEqual(Path(command[1]).name, "lake-cache-get.sh")
                self.assertEqual(command[2:], ["."])
                which.assert_called_once_with("bash")


@unittest.skipUnless(os.name == "posix", "POSIX signals")
class ScriptSignalTests(unittest.TestCase):
    def test_sigterm_reaches_the_script_which_cleans_up_before_the_wrapper_exits(self):
        with tempfile.TemporaryDirectory() as name:
            marker = Path(name) / "cleaned"
            script = (
                "import signal, sys, time\n"
                "def stop(number, frame):\n"
                f"    open({str(marker)!r}, 'w').close()\n"
                "    sys.exit(7)\n"
                "signal.signal(signal.SIGTERM, stop)\n"
                "print('ready', flush=True)\n"
                "time.sleep(60)\n"
            )
            (Path(name) / "scripts").mkdir()
            (Path(name) / "scripts/stopper.py").write_text(script)
            wrapper = (
                "from pathlib import Path\n"
                "from unittest.mock import patch\n"
                "import tauceti_tools.templates as templates\n"
                f"with patch.object(templates, 'ASSETS', Path({name!r})), "
                "patch.object(templates, 'bootstrap', return_value=None):\n"
                "    raise SystemExit(templates.run_script('stopper.py', []))\n"
            )
            root = Path(__file__).resolve().parents[1]
            outer = subprocess.Popen(
                [sys.executable, "-c", wrapper],
                env=dict(os.environ, PYTHONPATH=str(root)),
                stdout=subprocess.PIPE,
                text=True,
            )
            with outer:
                self.assertEqual(outer.stdout.readline().strip(), "ready")
                outer.terminate()  # the wrapper alone, as a timeout that signals one PID does
                self.assertEqual(outer.wait(timeout=30), 7)
            self.assertTrue(marker.exists())

    def test_signals_before_the_script_starts_are_held_for_it(self):
        from unittest.mock import Mock

        from tauceti_tools.templates import ForwardedSignals

        signals = ForwardedSignals()
        signals.handle(15, None)
        self.assertEqual(signals.pending, [15])
        process = Mock()
        signals.attach(process)
        process.send_signal.assert_called_once_with(15)
        process.send_signal.side_effect = ValueError("unsupported signal on Windows")
        signals.handle(2, None)  # must not escape the handler


if __name__ == "__main__":
    unittest.main()
