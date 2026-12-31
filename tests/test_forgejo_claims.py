"""Qualified claim identity, credentials and unavailable native observations."""

import base64
import copy
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tauceti_tools.ci_candidate import RepositoryIdentity
from tauceti_tools.claims import ForgejoGitClaim, qualified_claim_key, script_path
from tauceti_tools.forge import Forge, ForgeError, RepositoryRef
from tauceti_tools.git_credentials import scoped_git_environment


class NativeClaims(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.forge = Forge("forgejo", "https://source.example")
        self.identity = RepositoryIdentity(RepositoryRef(self.forge, "team/claims"), 41)
        self.source = RepositoryIdentity(RepositoryRef(self.forge, "team/content"), 42)
        self.row = {"id": 41, "full_name": "team/claims", "has_actions": False, "archived": False, "mirror": False}
        self.client = SimpleNamespace(forge=self.forge, repository=Mock(side_effect=lambda *_: copy.deepcopy(self.row)))

    def claim(self, **kwargs):
        values = dict(
            source=self.source,
            client=self.client,
            token="native-token",
            credential_origin=self.forge,
            cache_base=self.root / "claims",
        )
        return ForgejoGitClaim(self.identity, "review/7/" + "a" * 40, "worker-nonce", **(values | kwargs))

    def test_source_keys_are_origin_and_native_id_qualified_and_case_stable(self):
        key = qualified_claim_key(self.source, "review/7/" + "a" * 40)
        self.assertRegex(key, r"^v2/[0-9a-f]{64}$")
        aliases = RepositoryIdentity(RepositoryRef(self.forge, "TEAM/CONTENT"), 42)
        self.assertEqual(key, qualified_claim_key(aliases, "review/7/" + "a" * 40))
        renamed = RepositoryIdentity(RepositoryRef(self.forge, "another/transferred"), 42)
        self.assertEqual(key, qualified_claim_key(renamed, "review/7/" + "a" * 40))
        for source in [
            RepositoryIdentity(self.source.repository, 43),
            RepositoryIdentity(RepositoryRef(Forge("forgejo", "https://other.example"), "team/content"), 42),
        ]:
            self.assertNotEqual(key, qualified_claim_key(source, "review/7/" + "a" * 40))

    def test_lease_repository_defaults_to_the_shared_one_and_keeps_the_same_key(self):
        from tauceti_tools import claims

        self.addCleanup(claims._lease_repository_ids.clear)
        claims._lease_repository_ids.clear()
        self.assertIs(claims.forgejo_lease_repository(self.source, self.client, {}), self.source)
        tauceti = RepositoryIdentity(RepositoryRef(self.forge, "TauCetiProject/TauCeti"), 1)
        self.client.repository.side_effect = lambda ref: {"id": 4, "full_name": ref.name}
        shared = claims.forgejo_lease_repository(tauceti, self.client, {})
        self.assertEqual(shared, RepositoryIdentity(RepositoryRef(self.forge, "TauCetiProject/tauceti-claims"), 4))
        override = {"TAUCETI_FORGEJO_CLAIM_REPO": "taucetiproject/TAUCETI"}
        self.assertIs(claims.forgejo_lease_repository(tauceti, self.client, override), tauceti)
        self.client.repository.side_effect = lambda *_: copy.deepcopy(self.row)
        claims._lease_repository_ids.clear()
        lease = claims.forgejo_lease_repository(
            self.source, self.client, {"TAUCETI_FORGEJO_CLAIM_REPO": " team/claims "}
        )
        self.assertEqual(lease, self.identity)
        in_content = ForgejoGitClaim(
            self.source,
            "review/7/" + "a" * 40,
            "worker-nonce",
            source=self.source,
            client=self.client,
            token="native-token",
            credential_origin=self.forge,
            cache_base=self.root / "claims",
        )
        moved = self.claim()
        self.assertEqual(moved.key, in_content.key)
        self.assertEqual(moved.env["CLAIM_GIT_URL"], "https://source.example/team/claims.git")
        self.assertNotEqual(moved.directory, in_content.directory, "each repository keeps its own private cache")
        claims._lease_repository_ids.clear()
        self.client.repository.side_effect = ForgeError("down")
        with self.assertRaises(ForgeError):
            claims.forgejo_lease_repository(self.source, self.client, {"TAUCETI_FORGEJO_CLAIM_REPO": "team/claims"})
        for value in ("claims", "   ", "https://source.example/team/claims"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                claims.forgejo_lease_repository(self.source, self.client, {"TAUCETI_FORGEJO_CLAIM_REPO": value})

    def test_an_unplaceable_lease_is_unavailable_and_never_falls_back(self):
        from tauceti_tools import claims

        self.addCleanup(claims._lease_repository_ids.clear)
        claims._lease_repository_ids.clear()
        self.client.repository.side_effect = ForgeError("down")
        with patch.object(ForgejoGitClaim, "_run") as git:
            lease = claims.forgejo_lease(
                self.source,
                "branch/7",
                "worker-nonce",
                client=self.client,
                token="native-token",
                credential_origin=self.forge,
                cache_base=self.root / "claims",
                environment={"TAUCETI_FORGEJO_CLAIM_REPO": "team/claims"},
            )
            self.assertIsInstance(lease, claims.UnavailableLease)
            self.assertEqual(lease.acquire(), 2)
            self.assertEqual(lease.command("renew"), 2)
            self.assertFalse(lease.held)
            self.assertEqual(lease.release(), 0)
            git.assert_not_called()

    def test_a_lease_in_the_lease_repository_never_touches_the_content_repository(self):
        from tauceti_tools import claims

        self.addCleanup(claims._lease_repository_ids.clear)
        claims._lease_repository_ids.clear()
        claim = claims.forgejo_lease(
            self.source,
            "review/7/" + "a" * 40,
            "worker-nonce",
            client=self.client,
            token="native-token",
            credential_origin=self.forge,
            cache_base=self.root / "claims",
            environment={"TAUCETI_FORGEJO_CLAIM_REPO": "team/claims"},
        )
        self.assertEqual(claim.repository_identity, self.identity)
        self.assertEqual(claim.env["CLAIM_GIT_URL"], "https://source.example/team/claims.git")
        calls = []
        with patch.object(ForgejoGitClaim, "_run", side_effect=lambda verb: calls.append(verb) or 0):
            self.assertEqual(claim.acquire(), 0)
            claim.command("renew")
            claim.command("release")
        self.assertEqual(calls, ["acquire", "renew", "release"], "one claim.sh command each, all against the lease repository")
        self.assertEqual(
            {c.args[0].name for c in self.client.repository.call_args_list}, {"team/claims"}, "nor its API row"
        )

    def test_claim_sh_validates_peer_leases_and_keeps_forgejos_refusal(self):
        remote = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        env = {
            **os.environ,
            "CLAIM_REPO": "team/content",
            "CLAIM_GIT_URL": "file://" + str(remote),
            "CLAIM_GITDIR": str(self.root / "scratch.git"),
            "TAUCETI_WORKER_ID": "this-worker",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }

        def claim(*args):
            return subprocess.run(["bash", str(script_path()), *args], env=env, capture_output=True, text=True)

        def plant(key, message):
            tree = subprocess.run(
                ["git", "-C", str(remote), "hash-object", "-t", "tree", "-w", "/dev/null"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            oid = subprocess.run(
                ["git", "-C", str(remote), "commit-tree", tree],
                input=message,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            subprocess.run(["git", "-C", str(remote), "update-ref", "refs/tauceti-claims/" + key, oid], check=True)

        self.assertEqual(claim("acquire", "v2/live", "600").returncode, 0)
        base = {"schema": "tauceti-claim/v1", "owner": "peer"}
        plant("v2/empty", "")
        plant("v2/negative", json.dumps(base | {"resource": "v2/negative", "expires_at": -1}))
        plant("v2/float", json.dumps(base | {"resource": "v2/float", "expires_at": 2000000000.0}))
        plant("v2/foreign", json.dumps(base | {"resource": "v2/other", "expires_at": 2000000000}))
        for key in ("v2/empty", "v2/negative", "v2/foreign"):
            self.assertEqual(claim("acquire", key, "600").returncode, 2, key)
        self.assertEqual(claim("acquire", "v2/float", "600").returncode, 1, "an integral float is a valid expiry")
        hook = remote / "hooks" / "pre-receive"
        hook.write_text(
            "#!/bin/sh\necho \"Forgejo: User 'bot' is not allowed to push to repository 'team/content'.\" >&2\nexit 1\n"
        )
        hook.chmod(0o755)
        refused = claim("release", "v2/live")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("is not allowed to push", refused.stderr, "a refused release keeps Forgejo's reason")

    def test_claim_sh_works_when_git_needs_an_explicit_bare_repository(self):
        remote = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        env = {
            **os.environ,
            "CLAIM_REPO": "team/content",
            "CLAIM_GIT_URL": "file://" + str(remote),
            "CLAIM_GITDIR": str(self.root / "scratch.git"),
            "TAUCETI_WORKER_ID": "this-worker",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.bareRepository",
            "GIT_CONFIG_VALUE_0": "explicit",
        }

        def claim(*args):
            return subprocess.run(["bash", str(script_path()), *args], env=env, capture_output=True, text=True)

        for args in (("acquire", "v2/live", "600"), ("read", "v2/live"), ("list",), ("release", "v2/live")):
            result = claim(*args)
            self.assertEqual(result.returncode, 0, (args, result.stderr))
            if args == ("list",):
                self.assertIn("v2/live", result.stdout)

    def test_claim_sh_resolves_a_relative_remote_from_its_scratch_repository(self):
        remote = self.root / "claims" / "remote.git"
        caller = self.root / "elsewhere" / "work"
        caller.mkdir(parents=True)
        # What `../remote.git` would name from the caller's directory.
        wrong = self.root / "elsewhere" / "remote.git"
        for path in (remote, wrong):
            subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
        scratch = self.root / "claims" / "scratch.git"
        env = {
            **os.environ,
            "CLAIM_REPO": "team/content",
            "CLAIM_GIT_URL": "../remote.git",
            "CLAIM_GITDIR": str(scratch),
            "TAUCETI_WORKER_ID": "this-worker",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.bareRepository",
            "GIT_CONFIG_VALUE_0": "explicit",
        }

        def claim(*args, **extra):
            return subprocess.run(
                ["bash", str(script_path()), *args], env={**env, **extra}, cwd=caller, capture_output=True, text=True
            )

        def refs(path):
            command = ["git", "--git-dir", str(path), "for-each-ref", "--format=%(refname)"]
            return subprocess.run(command, check=True, capture_output=True, text=True).stdout.split()

        # First with a fresh scratch repository, then with its existing matching origin.
        for key, extra in (("review/fresh", {}), ("review/fixed", {"CLAIM_FIXED_REMOTE": "1"})):
            result = claim("acquire", key, "600", **extra)
            self.assertEqual(result.returncode, 0, (key, result.stderr))
            self.assertIn(f"refs/tauceti-claims/{key}", refs(remote))
            self.assertEqual(refs(wrong), [])
            lease = json.loads(claim("read", key, **extra).stdout)
            self.assertEqual(lease["owner"], "this-worker")
            result = claim("release", key, **extra)
            self.assertEqual(result.returncode, 0, (key, result.stderr))
            self.assertEqual(refs(remote), [])

    def test_missing_push_access_or_actions_is_a_loud_configuration_error(self):
        claim = self.claim()
        for change, needle in [
            ({"has_actions": True}, "Actions enabled"),
            ({"permissions": {"push": False, "pull": True}}, "cannot push"),
        ]:
            self.client.repository.side_effect = lambda *_, change=change: self.row | change
            with self.subTest(change=change), patch.object(ForgejoGitClaim, "_run") as git:
                with patch("sys.stderr", new_callable=io.StringIO) as errors:
                    self.assertEqual(claim.acquire(), 2)
                git.assert_not_called()
                self.assertIn("configuration error", claim.last_error)
                self.assertIn("claim: configuration error", errors.getvalue())
                self.assertIn(needle, errors.getvalue())
        self.client.repository.side_effect = lambda *_: self.row | {"permissions": {"push": True}}

        def refused(verb):
            claim._errors = b"remote: Forgejo: User 'bot' is not allowed to push to repository 'team/claims'."
            return 2

        with patch.object(ForgejoGitClaim, "_run", side_effect=refused):
            with patch("sys.stderr", new_callable=io.StringIO) as errors:
                self.assertEqual(claim.acquire(), 2)
        self.assertIn("cannot push to team/claims", errors.getvalue())

        def slow(verb):
            claim._errors = b"fatal: unable to access: Operation timed out"
            return 2

        with patch.object(ForgejoGitClaim, "_run", side_effect=slow):
            self.assertEqual(claim.acquire(), 2)
        self.assertEqual(claim.last_error, "native claim Git transport unavailable", "an outage is not misreported")

    def test_origin_mismatch_fails_before_cache_or_api_work(self):
        with self.assertRaises(ValueError):
            self.claim(credential_origin=Forge("forgejo", "https://other.example"))
        self.client.repository.assert_not_called()
        self.assertFalse((self.root / "claims").exists())

    def test_native_commands_use_the_pinned_helper_and_clean_credential_environment(self):
        with patch.dict(
            os.environ,
            TAUCETI_CLAIM_SH="/candidate/helper",
            GH_TOKEN="other-secret",
            GIT_TRACE="1",
            TAUCETI_QUALIFIED_ONLY="true",
        ):
            claim = self.claim()
        self.assertEqual(claim.script, str(script_path()))
        self.assertNotIn("GH_TOKEN", claim.env)
        self.assertNotIn("GIT_TRACE", claim.env)
        self.assertNotIn("TAUCETI_QUALIFIED_ONLY", claim.env)
        with patch.object(ForgejoGitClaim, "_run", return_value=0):
            self.assertEqual(claim.acquire(), 0)
        self.assertEqual(self.client.repository.call_count, 2)
        config = (claim.directory / "config").read_text()
        self.assertIn(self.identity.repository.clone_url, config)
        self.assertNotIn("native-token", config)

    def test_source_actions_and_identity_changes_are_unavailable_not_ownership(self):
        claim = self.claim()
        for change in [
            {"id": 99},
            {"id": True},
            {"full_name": "other/claims"},
            {"has_actions": True},
            {"has_actions": 0},
            {"archived": True},
            {"mirror": True},
        ]:
            with self.subTest(change=change), patch.object(ForgejoGitClaim, "_run") as git:
                self.client.repository.side_effect = lambda *_, change=change: self.row | change
                claim.held = True
                self.assertEqual(claim.command("renew"), 2)
                self.assertFalse(claim.held)
                git.assert_not_called()

    def test_post_write_identity_change_never_reports_acquired(self):
        claim = self.claim()
        self.client.repository.side_effect = [self.row, self.row | {"id": 99}]
        with patch.object(ForgejoGitClaim, "_run", return_value=0):
            self.assertEqual(claim.acquire(), 2)
        self.assertFalse(claim.held)

    def test_api_outages_and_forbidden_reads_are_unavailable(self):
        claim = self.claim()
        for status in [401, 403, 404, 503]:
            with self.subTest(status=status), patch.object(ForgejoGitClaim, "_run") as git:
                self.client.repository.side_effect = ForgeError("unavailable", status=status)
                self.assertEqual(claim.acquire(), 2)
                git.assert_not_called()
        self.client.repository.side_effect = lambda *_: copy.deepcopy(self.row)
        with patch.object(ForgejoGitClaim, "_run", return_value=0):
            self.assertEqual(claim.command("holds"), 0)
        self.assertTrue(claim.held)

    def test_uncertain_acquisition_still_releases_its_remote_lease(self):
        claim = self.claim()
        self.client.repository.side_effect = [self.row, ForgeError("lost response", status=503)]
        with patch.object(ForgejoGitClaim, "_run", return_value=0):
            self.assertEqual(claim.acquire(), 2)
        self.assertFalse(claim.held)
        self.client.repository.side_effect = lambda *_: copy.deepcopy(self.row)
        with patch.object(ForgejoGitClaim, "_run", return_value=0) as run:
            claim.release()
            run.assert_called_once_with("release")

    def test_native_ttl_must_be_positive_and_bounded(self):
        for ttl in (0, -1, 86401, True, 1.5):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                self.claim(ttl=ttl)

    def test_empty_xdg_cache_uses_the_home_cache_and_relative_paths_are_rejected(self):
        with patch.dict(os.environ, XDG_CACHE_HOME=""):
            claim = self.claim(cache_base=None)
        self.assertEqual(claim.directory.parent, Path.home() / ".cache/tauceti-claims")
        with self.assertRaises(ValueError):
            self.claim(cache_base=Path("candidate-cache"))

    def test_release_reports_an_outage_for_retry_without_skipping_identity_checks(self):
        claim = self.claim()
        self.client.repository.side_effect = ForgeError("unavailable", status=503)
        with patch.object(ForgejoGitClaim, "_run") as run:
            self.assertEqual(claim.release(), 2)
            run.assert_not_called()
        self.assertEqual(claim.last_error, "native claim repository binding unavailable")
        self.client.repository.side_effect = lambda *_: copy.deepcopy(self.row)
        with patch.object(ForgejoGitClaim, "_run", return_value=0):
            self.assertEqual(claim.release(), 0)

    def test_release_waits_for_an_inflight_renew_and_blocks_late_heartbeats(self):
        claim = self.claim()
        entered, proceed = threading.Event(), threading.Event()
        calls = []

        def run(verb):
            if verb == "renew":
                entered.set()
                self.assertTrue(proceed.wait(5))
            calls.append(verb)
            return 0

        with patch.object(ForgejoGitClaim, "_run", side_effect=run):
            claim.thread = threading.Thread(target=lambda: claim.command("renew"))
            claim.thread.start()
            self.assertTrue(entered.wait(5))
            with ThreadPoolExecutor(max_workers=1) as pool:
                released = pool.submit(claim.release)
                try:
                    self.assertTrue(claim.stop.wait(5))
                    self.assertFalse(released.done())
                    self.assertEqual(calls, [])
                finally:
                    proceed.set()
                self.assertEqual(released.result(timeout=5), 0)
            self.assertEqual(claim.command("renew"), 1)
        self.assertEqual(calls, ["renew", "release"])
        self.assertFalse(claim.held)

    def test_existing_cache_cannot_redirect_authenticated_git_operations(self):
        claim = self.claim()
        claim._prepare()
        config = claim.directory / "config"
        original = config.read_bytes()
        for key, value in (
            ("http.https://source.example/.sslVerify", "false"),
            ("http.https://source.example/.followRedirects", "true"),
            ("http.https://source.example/.proxy", "https://other.example"),
            ("remote.origin.pushurl", "https://other.example/team/claims.git"),
            ("include.path", str(self.root / "other-config")),
        ):
            with self.subTest(key=key):
                config.write_bytes(original)
                subprocess.run([claim.git, "-C", str(claim.directory), "config", "--local", key, value], check=True)
                with patch.object(ForgejoGitClaim, "_run") as run:
                    self.assertEqual(claim.acquire(), 2)
                    self.assertEqual(claim.last_error, "native claim cache setup unavailable")
                    run.assert_not_called()

    def test_only_acquire_takes_the_longer_limit(self):
        self.assertIsNone(self.claim().acquire_timeout, "other leases keep the usual limit")
        for value in (0, 601, 1.5, True, "90"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.claim(acquire_timeout=value)
        claim = self.claim(acquire_timeout=90)
        limits = []

        class Process:
            pid, returncode = 0, 0

            def communicate(self, timeout=None):
                limits.append(timeout)
                return b"", b""

        with patch("tauceti_tools.claims.subprocess.Popen", return_value=Process()):
            for verb in ("acquire", "renew", "release"):
                self.assertEqual(claim._run(verb), 0)
        self.assertEqual(limits, [90, 30, 30])
        claim = self.claim()
        limits.clear()
        with patch("tauceti_tools.claims.subprocess.Popen", return_value=Process()):
            claim._run("acquire")
        self.assertEqual(limits, [30])

    def test_timeout_stops_children_even_after_their_pipes_are_closed(self):
        claim = self.claim()
        claim.command_timeout = 0.2
        ready = self.root / "ready"
        child = self.root / "child.py"
        child.write_text(
            "import os, signal, time\n"
            "from pathlib import Path\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "os.close(1); os.close(2)\n"
            f"Path({str(ready)!r}).write_text(str(os.getpid()))\n"
            "while True: time.sleep(1)\n"
        )
        helper = self.root / "timeout.sh"
        # Only this test replaces the pinned helper with a controlled process tree.
        helper.write_text(f"{shlex.quote(sys.executable)} {shlex.quote(str(child))} &\nwait\n")
        claim.script = str(helper)
        popen = subprocess.Popen

        def started(*args, **kwargs):
            process = popen(*args, **kwargs)
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "child must start before the communication timeout begins")
            return process

        try:
            with patch("tauceti_tools.claims.subprocess.Popen", side_effect=started):
                self.assertEqual(claim._run("acquire"), 2)
            status = Path(f"/proc/{ready.read_text()}/stat")
            deadline = time.monotonic() + 5
            while status.exists():
                try:
                    if status.read_text().split()[2] == "Z":
                        break
                except FileNotFoundError:
                    break
                self.assertLess(time.monotonic(), deadline, "a timed-out child must stop executing")
                time.sleep(0.01)
        finally:
            if ready.exists():
                try:
                    os.kill(int(ready.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_git_credentials_are_scoped_without_ambient_headers_helpers_or_traces(self):
        parent = {
            "PATH": os.environ["PATH"],
            "HOME": "/operator",
            "GIT_CONFIG_COUNT": "9",
            "GIT_CONFIG_VALUE_0": "old-secret",
            "GIT_TRACE_CURL": "1",
            "GIT_SSL_NO_VERIFY": "1",
            "GH_TOKEN": "github-secret",
            "HTTPS_PROXY": "other-proxy",
        }
        env = scoped_git_environment(self.forge, "native-token", parent=parent)
        settings = {
            env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))
        }
        self.assertEqual(settings["credential.helper"], "")
        self.assertEqual(settings["http.followRedirects"], "false")
        self.assertEqual(settings["http.sslVerify"], "true")
        self.assertEqual(
            settings["http.https://source.example/.extraheader"],
            "AUTHORIZATION: basic " + base64.b64encode(b"x-access-token:native-token").decode(),
        )
        for value in ["old-secret", "github-secret"]:
            self.assertNotIn(value, str(env))
        self.assertEqual(env["HTTPS_PROXY"], "other-proxy")
        self.assertNotIn("GIT_TRACE_CURL", env)
        self.assertNotIn("GIT_SSL_NO_VERIFY", env)

    def test_redirect_cannot_send_a_native_git_credential_to_another_origin(self):
        received = []

        class Target(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.headers.get("Authorization"))
                self.send_response(404)
                self.end_headers()

            def log_message(self, *_):
                pass

        target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        thread = threading.Thread(target=target.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(target.server_close)
        self.addCleanup(target.shutdown)
        authorization = []

        class Redirect(Target):
            def do_GET(self):
                authorization.append(self.headers.get("Authorization"))
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/other.git/info/refs")
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        forge = Forge("forgejo", f"http://127.0.0.1:{server.server_port}")
        self.identity = RepositoryIdentity(RepositoryRef(forge, "team/claims"), 41)
        self.forge, self.client.forge = forge, forge
        claim = self.claim()
        self.assertEqual(claim.acquire(), 2)
        self.assertTrue(authorization)
        self.assertEqual(received, [])
