"""Data-only Lake configuration changes permitted by the trusted build harness.

This permits a fixed list of one-way changes to built-in Lean options, each of
which only makes elaboration stricter: enabling one built-in diagnostic, and
disabling auto-bound implicits. It does not authorize merging a restricted-path
change: that still requires the existing exact-head bors approval. Never import
or execute candidate configuration while making this comparison.
"""

from __future__ import annotations

import copy
import json
import sys

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


# (option path inside `leanOptions`, the only value a candidate may set, values the base may
# have instead; `None` means absent). Every entry must only make elaboration stricter.
ALLOWED_OPTION_CHANGES = (
    (("weak", "linter", "unusedVariables", "analyzeTactics"), True, (None, False)),
    (("autoImplicit",), False, (None, True)),
    (("relaxedAutoImplicit",), False, (None, True)),
)


def _get(opts: dict, path: tuple[str, ...]):
    for key in path[:-1]:
        opts = opts.get(key, {})
        if not isinstance(opts, dict):
            raise TypeError("option prefix is not a table")
    return opts.get(path[-1])


def _set(opts: dict, path: tuple[str, ...], value) -> None:
    for key in path[:-1]:
        opts = opts.setdefault(key, {})
    opts[path[-1]] = value


def _same(value, expected) -> bool:
    # Python's equality conflates true/1 and false/0; option values must be TOML booleans.
    return value is expected


def allows_option_tightening(base: bytes, candidate: bytes) -> bool:
    """Allow only the one-way option changes in `ALLOWED_OPTION_CHANGES`.

    Parsed TOML must otherwise be identical, including all package settings,
    dependencies, compiler arguments, and other options, and at least one allowed
    change must be present. A second call comparing the integrated config to the
    captured base enforces the same rule after Git assembly. Arbitrary Lake Lean
    configuration is never accepted by this rule.
    """
    try:
        before = tomllib.loads(base.decode("utf-8"))
        after = tomllib.loads(candidate.decode("utf-8"))
        before_libs, after_libs = before.get("lean_lib"), after.get("lean_lib")
        if not isinstance(before_libs, list) or not isinstance(after_libs, list):
            return False
        if not before_libs or len(before_libs) != len(after_libs):
            return False
        expected = copy.deepcopy(before)
        changed = False
        for old, new, allowed in zip(before_libs, after_libs, expected["lean_lib"]):
            # Require the option structure used by Lake's TOML parser. In
            # particular, quoted dotted keys are not aliases for nested keys.
            opts = new.get("leanOptions", {})
            old_opts = old.get("leanOptions", {})
            if not isinstance(opts, dict) or not isinstance(old_opts, dict):
                return False
            for path, target, sources in ALLOWED_OPTION_CHANGES:
                new_value = _get(opts, path)
                old_value = _get(old_opts, path)
                if _same(new_value, target) and any(_same(old_value, s) for s in sources):
                    _set(allowed.setdefault("leanOptions", {}), path, target)
                    changed = True
        # Keep all non-allowed TOML values type-sensitive as well as value-sensitive.
        return changed and json.dumps(expected, sort_keys=True) == json.dumps(after, sort_keys=True)
    except (AttributeError, TypeError, ValueError, UnicodeError):
        return False


if __name__ == "__main__":
    from pathlib import Path

    if len(sys.argv) != 3:
        raise SystemExit("usage: lake_config_policy.py BASE_TOML CANDIDATE_TOML")
    raise SystemExit(0 if allows_option_tightening(Path(sys.argv[1]).read_bytes(), Path(sys.argv[2]).read_bytes()) else 1)
