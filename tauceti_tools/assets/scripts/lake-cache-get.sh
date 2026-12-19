#!/usr/bin/env bash
# lake-cache-get.sh — restore TauCeti's OWN root-package oleans from the public Lake
# artifact cache, factored out of .github/workflows/pr-build.yml so ci.yml can use the
# same logic. Both callers want identical final semantics: a clean whole cache, or none at all.
#
# Usage: bash scripts/lake-cache-get.sh <project-dir>
#        LAKE_CACHE_BASE_REV=<sha> bash scripts/lake-cache-get.sh <project-dir>
#        bash scripts/lake-cache-get.sh --package <name> <consumer-dir>
#        TAUCETI_CACHE_PACKAGE=<name> bash scripts/lake-cache-get.sh <consumer-dir>
#
# Package mode (`--package <name>`, or TAUCETI_CACHE_PACKAGE) is for projects that depend on
# Tau Ceti. It is a retry wrapper over native `lake cache get --package=<name>`, run in the
# consumer's workspace with no LAKE_CONFIG override and no --service/--repo, so Lake reads the
# dependency's own declared `downloadCacheService` (Tau Ceti's trusted channel) at its manifest
# revision. Lake prefers LAKE_CACHE_ARTIFACT_ENDPOINT/LAKE_CACHE_REVISION_ENDPOINT to that
# declaration, so this mode unsets them for Lake. A service of the same name in the caller's
# LAKE_CONFIG or ~/.lake/config.toml can still shadow the declared one. Name one package: a bare
# `lake cache get` also asks Reservoir for Mathlib's dependencies, whose outputs it may lack, and
# then fails. LAKE_CACHE_MAX_REVS is passed on as `--max-revs` only when set;
# LAKE_CACHE_BASE_REV, PUBLIC_ARTIFACT_ENDPOINT/PUBLIC_REVISION_ENDPOINT and
# TAUCETI_CACHE_REPOSITORY are not used. The retry, challenge backoff, miss handling and
# discard-on-failure below are shared. The discard removes Lake's cache directory for that
# workspace (`lake env printenv LAKE_CACHE_DIR`, a relative one taken from <consumer-dir>) only
# when it lies inside <consumer-dir>, as with LAKE_CACHE_DIR=<consumer-dir>/.lake/cache.
# Otherwise the partial cache stays in place, and only the $GITHUB_ENV lines switch it off for
# later steps. Those lines do not override a later step's own `env:`, so a CI caller that relies
# on the discard keeps LAKE_CACHE_DIR inside the project and does not re-enable the cache per
# step. From a consumer's root (the TauCeti shim needs `uv` and runs TauCetiTools main):
#   bash .lake/packages/TauCeti/scripts/lake-cache-get.sh --package TauCeti .
#
# The default mode, described below, is TauCeti's own CI and its contributors' checkouts.
#
# Reads PUBLIC_ARTIFACT_ENDPOINT / PUBLIC_REVISION_ENDPOINT from the environment (the
# LAKE_CACHE_*_PUBLIC repo variables), defaulting to the public cache both this project's CI and
# its contributors read. The defaults exist so a contributor can run this from a checkout with no
# setup: the endpoints are public, anonymous and not secret. CI still passes them explicitly, and
# reaches this script only when those repo variables are set, so the defaults never decide what CI
# does. Expects LAKE_CACHE_DIR to be <project-dir>/.lake/cache.
# On an unclean outcome it discards the cache and appends the LAKE_* disable lines to
# $GITHUB_ENV, so the caller's build proceeds exactly as if the cache were switched off.
#
# Anonymous GETs from the PUBLIC read host (a different host than the S3 API endpoint the
# trusted upload uses). Looks up the root-package oleans for the checkout's revision --
# backtracking up to LAKE_CACHE_MAX_REVS revisions from HEAD (default 100; 0 means the complete
# available history), and unpacks them into $LAKE_CACHE_DIR. This is trusted, publisher-built
# data: no token is in reach and no PR code runs (the caller attests the declarative lakefile
# first). Mathlib's oleans are NOT here; they come from `lake exe cache get`.
#
# Callers choose the limit, because only they know whether a walk can pay. The search stops as
# soon as a lookup succeeds, so where a hit is likely it reads only the few revisions between
# HEAD and a published one. Size it generously otherwise: overrunning the limit is reported as
# a total miss, and a total miss costs a full recompile, far dearer than the extra requests a
# longer walk would have made. `1` asks about HEAD alone and never walks.
#
# A TOTAL miss is non-fatal: the build just recompiles from scratch, as when the cache is off.
# A PARTIAL fetch is non-fatal too, but must not reach the offline build. Since v4.34.0-rc1,
# Lake downloads to temporary files, verifies their hashes, atomically installs only valid
# artifacts, and returns failure when any transfer fails. A retry over the same cache therefore
# preserves verified artifacts and fetches only those still missing. If every attempt fails, we
# discard the partial cache before the build so its final behavior remains exactly the same as
# when the cache is switched off. See https://github.com/leanprover/lean4/pull/14651 and
# https://github.com/TauCetiProject/TauCeti/issues/2062.
set -euo pipefail

PACKAGE="${TAUCETI_CACHE_PACKAGE:-}"
case "${1:-}" in
  --package)
    [ "$#" -ge 2 ] || { echo "::error::--package needs a package name"; exit 1; }
    PACKAGE="$2"; shift 2
    [ -n "$PACKAGE" ] || { echo "::error::--package needs a package name"; exit 1; } ;;
  --package=*)
    PACKAGE="${1#--package=}"; shift
    [ -n "$PACKAGE" ] || { echo "::error::--package needs a package name"; exit 1; } ;;
esac
case "$PACKAGE" in
  *[[:cntrl:]]*) echo "::error::the package name must not contain control characters"; exit 1 ;;
  -*) echo "::error::package name '$PACKAGE' must not start with '-'"; exit 1 ;;
esac
# Package mode passes `--max-revs` only when the caller chose a limit; Lake's own default applies otherwise.
MAX_REVS_GIVEN="${LAKE_CACHE_MAX_REVS:+1}"
PROJECT_DIR="${1:?usage: lake-cache-get.sh <project-dir>}"
if [ "$#" -gt 1 ]; then
  echo "::error::usage: lake-cache-get.sh [--package <name>] <project-dir>"; exit 1
fi
if [ "${TAUCETI_SOURCE_CANDIDATE:-}" = true ]; then
  : "${TAUCETI_CACHE_REPOSITORY:?source candidate cache scope is required}"
fi
PUBLIC_ARTIFACT_ENDPOINT="${PUBLIC_ARTIFACT_ENDPOINT:-https://cache.taucetiproject.org/artifacts}"
PUBLIC_REVISION_ENDPOINT="${PUBLIC_REVISION_ENDPOINT:-https://cache.taucetiproject.org/revisions}"
LAKE_CACHE_MAX_REVS="${LAKE_CACHE_MAX_REVS:-100}"
case "$LAKE_CACHE_MAX_REVS" in
  ''|*[!0-9]*) echo "::error::LAKE_CACHE_MAX_REVS must be a natural number"; exit 1 ;;
esac

# Define the read services in a Lake system config and select one with `--service`
# (the env-var form of endpoint config is deprecated). Anonymous GETs, so no key here.
# lake-cache-services.sh is shared with repair-cache-get.sh, which reads the same file.
# Package mode reads the dependency's declared service instead, so it writes no config.
# shellcheck source=lake-cache-services.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/lake-cache-services.sh"
CFG="${RUNNER_TEMP:-/tmp}/lake-cache.toml"
if [ -z "$PACKAGE" ]; then
  write_lake_cache_config "$CFG" "$PUBLIC_ARTIFACT_ENDPOINT" "$PUBLIC_REVISION_ENDPOINT"
fi

# Discarding the cache must never fail. A plain `rm -rf` on a directory that Lake's stragglers
# are still writing into exits 1 with "Directory not empty", and under `set -e` that killed the
# whole build, which is worse than the partial cache it was clearing. Rename first (atomic,
# and unaffected by concurrent writes under the old path), then delete the renamed copy
# best-effort. What matters for correctness is only that the cache PATH is empty for the next
# attempt, not that the bytes are reclaimed promptly. The rename is rename(2) alone: `mv` copies
# when rename fails with EXDEV, which is what renaming a lower-layer directory of the shared
# build tree's overlay does (scripts/shared_tree.py), and that would copy the whole cache up.
#
# In package mode the directory is whichever one Lake uses for the consumer's workspace. Without
# LAKE_CACHE_DIR that is the per-user cache every other project shares, so it is discarded only
# when it lies inside the project; otherwise the $GITHUB_ENV lines below alone switch it off.
discard_cache() {
  local d="$PROJECT_DIR/.lake/cache"
  if [ -n "$PACKAGE" ]; then
    d="$( (cd "$PROJECT_DIR" && lake env printenv LAKE_CACHE_DIR) 2>/dev/null | tail -n 1 || true)"
    case "$d" in ''|/*) ;; *) d="$PROJECT_DIR/$d" ;; esac
    if [ -z "$d" ] || ! python3 -c '
import os, sys
project, cache = (os.path.realpath(p) for p in sys.argv[1:])
sys.exit(cache == project or os.path.commonpath([project, cache]) != project)' "$PROJECT_DIR" "$d"; then
      echo "::warning::leaving Lake's cache directory ${d:-(unknown)} in place: it is not inside $PROJECT_DIR"
      return 0
    fi
  fi
  [ -e "$d" ] || return 0
  if python3 -c 'import os, sys; os.rename(sys.argv[1], sys.argv[2])' "$d" "$d.discard.$$" 2>/dev/null; then
    rm -rf "$d.discard.$$" 2>/dev/null || true
  else
    rm -rf "$d" 2>/dev/null || true
  fi
  return 0
}

# Lake v4.34.0-rc1 and later correctly return failure when any transfer, lookup, or hash check
# fails. Successful artifacts have already been verified and atomically installed, so they are
# safe to retain for the next attempt.
# A revision with no cached build at all is deterministic: retrying cannot change it, and there
# is nothing partial to discard.
# Lake words it "no outputs found in N revisions" for a walk and "outputs not found for revision
# <sha>" for a single lookup.
MISS_RE='no outputs found|outputs not found for revision'
# Three attempts are enough now that each retry fetches only artifacts still missing rather than
# throwing away and redownloading the whole cache.
ATTEMPTS=3
# A Cloudflare challenge is different: Cloudflare's HTTP DDoS protection answers a runner's burst of
# artifact GETs with HTTP 403 and its "Just a moment..." page for a minute or a few, and retrying at
# once only meets the same challenge. So an attempt that was challenged does not count against
# ATTEMPTS; it waits out each of these backoffs (seconds) in turn and then tries again for what is
# still missing. With the default the challenge waits total 7 minutes, against a from-scratch
# build of hours. LAKE_CACHE_CHALLENGE_BACKOFF overrides the list; empty means no challenge retries.
CHALLENGE_BACKOFF="${LAKE_CACHE_CHALLENGE_BACKOFF-60 120 240}"
for pause in $CHALLENGE_BACKOFF; do
  case "$pause" in
    *[!0-9]*) echo "::error::LAKE_CACHE_CHALLENGE_BACKOFF must be a list of whole seconds"; exit 1 ;;
  esac
done
CHALLENGE_PAGE='<title>Just a moment...</title>'
LOG_INDEX=0

# lookup LABEL LAKE-ARG...: run `lake cache get` with up to $ATTEMPTS attempts that end in an
# ordinary transfer failure, plus one more after each challenge backoff, and set $outcome to clean,
# miss or failed. A miss stops at once; any other failure retries over the same cache.
lookup() {
  local label="$1" attempt=0 failures=0 rc started challenged pause
  local -a backoff
  read -r -a backoff <<< "$CHALLENGE_BACKOFF"
  local next_backoff=0
  shift
  outcome=failed
  while :; do
    attempt=$((attempt + 1))
    # Numbered across both lookups, as ci_failure_logs.py collects cache-get-<n>.log.
    LOG_INDEX=$((LOG_INDEX + 1))
    LOG="${RUNNER_TEMP:-/tmp}/cache-get-$LOG_INDEX.log"
    rc=0
    started=$SECONDS
    if [ -n "$PACKAGE" ]; then
      ( cd "$PROJECT_DIR" && unset LAKE_CACHE_ARTIFACT_ENDPOINT LAKE_CACHE_REVISION_ENDPOINT &&
          lake cache get --package="$PACKAGE" "$@" ) > "$LOG" 2>&1 || rc=$?
    else
      ( cd "$PROJECT_DIR" && LAKE_CONFIG="$CFG" lake cache get --service tauceti-public \
          --repo "${TAUCETI_CACHE_REPOSITORY:-TauCetiProject/TauCeti}" "$@" ) > "$LOG" 2>&1 || rc=$?
    fi
    # Native --quiet/--log-level still replay informational logs on cache failure
    # (Lake v4.36.0-rc2 LogConfig). Keep complete raw attempts and filter only
    # recognized success records so partial-failure retries are quiet too.
    if ! python3 "$(dirname -- "${BASH_SOURCE[0]}")/ci_log_filter.py" cache "$LOG"; then
      echo '::warning::cache log summary failed; showing the original output'
      cat "$LOG" || true
    fi
    echo "Lake cache attempt $attempt ($label): exit=$rc, elapsed=$((SECONDS-started))s"
    if [ "$rc" = 0 ]; then outcome=clean; return 0; fi
    if grep -qE "$MISS_RE" "$LOG"; then outcome=miss; return 0; fi
    challenged=0
    # Lake words a refused artifact "status code: 403" and a refused revision lookup "error 403".
    if grep -qE 'status code: 403|error 403' "$LOG"; then
      challenged=$(grep -cF "$CHALLENGE_PAGE" "$LOG" || true)
    fi
    if [ "${challenged:-0}" -gt 0 ]; then
      if [ "$next_backoff" -ge "${#backoff[@]}" ]; then
        echo "::warning::Cloudflare challenged $challenged artifact download(s) on attempt $attempt (HTTP 403 \"Just a moment...\"); challenge retries exhausted"
        return 0
      fi
      pause=${backoff[$next_backoff]}
      next_backoff=$((next_backoff + 1))
      echo "::warning::Cloudflare challenged $challenged artifact download(s) on attempt $attempt (HTTP 403 \"Just a moment...\"); retaining verified artifacts and waiting ${pause}s before retrying missing ones"
      sleep "$pause"
      continue
    fi
    failures=$((failures + 1))
    # `[ ... ] && sleep` would abort the script under `bash -e` on the last attempt, when the
    # test is false and the whole list returns nonzero. Use a plain `if`.
    if [ "$failures" -ge "$ATTEMPTS" ]; then return 0; fi
    echo "::notice::lake cache get attempt $attempt did not complete cleanly ($failures of $ATTEMPTS transfer failures); retaining verified artifacts and retrying missing ones"
    # Give a transient connection failure a brief backoff. Lake has waited for curl to exit and
    # has removed or left uninstalled any invalid temporary artifacts before returning.
    sleep 2
  done
}

# An explicit base revision (LAKE_CACHE_BASE_REV, a full commit SHA) is asked about first and
# exactly. A staging candidate can sit more than LAKE_CACHE_MAX_REVS first-parent commits above
# the main commit that has published outputs, so the walk alone would miss it. Only a miss for
# the base falls back to the walk; a transfer failure is unclean like any other.
BASE_REV="${LAKE_CACHE_BASE_REV:-}"
if [ -n "$PACKAGE" ]; then BASE_REV=""; fi
case "$BASE_REV" in
  '') ;;
  *[!0-9a-f]*) echo "::warning::ignoring LAKE_CACHE_BASE_REV '$BASE_REV', which is not a full commit SHA"; BASE_REV="" ;;
  *) [ "${#BASE_REV}" = 40 ] || { echo "::warning::ignoring LAKE_CACHE_BASE_REV '$BASE_REV', which is not a full commit SHA"; BASE_REV=""; } ;;
esac
outcome=miss
if [ -n "$BASE_REV" ]; then
  lookup base --rev="$BASE_REV"
  case "$outcome" in
    clean) echo "Lake cache: fetched the outputs of base revision $BASE_REV" ;;
    miss) echo "Lake cache: no outputs for base revision $BASE_REV; walking up to $LAKE_CACHE_MAX_REVS revisions from HEAD" ;;
  esac
fi
if [ -n "$PACKAGE" ]; then
  if [ -n "$MAX_REVS_GIVEN" ]; then
    lookup "$PACKAGE" --max-revs="$LAKE_CACHE_MAX_REVS"
  else
    lookup "$PACKAGE"
  fi
  if [ "$outcome" = clean ]; then echo "Lake cache: fetched the outputs of package $PACKAGE"; fi
elif [ "$outcome" = miss ]; then
  lookup walk --max-revs="$LAKE_CACHE_MAX_REVS"
  if [ "$outcome" = clean ]; then echo "Lake cache: fetched outputs found by walking up to $LAKE_CACHE_MAX_REVS revisions from HEAD"; fi
fi
clean=0
if [ "$outcome" = clean ]; then clean=1; fi

if [ "$clean" = 1 ]; then
  echo 'Lake cache: verified artifacts available; incremental build enabled'
fi

if [ "$clean" != 1 ]; then
  # Purge on ANY unclean outcome, not just a recognised download failure: an earlier attempt may
  # have written mappings whose artifacts never arrived, and the last attempt's log alone does
  # not witness that. A cache the build cannot fully resolve is worse than none, because each
  # unresolvable entry becomes a build failure rather than a rebuild under `--iofail`.
  # Discarding it restores the no-cache path exactly.
  if [ -n "$PACKAGE" ]; then
    echo "::warning::lake cache get --package=$PACKAGE did not complete cleanly; discarding the cache and building $PACKAGE from source"
  else
    echo "::warning::lake cache get did not complete cleanly; discarding the cache and building TauCeti/ from scratch"
  fi
  discard_cache
  # Empty is NOT off: Lake parses an empty LAKE_ARTIFACT_CACHE as "unspecified" and then defaults
  # artifact-cache reads to true, and an empty LAKE_CACHE_DIR falls back to the workspace's own
  # .lake/cache. Say false explicitly rather than relying on the directory above having just been
  # deleted.
  {
    echo "LAKE_ARTIFACT_CACHE=false"
    echo "LAKE_RESTORE_ARTIFACTS=false"
    echo "LAKE_CACHE_DIR="
  } >> "${GITHUB_ENV:-/dev/null}"
fi
