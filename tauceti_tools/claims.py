"""Cooperative Git leases using the existing claim.sh compare-and-swap protocol.

The bundled shell implementation is shared with TauCetiWorker. Native claims
check their repository identity through REST; the lease itself uses only Git CAS.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from .ci_candidate import RepositoryIdentity, canonical
from .forge import ForgeError, Incomplete, RepositoryRef
from .git_credentials import scoped_git_environment


def script_path() -> Path:
    return Path(__file__).parent / "assets/scripts/claim.sh"


def record_review_start(repository, pr, head, nonce, *, git_held):
    """Append one allow-listed receipt to the fleet's existing journal, without network calls."""
    target = os.environ.get("TAUCETI_FLEET_EVENTS")
    if not target:
        return
    event = dict(
        version=1,
        kind="review_coordination",
        id=hashlib.sha256(nonce.encode()).hexdigest(),
        at=time.time(),
        repository=repository,
        pr=pr,
        head_sha=head,
        worker=os.environ.get("TAUCETI_WORKER_ID", "review"),
        machine_id=os.environ.get("TAUCETI_FLEET_MACHINE_ID", "local"),
        git_held=git_held,
    )
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stream.write(json.dumps(event) + "\n")
    except OSError:
        pass  # Reporting must not delay a review.


def review_repository(content: str) -> str | None:
    """Use the operator's namespace, otherwise existing shared access or an existing direct fork."""
    if os.environ.get("CLAIM_REPO"):
        return os.environ["CLAIM_REPO"]
    shared = os.environ.get(
        "TAUCETI_CLAIMS_REPO", "TauCetiProject/tauceti-claims" if content.lower() == "taucetiproject/tauceti" else ""
    )
    if not shared:
        return None

    def query(endpoint):
        try:
            result = subprocess.run(["gh", "api", endpoint], capture_output=True, text=True, timeout=30)
            return json.loads(result.stdout) if result.returncode == 0 else {}
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return {}

    if query("repos/" + shared).get("permissions", {}).get("push") is True:
        return shared
    login = query("user").get("login")
    if login:
        fork = query("repos/" + login + "/" + content.split("/")[1])
        if (
            fork.get("permissions", {}).get("push")
            and fork.get("parent", {}).get("full_name", "").lower() == content.lower()
        ):
            return fork["full_name"]
    return None


class GitClaim:
    def __init__(self, repository: str, key: str, owner: str, ttl: int = 1800):
        self.key = key
        self.ttl = ttl
        self.env = {**os.environ, "CLAIM_REPO": repository, "TAUCETI_WORKER_ID": owner}
        self.script = os.environ.get("TAUCETI_CLAIM_SH") or str(script_path())
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.held = False

    def command(self, verb: str) -> int:
        try:
            args = ["bash", self.script, verb, self.key]
            if verb != "release":
                args.append(str(self.ttl))
            return subprocess.run(args, env=self.env, capture_output=True, timeout=30).returncode
        except (OSError, subprocess.TimeoutExpired):
            return 2

    def acquire(self) -> int:
        result = self.command("acquire")
        if result == 0:
            self.held = True
        return result

    def start_heartbeat(self) -> None:
        def renew():
            while not self.stop.wait(max(1, self.ttl // 3)):
                result = self.command("renew")
                if result == 1:
                    # Cooperative deduplication only: do not discard a completed review.
                    self.held = False
                    break

        self.thread = threading.Thread(target=renew, daemon=True)
        self.thread.start()

    def release(self) -> None:
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=35)
            self.thread = None
        if self.held:
            self.command("release")
            self.held = False


def qualified_claim_key(source, resource):
    """Encode the source server/native repository ID without illegal ref characters."""
    if not isinstance(source, RepositoryIdentity) or not isinstance(resource, str) or not resource:
        raise ValueError("qualified claims require a source identity and resource")
    try:
        if len(resource.encode("utf-8")) > 4096:
            raise ValueError("claim resource exceeds its bound")
    except UnicodeError:
        raise ValueError("claim resource must be valid UTF-8") from None
    value = {
        "schema": "tauceti-claim-resource/v2",
        "source": source.repository.forge.key,
        "source_id": source.native_id,
        "resource": resource,
    }
    return "v2/" + hashlib.sha256(canonical(value)).hexdigest()


# Native Forgejo leases (review and branch) live in a small repository on the same Forgejo, not in
# the pull request's own repository. A lease is a push, and a push first receives the target's whole
# ref advertisement: on TauCetiProject/TauCeti, with about 31,000 refs, every lease cost seconds and
# the lease traffic overloaded the forge (decision 308). A lease excludes others only if every client
# leases in the same place, so the shared repository is the default in code, keyed by the content
# repository; TAUCETI_FORGEJO_CLAIM_REPO=owner/name overrides it for testing, and naming the content
# repository itself keeps leases there. Content repositories not listed lease in themselves.
FORGEJO_CLAIM_REPO_ENV = "TAUCETI_FORGEJO_CLAIM_REPO"
SHARED_FORGEJO_CLAIM_REPOS = {"taucetiproject/tauceti": "TauCetiProject/tauceti-claims"}
_lease_repository_ids: dict[tuple[str, str], int] = {}
_lease_repository_lock = threading.Lock()


class LeaseConfigurationError(Incomplete):
    """The lease repository refuses this client: no push access, or Actions enabled. Reported loudly
    and never answered by leasing somewhere else, since a lease elsewhere excludes nobody."""


def _configuration_error(message):
    print(f"claim: configuration error: {message}", file=sys.stderr, flush=True)


def forgejo_lease_repository(source, client, environment=None):
    """The repository identity that holds native leases on `source`'s pull requests.

    Lease keys stay qualified by the source's server, native repository ID and resource
    (`qualified_claim_key`), so a key is the same whichever repository holds it and several sources
    can share one lease repository. The lease repository's native ID is read once per process;
    `ForgejoGitClaim` re-checks it, with push access and Actions off, before every lease command.
    Raises ForgeError or Incomplete if it cannot be read and ValueError for a malformed setting:
    a lease that cannot be placed is unavailable, never moved back to the content repository.
    """
    env = os.environ if environment is None else environment
    if not isinstance(source, RepositoryIdentity):
        raise ValueError("native leases require a source identity")
    if FORGEJO_CLAIM_REPO_ENV in env:
        name = env[FORGEJO_CLAIM_REPO_ENV].strip()
        if not name:
            raise ValueError(f"{FORGEJO_CLAIM_REPO_ENV} is set but empty")
    else:
        name = SHARED_FORGEJO_CLAIM_REPOS.get(source.repository.name.casefold())
        if name is None:
            return source
    repository = RepositoryRef(source.repository.forge, name)
    if repository.key == source.repository.key:
        return source
    cache = (repository.forge.key, repository.name.casefold())
    # Held across the lookup, so concurrent first leases in one process make one request.
    with _lease_repository_lock:
        native_id = _lease_repository_ids.get(cache)
        if native_id is None:
            row = client.repository(repository)
            native_id = row.get("id") if isinstance(row, dict) else None
            if type(native_id) is not int or native_id < 1:
                raise Incomplete("Forgejo lease repository returned no native ID")
            _lease_repository_ids[cache] = native_id
    return RepositoryIdentity(repository, native_id)


class UnavailableLease:
    """A native lease whose repository could not be determined: every command is unavailable (2)."""

    held = False
    thread = None

    def __init__(self, error):
        self.last_error = error
        self.stop = threading.Event()

    def command(self, verb):
        if verb != "release":
            print(f"claim: {self.last_error}", file=sys.stderr, flush=True)
        return 0 if verb == "release" else 2

    def acquire(self):
        return self.command("acquire")

    def start_heartbeat(self):
        pass

    def release(self):
        self.stop.set()
        return 0


def forgejo_lease(
    source,
    resource,
    owner,
    ttl=1800,
    *,
    client,
    token,
    credential_origin,
    cache_base=None,
    acquire_timeout=None,
    environment=None,
):
    """The native lease on `resource` of `source`, in its lease repository (`forgejo_lease_repository`).

    While the lease repository differs from the source, `acquire` also reads the same key in the
    source repository, where clients from before the move still lease, and treats a live lease
    there as held; it writes only the lease repository.
    """
    try:
        repository = forgejo_lease_repository(source, client, environment)
    except (ForgeError, Incomplete, ValueError, OSError) as error:
        return UnavailableLease(f"Forgejo lease repository unavailable: {error}")
    # TODO(2026-12-04, decision 308): drop `legacy` once no client leases in the content repository
    # (TauCetiProject/TauCeti) any more; until then a lease there still excludes this one.
    legacy = source if repository.repository.key != source.repository.key else None
    return ForgejoGitClaim(
        repository,
        resource,
        owner,
        ttl,
        source=source,
        client=client,
        token=token,
        credential_origin=credential_origin,
        cache_base=cache_base,
        acquire_timeout=acquire_timeout,
        legacy=legacy,
    )


class ForgejoGitClaim(GitClaim):
    """Explicit native Git lease; unavailable observations never mean ownership.

    The cache is private controller/worker state, never a candidate checkout.
    Administrative repository rename/deletion must not overlap lease operations.
    A claim is cooperative coordination and confers no merge/review authority.
    """

    def __init__(
        self,
        repository,
        resource,
        owner,
        ttl=1800,
        *,
        source,
        client,
        token,
        credential_origin,
        cache_base=None,
        acquire_timeout=None,
        legacy=None,
    ):
        if (
            not isinstance(repository, RepositoryIdentity)
            or repository.repository.forge.kind != "forgejo"
            or getattr(client, "forge", None) != repository.repository.forge
            or credential_origin != repository.repository.forge
        ):
            raise ValueError("native claim repository and credential origins differ")
        if type(ttl) is not int or not 1 <= ttl <= 86400:
            raise ValueError("claim TTL must be a bounded integer")
        if acquire_timeout is not None and (type(acquire_timeout) is not int or not 1 <= acquire_timeout <= 600):
            raise ValueError("claim acquire timeout must be a bounded integer")
        if not isinstance(owner, str) or not owner or len(owner) > 512 or any(c in owner for c in "\0\r\n"):
            raise ValueError("claim owner must be a bounded process identity")
        if legacy is not None and (
            not isinstance(legacy, RepositoryIdentity)
            or legacy.repository.forge != repository.repository.forge
            or legacy.repository.key == repository.repository.key
        ):
            raise ValueError("a legacy lease repository must be another repository on the same forge")
        super().__init__(repository.repository.name, qualified_claim_key(source, resource), owner, ttl)
        self.repository_identity, self.client = repository, client
        self._command_lock = threading.Lock()
        self.command_timeout = 30
        # The Git exchange of `acquire` alone may run longer (review leases on a slow forge); None
        # keeps command_timeout. Renew and release keep the short limit either way.
        self.acquire_timeout = acquire_timeout
        self.script = str(script_path())  # Never execute an ambient candidate-selected helper.
        self.env = scoped_git_environment(credential_origin, token)
        base = (
            Path(cache_base)
            if cache_base is not None
            else Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "tauceti-claims"
        )
        if not base.is_absolute():
            raise ValueError("native claim cache must use an absolute private path")
        scope = hashlib.sha256(
            canonical({"repository": repository.repository.key, "id": repository.native_id})
        ).hexdigest()
        self.directory = base.absolute() / (scope + ".git")
        self.last_error = None
        self._output = self._errors = b""
        # The repository where clients from before the move to a lease repository still lease
        # (`forgejo_lease`): `acquire` reads it first and never writes it.
        self.legacy = legacy
        self.legacy_env = None
        if legacy is not None:
            legacy_scope = hashlib.sha256(
                canonical({"repository": legacy.repository.key, "id": legacy.native_id})
            ).hexdigest()
            self.legacy_directory = base.absolute() / (legacy_scope + ".git")
        self.git = shutil.which("git")
        if not self.git or not shutil.which("bash") or not shutil.which("jq"):
            raise OSError("native claims require Git, Bash and jq")
        self.env.update(
            CLAIM_REPO=repository.repository.name,
            CLAIM_GIT_URL=repository.repository.clone_url,
            CLAIM_GITDIR=str(self.directory),
            GIT_DIR=str(self.directory),
            CLAIM_FIXED_REMOTE="1",
            TAUCETI_WORKER_ID=owner,
        )
        if legacy is not None:
            self.legacy_env = dict(
                self.env,
                CLAIM_REPO=legacy.repository.name,
                CLAIM_GIT_URL=legacy.repository.clone_url,
                CLAIM_GITDIR=str(self.legacy_directory),
                GIT_DIR=str(self.legacy_directory),
            )

    def _bound(self):
        row = self.client.repository(self.repository_identity.repository)
        if (
            not isinstance(row, dict)
            or type(row.get("id")) is not int
            or row["id"] != self.repository_identity.native_id
            or not isinstance(row.get("full_name"), str)
            or row["full_name"].casefold() != self.repository_identity.repository.name.casefold()
            or row.get("archived") is not False
            or row.get("mirror") is not False
        ):
            raise Incomplete("native claims require the bound writable repository with Actions disabled")
        name = self.repository_identity.repository.name
        if row.get("has_actions") is not False:
            raise LeaseConfigurationError(f"{name} has Actions enabled; an owner must turn Actions off")
        permissions = row.get("permissions")
        if isinstance(permissions, dict) and permissions.get("push") is not True:
            raise LeaseConfigurationError(f"this Forgejo account cannot push to {name}; it needs code write there")

    def _prepare(self, directory=None, env=None):
        directory = self.directory if directory is None else directory
        env = self.env if env is None else env
        directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(str(directory) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
            ):
                raise OSError("native claim cache lock must be an owned private regular file")
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            if directory.is_symlink():
                raise OSError("native claim cache cannot be a symlink")
            if not directory.exists():
                subprocess.run(
                    [self.git, "init", "--quiet", "--bare", "--template=", str(directory)],
                    env=env,
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
            local = subprocess.run(
                [self.git, "-C", str(directory), "config", "--local", "--null", "--list", "--no-includes"],
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            allowed = {
                "core.repositoryformatversion": {"0"},
                "core.bare": {"true"},
                "core.filemode": {"true", "false"},
                "core.ignorecase": {"true", "false"},
                "core.precomposeunicode": {"true", "false"},
                "remote.origin.url": {env["CLAIM_GIT_URL"]},
                "remote.origin.fetch": {"+refs/heads/*:refs/remotes/origin/*"},
            }
            seen = set()
            for entry in local.stdout.split("\0"):
                if not entry:
                    continue
                key, separator, value = entry.partition("\n")
                if not separator or key in seen or value not in allowed.get(key, set()):
                    raise OSError("native claim cache contains unexpected Git configuration")
                seen.add(key)
            remote = subprocess.run(
                [self.git, "-C", str(directory), "remote", "get-url", "origin"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if remote.returncode == 2:
                subprocess.run(
                    [self.git, "-C", str(directory), "remote", "add", "origin", env["CLAIM_GIT_URL"]],
                    env=env,
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
            elif remote.returncode != 0 or remote.stdout.strip() != env["CLAIM_GIT_URL"]:
                raise OSError("native claim cache belongs to another remote")
        finally:
            os.close(fd)

    def _run(self, verb, env=None):
        args = ["bash", self.script, verb, self.key]
        if verb not in {"release", "read"}:
            args.append(str(self.ttl))
        process = subprocess.Popen(
            args,
            env=self.env if env is None else env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        timeout = self.acquire_timeout if verb == "acquire" and self.acquire_timeout else self.command_timeout
        self._output = self._errors = b""
        try:
            self._output, self._errors = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            # A descendant may close its pipes and outlive the shell. Kill the
            # entire original group even when communicate already returned.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            return 2
        return process.returncode

    def command(self, verb):
        with self._command_lock:
            if self.stop.is_set() and verb in {"acquire", "renew"}:
                return 1  # This run is releasing; no delayed heartbeat may renew it.
            return self._command(verb)

    def _legacy_lease(self):
        """0 if the legacy repository holds no live lease on this key, 1 if it does, 2 if unknown."""
        self._prepare(self.legacy_directory, self.legacy_env)
        if self._run("read", self.legacy_env) != 0:
            return 2
        text = (self._output or b"").decode("utf-8", "replace").strip()
        if not text:
            return 0
        try:
            lease = json.loads(text)
        except ValueError:
            return 2
        # Unreadable or foreign leases are unavailable, never absent (as in claim.sh).
        if (
            not isinstance(lease, dict)
            or lease.get("schema") != "tauceti-claim/v1"
            or lease.get("resource") != self.key
            or not isinstance(lease.get("owner"), str)
            or not lease["owner"]
            or type(lease.get("expires_at")) is not int
        ):
            return 2
        return 1 if lease["expires_at"] > time.time() else 0

    def _command(self, verb):
        self.last_error = None
        phase = "repository binding"
        result = None
        try:
            self._bound()
            phase = "cache setup"
            self._prepare()
            if verb == "acquire" and self.legacy is not None:
                phase = "legacy lease read"
                legacy = self._legacy_lease()
                if legacy == 1:
                    result = 1  # a client from before the move holds it there
                elif legacy != 0:
                    raise Incomplete("legacy lease unreadable")
            if result is None:
                phase = "Git transport"
                result = self._run(verb)
                if result == 2 and verb in {"acquire", "renew", "release"} and self._push_refused():
                    raise LeaseConfigurationError(
                        f"this Forgejo account cannot push to {self.repository_identity.repository.name}; "
                        "it needs code write there"
                    )
            phase = "repository binding"
            self._bound()
        except LeaseConfigurationError as error:
            # Loud, and never answered by leasing elsewhere: a lease elsewhere excludes nobody.
            self.last_error = f"native claim configuration error: {error}"
            _configuration_error(str(error))
            result = 2
        except (ForgeError, Incomplete, OSError, subprocess.SubprocessError):
            self.last_error = f"native claim {phase} unavailable"
            result = 2
        if result not in (0, 1):
            self.last_error = self.last_error or "native claim Git transport unavailable"
            result = 2
        if verb in {"acquire", "renew", "holds"}:
            self.held = result == 0
        return result

    def _push_refused(self):
        errors = (self._errors or b"").decode("utf-8", "replace")
        return any(
            marker in errors
            for marker in ("is not allowed to push", "Permission denied", "The requested URL returned error: 403")
        )

    def release(self):
        self.stop.set()
        # Wait for any current renew before deleting; a queued heartbeat observes
        # stop inside command's lock and never writes after this release.
        # The acknowledgement may have been lost after acquiring a real lease.
        # The protocol checks the owner and deletes only with the observed CAS.
        with self._command_lock:
            result = self._command("release")
            self.held = False
        if self.thread:
            self.thread.join(timeout=35)
            self.thread = None
        return result
