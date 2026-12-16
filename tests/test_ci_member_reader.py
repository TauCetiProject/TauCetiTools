"""Exercise the retained reader against real Git entries and untrusted API data."""

import base64
import contextlib
import hashlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from tauceti_tools import ci_candidate as cc
from tauceti_tools import ci_candidate_workflow as cw
from tauceti_tools.forge import AmbiguousWrite, ForgeError, Incomplete
from tests.test_ci_candidate import context, policy, request


class RetainedReader(unittest.TestCase):
    def test_git_entries_parents_and_blob_metadata_are_verified(self):
        config = policy()
        original = request(config)
        with tempfile.TemporaryDirectory() as directory:
            remote = Path(directory) / "remote.git"
            executable = shutil.which("git")
            env = dict(
                PATH=os.defpath,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_CONFIG_GLOBAL="/dev/null",
                GIT_AUTHOR_NAME="Fixture",
                GIT_AUTHOR_EMAIL="fixture@example.invalid",
                GIT_COMMITTER_NAME="Fixture",
                GIT_COMMITTER_EMAIL="fixture@example.invalid",
            )
            subprocess.run([executable, "init", "--bare", "--quiet", str(remote)], env=env, check=True)

            def git(*args, data=None):
                return (
                    subprocess.run(
                        [executable, f"--git-dir={remote}", *args], env=env, input=data, capture_output=True, check=True
                    )
                    .stdout.decode()
                    .strip()
                )

            empty_tree = git("mktree", data=b"")
            parent = git("commit-tree", empty_tree, data=b"Accepted source head\n")
            members = (cc.Member(17, parent),)
            raw = cc.member_manifest_bytes(original.epoch, original.request_id, members)
            blob_id = git("hash-object", "-w", "--stdin", data=raw)
            original_transfer = cw.ci_git.run_process_group

            def local_transfer(command, env, timeout):
                command = [remote.as_uri() if arg == config.source.repository.clone_url else arg for arg in command]
                return original_transfer(command, env, timeout)

            class Client:
                forge = config.credential_origin

                def __init__(self, blob):
                    self.blob = blob

                def request(self, method, path):
                    if path == f"repos/{config.source.repository.name}":
                        return {"id": config.source.native_id, "full_name": config.source.repository.name}
                    expected = f"repos/{config.source.repository.name}/git/blobs/{blob_id}"
                    if method != "GET" or path != expected:
                        raise AssertionError("unexpected native read")
                    return self.blob

            ordinary = f"100644 blob {blob_id}\t{cc.MEMBER_MANIFEST_FILE}\n"
            variants = [
                ordinary,
                ordinary + f"100644 blob {blob_id}\tother\n",
                ordinary.replace("100644", "100755"),
                ordinary.replace("100644", "120000"),
                ordinary.replace(cc.MEMBER_MANIFEST_FILE, "wrong.json"),
                f"040000 tree {empty_tree}\t{cc.MEMBER_MANIFEST_FILE}\n",
            ]
            good_blob = {
                "sha": blob_id,
                "size": len(raw),
                "encoding": "base64",
                "content": base64.b64encode(raw).decode(),
            }
            with patch.object(cw.ci_git, "run_process_group", local_transfer):
                for index, entry in enumerate(variants):
                    tree = git("mktree", data=entry.encode())
                    commit = git("commit-tree", tree, "-p", parent, data=b"Retain membership\n")
                    descriptor = cc.MemberManifest(commit, hashlib.sha256(raw).hexdigest(), 1, len(raw))
                    req = replace(original, members=(), member_manifest=descriptor)
                    git("update-ref", req.manifest_ref, commit)
                    with self.subTest(entry=entry):
                        if index == 0:
                            bound, actual = cw.retained_members(
                                req, config, context(req, config), token="native-token", client=Client(good_blob)
                            )
                            self.assertEqual(bound.accepted_members, members)
                            self.assertEqual(actual, raw)
                        else:
                            reason = "exactly one data file" if index == 1 else "ordinary data file"
                            with self.assertRaisesRegex(ValueError, reason):
                                cw.retained_members(req, config, context(req, config), client=Client(good_blob))
                tree = git("mktree", data=ordinary.encode())
                commit = git("commit-tree", tree, "-p", parent, data=b"Valid retention\n")
                descriptor = cc.MemberManifest(commit, hashlib.sha256(raw).hexdigest(), 1, len(raw))
                req = replace(original, members=(), member_manifest=descriptor)
                git("update-ref", req.manifest_ref, commit)
                for key, invalid in (
                    ("sha", "f" * 40),
                    ("size", len(raw) + 1),
                    ("size", True),
                    ("encoding", "plain"),
                    ("content", "!invalid!"),
                    ("content", base64.b64encode(b"x" * len(raw)).decode()),
                ):
                    reason = "invalid retained membership blob"
                    if key == "content":
                        reason = "base64" if invalid == "!invalid!" else "differs from its Git blob"
                    with self.subTest(key=key, invalid=str(invalid)[:80]), self.assertRaisesRegex(ValueError, reason):
                        cw.retained_members(
                            req, config, context(req, config), client=Client(dict(good_blob, **{key: invalid}))
                        )
                with self.assertRaises(ValueError):
                    cw.retained_members(
                        replace(req, member_manifest=replace(descriptor, sha256="f" * 64)),
                        config,
                        context(req, config),
                        client=Client(good_blob),
                    )
                no_parent = git("commit-tree", tree, data=b"Missing retained parent\n")
                git("update-ref", req.manifest_ref, no_parent)
                req = replace(req, member_manifest=replace(descriptor, commit=no_parent))
                with self.assertRaisesRegex(ValueError, "parents"):
                    cw.retained_members(req, config, context(req, config), client=Client(good_blob))


def failing(*errors, result="read"):
    """A read raising each of `errors` in turn, then returning `result`, counting its calls."""
    calls = []

    def read():
        calls.append(None)
        if len(calls) <= len(errors):
            raise errors[len(calls) - 1]
        return result

    return read, calls


class SourceReadRetry(unittest.TestCase):
    def retry(self, read):
        sleeps = []
        with contextlib.redirect_stderr(io.StringIO()) as log:
            try:
                return cw.retry_source_read("the test read", read, delays=(5, 15, 30), sleep=sleeps.append), sleeps
            finally:
                self.log = log.getvalue()

    def test_transient_failures_are_retried_with_growing_backoff(self):
        transient = [
            ForgeError("Forgejo GET returned HTTP 502", status=502),
            ForgeError("Forgejo GET returned HTTP 504", status=504),
            ForgeError("Forgejo GET transport failed"),
        ]
        read, calls = failing(*transient)
        value, sleeps = self.retry(read)
        self.assertEqual((value, len(calls)), ("read", 4))
        self.assertEqual(len(sleeps), 3)
        for delay, slept in zip((5, 15, 30), sleeps):
            self.assertTrue(delay <= slept <= 1.5 * delay)
        self.assertIn("attempt 1/4 failed (ForgeError HTTP 502)", self.log)
        for error in (
            subprocess.CalledProcessError(128, ["git", "fetch"], b"", b"secret stderr"),
            subprocess.TimeoutExpired(["git", "fetch"], 120),
            ForgeError("Forgejo GET returned HTTP 429", status=429),
        ):
            with self.subTest(error=type(error).__name__):
                read, calls = failing(error)
                self.assertEqual(self.retry(read)[0], "read")
                self.assertEqual(len(calls), 2)
                self.assertNotIn("secret", self.log)

    def test_definitive_git_failures_are_not_retried(self):
        for stderr in (
            b"fatal: couldn't find remote ref refs/tauceti/ci/members\n",
            b"fatal: unable to access 'https://git.example/': The requested URL returned error: 404\n",
            b"fatal: unable to access 'https://git.example/': The requested URL returned error: 403\n",
            b"fatal: Authentication failed for 'https://git.example/'\n",
            b"fatal: could not read Username for 'https://git.example': terminal prompts disabled\n",
            b"error: object 0123: fsck error: bad date\nfatal: fsck error in packed object\n",
        ):
            with self.subTest(stderr=stderr):
                read, calls = failing(subprocess.CalledProcessError(128, ["git", "fetch"], b"", stderr))
                with self.assertRaises(subprocess.CalledProcessError):
                    self.retry(read)
                self.assertEqual(len(calls), 1)
        for stderr in (
            b"fatal: unable to access 'https://git.example/': The requested URL returned error: 502\n",
            b"fatal: unable to access 'https://git.example/': The requested URL returned error: 504\n",
            b"fatal: unable to access 'https://git.example/': The requested URL returned error: 429\n",
            b"error: RPC failed; curl 56 Recv failure: Connection reset by peer\nfatal: early EOF\n",
            None,
        ):
            with self.subTest(stderr=stderr):
                read, calls = failing(subprocess.CalledProcessError(128, ["git", "fetch"], b"", stderr))
                self.assertEqual(self.retry(read)[0], "read")
                self.assertEqual(len(calls), 2)

    def test_the_retries_are_bounded(self):
        errors = [ForgeError("Forgejo GET returned HTTP 502", status=502) for _ in range(5)]
        read, calls = failing(*errors)
        with self.assertRaises(ForgeError) as raised:
            self.retry(read)
        self.assertIs(raised.exception, errors[3])
        self.assertEqual(len(calls), 4)

    def test_definitive_failures_are_not_retried(self):
        for error in (
            ForgeError("Forgejo GET returned HTTP 404", status=404),
            ForgeError("Forgejo GET returned HTTP 401", status=401),
            ForgeError("Forgejo GET returned HTTP 403", status=403),
            Incomplete("Forgejo response exceeded the configured byte limit"),
            AmbiguousWrite("Forgejo POST returned HTTP 502", status=502),
            ValueError("retained membership commit differs from the request"),
            OSError("Git is unavailable"),
        ):
            with self.subTest(error=str(error)):
                read, calls = failing(error)
                with self.assertRaises(type(error)) as raised:
                    self.retry(read)
                self.assertIs(raised.exception, error)
                self.assertEqual(len(calls), 1)


class RetainedReaderRetries(unittest.TestCase):
    """The member manifest read survives source forge blips and keeps every integrity check."""

    def setUp(self):
        self.config = policy()
        original = request(self.config)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        remote = Path(directory.name) / "remote.git"
        executable = shutil.which("git")
        env = dict(
            PATH=os.defpath,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL="/dev/null",
            GIT_AUTHOR_NAME="Fixture",
            GIT_AUTHOR_EMAIL="fixture@example.invalid",
            GIT_COMMITTER_NAME="Fixture",
            GIT_COMMITTER_EMAIL="fixture@example.invalid",
        )
        subprocess.run([executable, "init", "--bare", "--quiet", str(remote)], env=env, check=True)

        def git(*args, data=None):
            return subprocess.run(
                [executable, f"--git-dir={remote}", *args], env=env, input=data, capture_output=True, check=True
            ).stdout.decode().strip()

        parent = git("commit-tree", git("mktree", data=b""), data=b"Accepted source head\n")
        self.members = (cc.Member(17, parent),)
        self.raw = cc.member_manifest_bytes(original.epoch, original.request_id, self.members)
        self.blob_id = git("hash-object", "-w", "--stdin", data=self.raw)
        tree = git("mktree", data=f"100644 blob {self.blob_id}\t{cc.MEMBER_MANIFEST_FILE}\n".encode())
        commit = git("commit-tree", tree, "-p", parent, data=b"Retain membership\n")
        descriptor = cc.MemberManifest(commit, hashlib.sha256(self.raw).hexdigest(), 1, len(self.raw))
        self.req = replace(original, members=(), member_manifest=descriptor)
        git("update-ref", self.req.manifest_ref, commit)
        self.blob = {
            "sha": self.blob_id,
            "size": len(self.raw),
            "encoding": "base64",
            "content": base64.b64encode(self.raw).decode(),
        }
        self.transfer_failures = []
        self.transfers = 0
        original_transfer = cw.ci_git.run_process_group
        clone_url = self.config.source.repository.clone_url

        def transfer(command, env, timeout):
            self.transfers += 1
            if self.transfer_failures:
                failure = self.transfer_failures.pop(0)
                if failure == "lock":
                    # An attempt stopped while it held the shallow lock.
                    git_dir = next(arg for arg in command if arg.startswith("--git-dir="))[len("--git-dir=") :]
                    (Path(git_dir) / "shallow.lock").touch()
                    raise subprocess.TimeoutExpired(command, timeout)
                raise failure
            return original_transfer([remote.as_uri() if arg == clone_url else arg for arg in command], env, timeout)

        self.sleeps = []
        for patcher in (
            patch.object(cw.ci_git, "run_process_group", transfer),
            patch.object(cw, "source_read_sleep", self.sleeps.append),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def client(self, *, identity=(), blob=()):
        config, blob_path = self.config, f"repos/{self.config.source.repository.name}/git/blobs/{self.blob_id}"
        failures = {f"repos/{config.source.repository.name}": list(identity), blob_path: list(blob)}
        reads = []

        class Client:
            forge = config.credential_origin

            def request(_, method, path):
                reads.append(path)
                if method != "GET" or path not in failures:
                    raise AssertionError("unexpected native read")
                if failures[path]:
                    raise failures[path].pop(0)
                if path == blob_path:
                    return self.blob
                return {"id": config.source.native_id, "full_name": config.source.repository.name}

        return Client(), reads

    def read(self, client):
        with contextlib.redirect_stderr(io.StringIO()):
            return cw.retained_members(self.req, self.config, context(self.req, self.config), client=client)

    def test_transient_fetch_and_api_failures_are_retried(self):
        self.transfer_failures = [
            subprocess.CalledProcessError(128, ["git", "fetch"]),
            subprocess.TimeoutExpired(["git", "fetch"], 120),
        ]
        client, reads = self.client(
            identity=[ForgeError("Forgejo GET returned HTTP 504", status=504)],
            blob=[ForgeError("Forgejo GET returned HTTP 502", status=502), ForgeError("Forgejo GET transport failed")],
        )
        bound, raw = self.read(client)
        self.assertEqual((bound.accepted_members, raw), (self.members, self.raw))
        self.assertEqual(self.transfers, 3)
        self.assertEqual(len(reads), 2 + 3 + 1)
        self.assertEqual(len(self.sleeps), 5)

    def test_a_lock_left_by_an_interrupted_fetch_cannot_block_the_retry(self):
        self.transfer_failures = ["lock"]
        bound, raw = self.read(self.client()[0])
        self.assertEqual((bound.accepted_members, raw), (self.members, self.raw))
        self.assertEqual((self.transfers, len(self.sleeps)), (2, 1))

    def test_a_missing_manifest_ref_fails_at_once(self):
        self.req = replace(self.req, request_id="4" * 32)
        with self.assertRaises(subprocess.CalledProcessError):
            self.read(self.client()[0])
        self.assertEqual((self.transfers, self.sleeps), (1, []))

    def test_a_missing_blob_fails_at_once(self):
        client, reads = self.client(blob=[ForgeError("Forgejo GET returned HTTP 404", status=404)])
        with self.assertRaises(ForgeError):
            self.read(client)
        self.assertEqual(len(reads), 2)
        self.assertEqual(self.sleeps, [])

    def test_retries_keep_the_integrity_checks(self):
        self.blob = dict(self.blob, content=base64.b64encode(b"x" * len(self.raw)).decode())
        client, reads = self.client(blob=[ForgeError("Forgejo GET returned HTTP 502", status=502)])
        with self.assertRaisesRegex(ValueError, "differs from its Git blob"):
            self.read(client)
        self.assertEqual(len(self.sleeps), 1)
        self.req = replace(self.req, member_manifest=replace(self.req.member_manifest, commit="f" * 40))
        self.transfer_failures = [subprocess.CalledProcessError(128, ["git", "fetch"])]
        with self.assertRaisesRegex(ValueError, "commit differs from the request"):
            self.read(self.client()[0])

    def test_a_persistent_outage_still_fails_after_bounded_retries(self):
        self.transfer_failures = [subprocess.CalledProcessError(128, ["git", "fetch"]) for _ in range(10)]
        with self.assertRaises(subprocess.CalledProcessError):
            self.read(self.client()[0])
        self.assertEqual(self.transfers, len(cw.SOURCE_READ_DELAYS) + 1)


if __name__ == "__main__":
    unittest.main()
