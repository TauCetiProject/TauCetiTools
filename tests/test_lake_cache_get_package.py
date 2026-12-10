"""lake-cache-get.sh package mode, for projects that depend on Tau Ceti, and its default mode.

The properties that matter:

* package mode runs native `lake cache get --package=<name>` in the consumer's workspace with no
  --service, no --repo and no LAKE_CONFIG of its own, so Lake reads the dependency's declared
  `downloadCacheService`;
* it keeps the shared retry, challenge backoff, miss handling and discard-on-failure;
* the discard removes Lake's cache directory only when it lies inside the consumer's directory;
* the default mode still asks the shared channel through the generated LAKE_CONFIG.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tauceti_tools/assets/scripts/lake-cache-get.sh"
BASE = "0123456789abcdef0123456789abcdef01234567"

# `lake env printenv LAKE_CACHE_DIR` answers like Lake v4.37.0-rc1: unset is the per-user default,
# empty is the workspace's .lake/cache, and any other value is printed as given, even relative.
# `lake cache get` records its argv and environment, then behaves as $SCENARIO says.
FAKE_LAKE = r"""#!/usr/bin/env bash
if [ "$1" = env ]; then
  if [ -z "${LAKE_CACHE_DIR+set}" ]; then echo "$FAKE_DEFAULT_CACHE"
  elif [ -z "$LAKE_CACHE_DIR" ]; then echo "$PWD/.lake/cache"
  else echo "$LAKE_CACHE_DIR"; fi
  exit 0
fi
n=$(cat "$FAKE/calls" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$FAKE/calls"
printf '%s\n' "$*" >> "$FAKE/argv"
printf '%s\n' "${LAKE_CONFIG-<unset>}" >> "$FAKE/lake_config"
printf '%s %s\n' "${LAKE_CACHE_ARTIFACT_ENDPOINT-<unset>}" "${LAKE_CACHE_REVISION_ENDPOINT-<unset>}" >> "$FAKE/endpoints"
pwd >> "$FAKE/cwd"
case "$SCENARIO" in
  hit) exit 0 ;;
  miss) echo 'error: TauCetiProject/TauCeti: no outputs found in 100 revisions from HEAD'; exit 1 ;;
  retry) [ "$n" -gt 1 ] && exit 0 ;;
  challenge)
    if [ "$n" = 1 ]; then
      echo 'error: TauCeti: failed to download artifact 0000000000000001 (status code: 403)'
      echo '<!DOCTYPE html><html><head><title>Just a moment...</title></head></html>'
      exit 1
    fi
    exit 0 ;;
esac
echo 'error: hash mismatch'; exit 1
"""


class LakeCacheGet(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.consumer = self.root / "consumer"
        self.cache = self.consumer / ".lake/cache"
        self.cache.mkdir(parents=True)
        (self.cache / "verified").write_text("valid artifact")
        self.fake = self.root / "fake"
        self.fake.mkdir()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "lake").write_text(FAKE_LAKE)
        (bin_dir / "lake").chmod(0o755)
        (bin_dir / "sleep").write_text('#!/bin/sh\necho "$1" >> "$FAKE/sleeps"\n')
        (bin_dir / "sleep").chmod(0o755)
        self.runner_temp = self.root / "runner"
        self.runner_temp.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("LAKE_", "TAUCETI_", "PUBLIC_"))}
        self.env.update(PATH=f"{bin_dir}:{os.environ['PATH']}", RUNNER_TEMP=str(self.runner_temp),
                        GITHUB_ENV=str(self.root / "github_env"), FAKE=str(self.fake),
                        FAKE_DEFAULT_CACHE=str(self.root / "home/.cache/lake"),
                        LAKE_CACHE_DIR=str(self.cache), SCENARIO="hit")

    def tearDown(self):
        self._tmp.cleanup()

    def read(self, name):
        path = self.fake / name
        return path.read_text().splitlines() if path.exists() else []

    def run_get(self, *args, expect=0, **env):
        """Run the script from the scratch root, not the project; an env value of None unsets it."""
        merged = dict(self.env, **env)
        merged = {key: value for key, value in merged.items() if value is not None}
        result = subprocess.run(["bash", str(SCRIPT), *args], cwd=self.root, env=merged,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        github_env = (self.root / "github_env").read_text() if (self.root / "github_env").exists() else ""
        return result.stdout, github_env

    def test_package_mode_runs_native_lake_cache_get_for_the_named_package(self):
        for args, env in ((["--package", "TauCeti"], {}), (["--package=TauCeti"], {}),
                          ([], {"TAUCETI_CACHE_PACKAGE": "TauCeti"})):
            with self.subTest(args=args, env=env):
                for name in ("argv", "cwd", "calls", "lake_config"):
                    (self.fake / name).unlink(missing_ok=True)
                out, github_env = self.run_get(*args, str(self.consumer), **env)
                self.assertEqual(self.read("argv"), ["cache get --package=TauCeti"])
                self.assertEqual(self.read("cwd"), [str(self.consumer)])
                self.assertIn("fetched the outputs of package TauCeti", out)
                self.assertIn("incremental build enabled", out)
                self.assertNotIn("LAKE_ARTIFACT_CACHE=false", github_env)

    def test_package_mode_passes_only_an_explicit_limit_and_ignores_the_base_revision(self):
        self.run_get("--package", "TauCeti", str(self.consumer), LAKE_CACHE_MAX_REVS="7",
                     LAKE_CACHE_BASE_REV=BASE, TAUCETI_CACHE_REPOSITORY="other/Fork")
        argv = self.read("argv")
        self.assertEqual(argv, ["cache get --package=TauCeti --max-revs=7"])
        self.assertNotIn("--service", argv[0])
        self.assertNotIn("--repo", argv[0])
        self.assertNotIn("--rev=", argv[0])

    def test_package_mode_sets_no_lake_config(self):
        self.run_get("--package", "TauCeti", str(self.consumer))
        self.assertEqual(self.read("lake_config"), ["<unset>"])
        self.assertFalse((self.runner_temp / "lake-cache.toml").exists())
        # A caller's own system configuration is not replaced either.
        (self.fake / "lake_config").unlink()
        self.run_get("--package", "TauCeti", str(self.consumer), LAKE_CONFIG="/caller/config.toml")
        self.assertEqual(self.read("lake_config"), ["/caller/config.toml"])

    def test_package_mode_hides_endpoint_variables_from_lake(self):
        endpoints = {"LAKE_CACHE_ARTIFACT_ENDPOINT": "https://example.invalid/a",
                     "LAKE_CACHE_REVISION_ENDPOINT": "https://example.invalid/r"}
        self.run_get("--package", "TauCeti", str(self.consumer), **endpoints)
        self.assertEqual(self.read("endpoints"), ["<unset> <unset>"])
        # The default mode passes them through as before.
        (self.fake / "endpoints").unlink()
        self.run_get(str(self.consumer), **endpoints)
        self.assertEqual(self.read("endpoints"), ["https://example.invalid/a https://example.invalid/r"])

    def test_package_mode_retries_a_transfer_failure_over_the_same_cache(self):
        out, github_env = self.run_get("--package", "TauCeti", str(self.consumer), SCENARIO="retry")
        self.assertEqual(self.read("calls"), ["2"])
        self.assertEqual(self.read("argv"), ["cache get --package=TauCeti"] * 2)
        self.assertEqual(self.read("sleeps"), ["2"])
        self.assertIn("retaining verified artifacts and retrying missing ones", out)
        self.assertIn("incremental build enabled", out)
        self.assertTrue((self.cache / "verified").exists())
        self.assertNotIn("LAKE_ARTIFACT_CACHE=false", github_env)

    def test_package_mode_backs_off_a_challenge(self):
        out, _ = self.run_get("--package", "TauCeti", str(self.consumer), SCENARIO="challenge")
        self.assertEqual((self.read("calls"), self.read("sleeps")), (["2"], ["60"]))
        self.assertIn("Cloudflare challenged 1 artifact download(s) on attempt 1", out)
        self.assertIn("incremental build enabled", out)

    def test_package_mode_discards_the_project_cache_after_repeated_failures(self):
        out, github_env = self.run_get("--package", "TauCeti", str(self.consumer), SCENARIO="failure")
        self.assertEqual(self.read("calls"), ["3"])
        self.assertIn("lake cache get --package=TauCeti did not complete cleanly", out)
        self.assertFalse(self.cache.exists())
        self.assertTrue((self.consumer / ".lake").exists())
        self.assertIn("LAKE_ARTIFACT_CACHE=false\nLAKE_RESTORE_ARTIFACTS=false\nLAKE_CACHE_DIR=\n", github_env)

    def test_package_mode_stops_at_a_miss(self):
        out, github_env = self.run_get("--package", "TauCeti", str(self.consumer), SCENARIO="miss")
        self.assertEqual(self.read("calls"), ["1"])
        self.assertNotIn("retrying", out)
        self.assertFalse(self.cache.exists())
        self.assertIn("LAKE_ARTIFACT_CACHE=false", github_env)

    def test_package_mode_discards_an_empty_or_relative_cache_dir_inside_the_project(self):
        # Empty is Lake's workspace cache; a relative directory is relative to the project, which
        # is not the script's working directory here.
        for value in ("", ".lake/cache"):
            with self.subTest(value=value):
                self.cache.mkdir(parents=True, exist_ok=True)
                (self.root / ".lake/cache").mkdir(parents=True, exist_ok=True)
                self.run_get("--package", "TauCeti", str(self.consumer), SCENARIO="miss", LAKE_CACHE_DIR=value)
                self.assertFalse(self.cache.exists())
                self.assertTrue((self.root / ".lake/cache").exists())

    def test_package_mode_never_discards_a_cache_outside_the_project(self):
        default = self.root / "home/.cache/lake"
        elsewhere = self.root / "elsewhere"
        for outside, value in ((default, None), (self.consumer, str(self.consumer)),
                               (elsewhere, "../elsewhere")):
            with self.subTest(outside=outside):
                (self.root / "github_env").unlink(missing_ok=True)
                outside.mkdir(parents=True, exist_ok=True)
                (outside / "shared").write_text("another project's artifact")
                out, github_env = self.run_get("--package", "TauCeti", str(self.consumer), SCENARIO="miss",
                                               LAKE_CACHE_DIR=value)
                self.assertTrue((outside / "shared").exists())
                self.assertIn("leaving Lake's cache directory", out)
                self.assertIn("in place: it is not inside", out)
                self.assertIn("LAKE_ARTIFACT_CACHE=false", github_env)

    def test_package_mode_needs_a_package_name(self):
        for args in (["--package"], ["--package", ""], ["--package="], ["--package", "--max-revs=1", "."]):
            with self.subTest(args=args):
                self.run_get(*args, expect=1)
        self.assertEqual(self.read("calls"), [])

    def test_a_package_name_with_control_characters_is_rejected_unechoed(self):
        for name in ("Tau\nCeti", "TauCeti\r", "Tau\n::error::x"):
            with self.subTest(name=name):
                out, _ = self.run_get("--package", name, str(self.consumer), expect=1)
                self.assertIn("must not contain control characters", out)
                self.assertNotIn("Tau", out)
                out, _ = self.run_get(str(self.consumer), expect=1, TAUCETI_CACHE_PACKAGE=name)
                self.assertIn("must not contain control characters", out)
        self.assertEqual(self.read("calls"), [])

    def test_leftover_arguments_are_rejected_in_both_modes(self):
        for args in ([str(self.consumer), "extra"], ["--package", "TauCeti", str(self.consumer), "--rev=x"]):
            with self.subTest(args=args):
                out, _ = self.run_get(*args, expect=1)
                self.assertIn("usage: lake-cache-get.sh [--package <name>] <project-dir>", out)
        self.assertEqual(self.read("calls"), [])

    def test_default_mode_still_asks_the_shared_channel(self):
        out, github_env = self.run_get(str(self.consumer))
        self.assertEqual(self.read("argv"),
                         ["cache get --service tauceti-public --repo TauCetiProject/TauCeti --max-revs=100"])
        config = self.runner_temp / "lake-cache.toml"
        self.assertEqual(self.read("lake_config"), [str(config)])
        self.assertIn('name = "tauceti-public"\nkind = "s3"\n'
                      'artifactEndpoint = "https://cache.taucetiproject.org/artifacts"\n'
                      'revisionEndpoint = "https://cache.taucetiproject.org/revisions"\n', config.read_text())
        self.assertIn("fetched outputs found by walking up to 100 revisions from HEAD", out)
        self.assertNotIn("LAKE_ARTIFACT_CACHE=false", github_env)

    def test_default_mode_keeps_its_base_revision_repository_and_discard(self):
        out, github_env = self.run_get(str(self.consumer), SCENARIO="miss", LAKE_CACHE_BASE_REV=BASE,
                                       TAUCETI_CACHE_REPOSITORY="other/Fork", LAKE_CACHE_DIR=str(self.root / "elsewhere"))
        self.assertEqual(self.read("argv"), [f"cache get --service tauceti-public --repo other/Fork --rev={BASE}",
                                             "cache get --service tauceti-public --repo other/Fork --max-revs=100"])
        self.assertIn("discarding the cache and building TauCeti/ from scratch", out)
        # The default mode discards <project-dir>/.lake/cache whatever LAKE_CACHE_DIR says.
        self.assertFalse(self.cache.exists())
        self.assertIn("LAKE_ARTIFACT_CACHE=false", github_env)


if __name__ == "__main__":
    unittest.main()
