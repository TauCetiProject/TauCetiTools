"""Names of the `roadmap/<Area>` pull-request labels, within GitHub's 50-character limit.

GitHub refuses (HTTP 422) a label name longer than 50 characters. `roadmap/` takes 8, so an
area name of up to 42 characters is used as it is: those labels, which were all the labels
that could ever be created, keep their names. A longer name becomes its first 33 characters,
a `-`, and 8 hex digits of the 32-bit FNV-1a hash of the whole name's UTF-8 bytes, 42
characters in all. The rule needs no table, so any reader can apply it, and
`services/github-state/src/survey.ts` repeats it.

The part after `roadmap/` is the area's *label key*. A reader that knows the roadmap names
maps a key back with `label_areas`. A reader that compares against a name it was given
(a survey scope, say) compares `label_key(name)` with the key instead. A shortened label's
description names the whole area (`label_description`), for people reading the label list.
"""

from __future__ import annotations

PREFIX = "roadmap/"
NONE_LABEL = PREFIX + "none"
UNKNOWN_LABEL = PREFIX + "Unknown"
MAX_LABEL = 50
MAX_KEY = MAX_LABEL - len(PREFIX)
HASH_DIGITS = 8
HEAD = MAX_KEY - 1 - HASH_DIGITS
MAX_DESCRIPTION = 100


def _fnv1a32(text: str) -> int:
    # A lone surrogate (possible in a JSON target marker) hashes as U+FFFD, as TextEncoder encodes it.
    text = "".join("\ufffd" if 0xD800 <= ord(c) <= 0xDFFF else c for c in text)
    value = 0x811C9DC5
    for byte in text.encode("utf-8"):
        value = ((value ^ byte) * 0x01000193) & 0xFFFFFFFF
    return value


def label_key(area: str) -> str:
    """The part of `area`'s label after `roadmap/`: `area` itself when it fits."""
    if len(area) <= MAX_KEY:
        return area
    return f"{area[:HEAD]}-{_fnv1a32(area):0{HASH_DIGITS}x}"


def area_label(area: str) -> str:
    return PREFIX + label_key(area)


def label_areas(areas) -> dict[str, str]:
    """`roadmap/<key>` -> area for every area in `areas`.

    Raises ValueError when two areas would share a label. GitHub compares label names without
    regard to case, so this does too. Two names would have to agree in their first 33
    characters and in a 32-bit hash, so this has not happened, but a labeller must not
    silently merge two roadmaps if it ever does.
    """
    out: dict[str, str] = {}
    seen: dict[str, str] = {}
    for area in sorted(set(areas)):
        label = area_label(area)
        folded = label.casefold()
        if folded in seen or folded in (NONE_LABEL.casefold(), UNKNOWN_LABEL.casefold()):
            other = seen.get(folded, "a reserved label")
            raise ValueError(f"roadmaps {other} and {area} would share the label {label}")
        seen[folded] = area
        out[label] = area
    return out


def label_description(area: str) -> str:
    """The description of `area`'s label. It names the whole area, so a shortened label can be
    read back by a person. The long form is the one every existing label already has."""
    long = f"PR declares the {area} roadmap as its primary association"
    if len(long) <= MAX_DESCRIPTION:
        return long
    return f"Primary roadmap: {area}"[:MAX_DESCRIPTION]
