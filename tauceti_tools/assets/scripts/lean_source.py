#!/usr/bin/env python3
"""Shared command-level Lean source parser and dot-notation namespace lint.

The parser is intentionally syntactic and is shared by repository hygiene checks. The dot-notation
lint finds declarations under ``TauCeti.<Mathlib namespace>`` with an explicit argument of
the corresponding type, including explicit section variables used by the declaration. Mathlib
type namespaces are conservatively approximated by namespace commands in Mathlib's sources;
organisational namespaces, namespaces belonging to sort-valued Tau Ceti declarations
anywhere in the scanned source tree, and explicitly rooted declarations are ignored. Existing
findings are grandfathered by the grouped ``scripts/lint-dot-notation-baseline.txt``; update it
with ``--write-baseline``.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import functools
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from collections.abc import Callable, Iterable


# These organise declarations but do not themselves name receiver types. Names such as Set,
# Polynomial, and Nat are intentionally absent: their namespaces do name Mathlib types.
ORGANISATIONAL = {
    "AlgebraicGeometry", "Analysis", "CategoryTheory", "Combinatorics", "Function", "Geometry",
    "Lie", "LinearAlgebra", "MeasureTheory", "NumberTheory", "Order", "ProbabilityTheory",
    "RingTheory", "Topology",
}

DECLARATION_KEYWORDS = {
    "abbrev", "class", "def", "inductive", "instance", "lemma", "opaque", "structure",
    "theorem",
}
OWN_DECLARATION_KEYWORDS = {"abbrev", "class", "def", "inductive", "opaque", "structure"}
MODIFIERS = {
    "local", "noncomputable", "nonrec", "partial", "private", "protected", "public", "scoped",
    "unsafe",
}
IDENTIFIER = re.compile(r"(?:_root_\.)?[\w']+(?:\.[\w']+)*")
WORD = re.compile(r"[A-Za-z_][\w']*")
RAW_STRING_START = re.compile(r'r(#+)?"')
PAIRS = {"(": ")", "[": "]", "{": "}", "⦃": "⦄"}
OPENERS = set(PAIRS)
CLOSERS = set(PAIRS.values())
NAMESPACE = re.compile(
    r"(?m)^(?:(?:public|private|protected|noncomputable)\s+)*namespace\s+([\w'.]+)"
)
TOP_LEVEL_CONNECTIVES = ("->", "→", "⟶", "⥤", "≃", "≅", "×", "⊕", "⊗", "↪", "↠")

# Common type notations whose underlying receiver type is not visible as an identifier in the
# source. Longer tokens must be tested first because several are extensions of shorter ones.
NOTATION_RECEIVERS = (
    ("→ₛₗᵢ[", "LinearIsometry"),
    ("≃ₛₗᵢ[", "LinearIsometryEquiv"),
    ("→ₗᵢ⋆[", "LinearIsometry"),
    ("≃ₗᵢ⋆[", "LinearIsometryEquiv"),
    ("→ₗᵢ[", "LinearIsometry"),
    ("≃ₗᵢ[", "LinearIsometryEquiv"),
    ("→+*", "RingHom"),
    ("≃+*", "RingEquiv"),
    ("→SL[", "ContinuousLinearMap"),
    ("≃SL[", "ContinuousLinearEquiv"),
    ("→L⋆[", "ContinuousLinearMap"),
    ("≃L⋆[", "ContinuousLinearEquiv"),
    ("→L[", "ContinuousLinearMap"),
    ("→ₗ[", "LinearMap"),
    ("→ₛₗ[", "LinearMap"),
    ("→ₗ⋆[", "LinearMap"),
    ("→ₐ[", "AlgHom"),
    ("≃ₐ[", "AlgEquiv"),
    ("≃L[", "ContinuousLinearEquiv"),
    ("≃ₗ[", "LinearEquiv"),
    ("≃ₛₗ[", "LinearEquiv"),
    ("≃ₗ⋆[", "LinearEquiv"),
    ("→A[", "ContinuousAlgHom"),
    ("≃A[", "ContinuousAlgEquiv"),
    ("→ₐc[", "BialgHom"),
    ("≃ₐc[", "BialgEquiv"),
    ("→ₗc[", "CoalgHom"),
    ("≃ₗc[", "CoalgEquiv"),
    ("→ₛₗ.[", "LinearPMap"),
    ("→ₗ.[", "LinearPMap"),
    ("→ₗ⁅", "LieHom"),
    ("≃ₗ⁅", "LieEquiv"),
    ("→ₐc", "BialgHom"),
    ("→ₗc", "CoalgHom"),
    ("≃ₘ^", "Diffeomorph"),
    ("≃ₘ⟮", "Diffeomorph"),
    ("≃ₘ[", "Diffeomorph"),
    ("≃ₜ*", "ContinuousMulEquiv"),
    ("≃ₜ+", "ContinuousAddEquiv"),
    ("≃ₜ", "Homeomorph"),
    ("→*", "MonoidHom"),
    ("→+", "AddMonoidHom"),
    ("→o", "OrderHom"),
    ("≃*", "MulEquiv"),
    ("≃+", "AddEquiv"),
    ("≃o", "OrderIso"),
    ("≃ᵢ", "IsometryEquiv"),
    ("⟶", "Hom"),
    ("⥤", "Functor"),
    ("≅", "Iso"),
    ("⊗[", "TensorProduct"),
    ("⊗", "TensorProduct"),
    ("×", "Prod"),
    ("⊕", "Sum"),
    ("↪", "Embedding"),
    ("≃", "Equiv"),
)

SPECIAL_NOTATION_RECEIVERS = (
    (re.compile(r"\[×[^]]*\]$"), "→L[", "ContinuousMultilinearMap"),
    (re.compile(r"\[⋀\^[^]]*\]$"), "→L[", "ContinuousAlternatingMap"),
    (re.compile(r"\[×[^]]*\]$"), "→ₗ[", "MultilinearMap"),
    (re.compile(r"\[⋀\^[^]]*\]$"), "→ₗ[", "AlternatingMap"),
)


@dataclasses.dataclass(frozen=True)
class Declaration:
    """A parsed command header, including source offset, keyword, name, binders, and result text."""

    keyword: str
    name: str | None
    binders: tuple[str, ...]
    header: str
    position: int


@dataclasses.dataclass(frozen=True)
class Scope:
    """A namespace, section, or mutual scope and the namespace components it contributes."""

    kind: str
    name: str | None
    components: tuple[str, ...]

    def matches(self, end_name: str) -> bool:
        return self.name == end_name or (self.kind == "namespace" and bool(self.components)
                                         and self.components[-1] == end_name)


@dataclasses.dataclass(frozen=True)
class Finding:
    """A violation's source path, one-based line, and fully qualified declaration display name."""

    path: pathlib.Path
    line: int
    declaration: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: {self.declaration}"


@dataclasses.dataclass(frozen=True)
class VariableBinding:
    """A section-variable name paired with its complete textual binder for receiver matching."""

    name: str
    binder: str


def _literal_can_start_after(char: str) -> bool:
    """Conservatively exclude identifier continuations before raw strings and characters."""
    code = ord(char)
    return not (char.isalnum() or char in "_'!?.»" or
                0x2100 <= code <= 0x214f or 0x1d49c <= code <= 0x1d59f or
                0x2090 <= code <= 0x209c or 0x1d62 <= code <= 0x1d6a or code == 0x2c7c)


# Several passes over a file each mask the same text, so keep the last results.
@functools.lru_cache(maxsize=2)
def strip_comments_and_strings(text: str, *, mask_strings: bool = True) -> str:
    """Mask comments and literals, preserving offsets and newlines.

    With ``mask_strings=False``, keep strings and quoted identifiers visible for conservative
    token guards. Also retain apparent comments containing a quote: interpolation can make
    a literal comment opener look like code to this approximate lexer. Character literals
    remain masked.
    """
    chars = list(text)
    i = 0
    block_depth = 0
    block_start = 0
    preserve_block = False
    in_string = False
    raw_end = None
    while i < len(chars):
        if block_depth:
            if not mask_strings and chars[i] == '"' and not preserve_block:
                chars[block_start:i + 1] = text[block_start:i + 1]
                preserve_block = True
            if text.startswith("/-", i):
                if not preserve_block:
                    chars[i] = chars[i + 1] = " "
                block_depth += 1
                i += 2
            elif text.startswith("-/", i):
                if not preserve_block:
                    chars[i] = chars[i + 1] = " "
                block_depth -= 1
                i += 2
            else:
                if not preserve_block and chars[i] != "\n":
                    chars[i] = " "
                i += 1
        elif raw_end is not None:
            if text.startswith(raw_end, i):
                for j in range(i, i + len(raw_end)):
                    if mask_strings:
                        chars[j] = " "
                i += len(raw_end)
                raw_end = None
            else:
                if mask_strings and chars[i] != "\n":
                    chars[i] = " "
                i += 1
        elif in_string:
            if chars[i] == "\\" and i + 1 < len(chars):
                if mask_strings:
                    chars[i] = " "
                    if chars[i + 1] != "\n":
                        chars[i + 1] = " "
                i += 2
            else:
                if chars[i] == '"':
                    in_string = False
                if mask_strings and chars[i] != "\n":
                    chars[i] = " "
                i += 1
        elif text.startswith("--", i):
            start = i
            while i < len(chars) and chars[i] != "\n":
                chars[i] = " "
                i += 1
            if not mask_strings and '"' in text[start:i]:
                chars[start:i] = text[start:i]
        elif text.startswith("/-", i):
            block_start = i
            preserve_block = False
            chars[i] = chars[i + 1] = " "
            block_depth = 1
            i += 2
        elif chars[i] == "«":
            while i < len(chars):
                closing = chars[i] == "»"
                # Preserve delimiters so Foo.«bar» is not mistaken for Foo.
                if mask_strings and chars[i] not in "\n«»":
                    chars[i] = " "
                i += 1
                if closing:
                    break
        elif chars[i] == "r" and (
                i == 0 or _literal_can_start_after(text[i - 1])) and (
                raw_match := RAW_STRING_START.match(text, i)):
            raw_end = '"' + (raw_match.group(1) or "")
            for j in range(i, raw_match.end()):
                if mask_strings:
                    chars[j] = " "
            i = raw_match.end()
        elif chars[i] == '"':
            if mask_strings:
                chars[i] = " "
            in_string = True
            i += 1
        elif chars[i] == "'" and (i == 0 or _literal_can_start_after(text[i - 1])) and i + 2 < len(chars) and (
                chars[i + 1] == "\\" or chars[i + 2] == "'"):
            end = i + 1
            while end < len(chars) and chars[end] not in "'\n":
                end += 2 if chars[end] == "\\" and end + 1 < len(chars) else 1
            if end < len(chars) and chars[end] == "'":
                while i <= end:
                    chars[i] = " "
                    i += 1
            else:
                i += 1
        else:
            i += 1
    return "".join(chars)


def _skip_horizontal(text: str, position: int) -> int:
    while position < len(text) and text[position] in " \t\r":
        position += 1
    return position


def _skip_balanced(text: str, position: int) -> int:
    if position >= len(text) or text[position] not in PAIRS:
        return position
    stack = [PAIRS[text[position]]]
    position += 1
    while position < len(text) and stack:
        char = text[position]
        if char in PAIRS:
            stack.append(PAIRS[char])
        elif char == stack[-1]:
            stack.pop()
        position += 1
    return position


def _command_prefix(text: str, line_start: int) -> tuple[int, str] | None:
    """Return the declaration keyword position and keyword for a command at ``line_start``."""
    position = _skip_horizontal(text, line_start)
    while text.startswith("@[", position):
        position = _skip_balanced(text, position + 1)
        while position < len(text) and text[position].isspace():
            position += 1

    while True:
        match = WORD.match(text, position)
        if not match or match.group() not in MODIFIERS:
            break
        position = _skip_horizontal(text, match.end())

    match = WORD.match(text, position)
    if match and match.group() in DECLARATION_KEYWORDS:
        return position, match.group()
    return None


def _top_level_colon(group: str) -> int | None:
    depth = 0
    for i, char in enumerate(group):
        if char in OPENERS:
            depth += 1
        elif char in CLOSERS:
            depth -= 1
        elif char == ":" and depth == 0 and not group.startswith(":=", i):
            return i
    return None


def _declaration_tail(text: str, position: int) -> tuple[tuple[str, ...], str]:
    """Collect declaration binders and the header through its body introducer."""
    binders: list[str] = []
    start = position
    while position < len(text):
        position = _skip_horizontal(text, position)
        if text.startswith(":=", position):
            break
        word = WORD.match(text, position)
        if word and word.group() == "where":
            break
        char = text[position]
        if char == ":" or char == "|":
            header_end = position
            depth = 0
            while header_end < len(text):
                if text.startswith(":=", header_end) and depth == 0:
                    break
                next_word = WORD.match(text, header_end)
                if next_word and next_word.group() == "where" and depth == 0:
                    break
                current = text[header_end]
                if current in OPENERS:
                    depth += 1
                elif current in CLOSERS:
                    depth -= 1
                elif current == "|" and depth == 0:
                    break
                header_end += 1
            return tuple(binders), text[start:header_end]
        if char in OPENERS:
            end = _skip_balanced(text, position)
            group = text[position + 1:end - 1]
            if char == "(" and _top_level_colon(group) is not None:
                binders.append(group)
            position = end
        elif char == "\n":
            if _command_prefix(text, position + 1) is not None:
                break
            position += 1
        else:
            position += 1
    return tuple(binders), text[start:position]


def declarations(text: str) -> list[Declaration]:
    """Parse top-level declaration headers from comment/string-stripped Lean source.

    This is deliberately a command-level approximation: it records explicit parenthesized
    binders and the header up to ``:=``, ``where``, or an equation clause, without parsing terms.
    """
    code = strip_comments_and_strings(text)
    found: dict[int, Declaration] = {}
    line_start = 0
    while line_start < len(code):
        prefix = _command_prefix(code, line_start)
        if prefix is not None:
            keyword_position, keyword = prefix
            position = _skip_horizontal(code, keyword_position + len(keyword))
            name: str | None = None
            if keyword == "instance" and code.startswith("(priority", position):
                position = _skip_horizontal(code, _skip_balanced(code, position))
            if keyword != "instance" or (position < len(code) and code[position] not in "({[:"):
                match = IDENTIFIER.match(code, position)
                if match:
                    name = match.group()
                    position = match.end()
            binders, header = _declaration_tail(code, position)
            found[keyword_position] = Declaration(keyword, name, binders, header, keyword_position)
        newline = code.find("\n", line_start)
        line_start = len(code) if newline == -1 else newline + 1
    return [found[position] for position in sorted(found)]


def scopes(text: str) -> list[tuple[int, str, str | None]]:
    """Return positions and names of namespace, section, mutual, and end commands.

    Only standalone command lines are recognized; the events are consumed in source order by the
    namespace-stack approximation.
    """
    code = strip_comments_and_strings(text)
    pattern = re.compile(
        r"(?m)^(?:(?:public|private|protected|noncomputable)\s+)*"
        r"(?P<kind>namespace|section|mutual|end)(?:\s+(?P<name>[\w'.]+))?[ \t]*$"
    )
    return [(m.start(), m.group("kind"), m.group("name")) for m in pattern.finditer(code)]


def variable_bindings(text: str) -> list[tuple[int, list[VariableBinding]]]:
    """Return explicit parenthesized section-variable bindings grouped by command position.

    Implicit and instance-implicit variables are intentionally omitted because they cannot be
    dot-notation receivers.
    """
    code = strip_comments_and_strings(text)
    pattern = re.compile(r"(?m)^variable\b[^\n]*(?:\n[ \t]+[^\n]*)*")
    events: list[tuple[int, list[VariableBinding]]] = []
    for match in pattern.finditer(code):
        body = match.group()
        position = len("variable")
        bindings: list[VariableBinding] = []
        while position < len(body):
            if body[position] in OPENERS:
                opener = body[position]
                end = _skip_balanced(body, position)
                group = body[position + 1:end - 1]
                colon = _top_level_colon(group)
                if opener == "(" and colon is not None:
                    names = re.findall(r"(?<![\w'])[\w']+(?![\w'])", group[:colon])
                    bindings.extend(VariableBinding(name, group) for name in names if name != "_")
                position = end
            else:
                position += 1
        if bindings:
            events.append((match.start(), bindings))
    return events


def _include_commands(text: str) -> list[tuple[int, str, set[str], bool]]:
    """Return scoped include/omit operations as position, action, bare names, and one-shot flag."""
    code = strip_comments_and_strings(text)
    pattern = re.compile(r"(?m)^[ \t]*(?P<action>include|omit)\s+(?P<body>[^\n]+)$")
    commands: list[tuple[int, str, set[str], bool]] = []
    for match in pattern.finditer(code):
        body = match.group("body").rstrip()
        one_shot = re.search(r"(?:^|\s)in$", body) is not None
        if one_shot:
            body = re.sub(r"(?:^|\s)in$", "", body).rstrip()
        names: set[str] = set()
        position = 0
        while position < len(body):
            if body[position] in OPENERS:
                position = _skip_balanced(body, position)
                continue
            name = re.match(r"[\w']+", body[position:])
            if name is not None:
                names.add(name.group())
                position += len(name.group())
            else:
                position += 1
        commands.append((match.start(), match.group("action"), names, one_shot))
    return commands


def mathlib_namespaces(root: pathlib.Path, context: ParsingContext | None = None) -> set[str]:
    """Collect individual namespace components occurring in Mathlib ``*.lean`` sources.

    The result is a conservative name set rather than a declaration-aware namespace hierarchy.
    """
    if not root.is_dir():
        raise FileNotFoundError(f"Mathlib source directory not found: {root}")
    paths = sorted(root.rglob("*.lean"))
    if context is not None:
        return context.collect("namespaces", (path.read_text(errors="ignore") for path in paths))
    names: set[str] = set()
    for part in _parallel(_namespaces_of, _chunks(paths)):
        names |= part
    return names


def _namespaces_of(paths: list[pathlib.Path]) -> set[str]:
    names: set[str] = set()
    for path in paths:
        names |= _namespaces_in(path.read_text(errors="ignore"))
    return names


def _namespaces_in(raw: str) -> set[str]:
    names: set[str] = set()
    if "namespace" in raw:
        for match in NAMESPACE.finditer(strip_comments_and_strings(raw)):
            names.update(part for part in match.group(1).split(".") if part != "_root_")
    return names


def _chunks(items: list, n: int | None = None) -> list[list]:
    """Split `items` into about four chunks per worker, preserving order."""
    n = n or 4 * (os.cpu_count() or 1)
    size = max(1, -(-len(items) // n))
    return [items[i:i + size] for i in range(0, len(items), size)]


def _parallel(fn: Callable, chunks: list) -> list:
    """Map `fn` over `chunks` in worker processes: parsing thousands of files is CPU-bound pure
    Python, so threads would not help. Falls back to one process where workers are unavailable."""
    if len(chunks) <= 1 or (os.cpu_count() or 1) == 1:
        return [fn(c) for c in chunks]
    try:
        with ProcessPoolExecutor() as pool:
            return list(pool.map(fn, chunks))
    except (OSError, PermissionError):
        return [fn(c) for c in chunks]


def update_scope(stack: list[Scope], kind: str, name: str | None) -> None:
    """Apply one namespace/section/mutual/end event to a scope stack."""

    if kind == "namespace":
        assert name is not None
        stack.append(Scope(kind, name, tuple(name.split("."))))
    elif kind in {"section", "mutual"}:
        stack.append(Scope(kind, name, ()))
    elif name is None:
        if stack:
            stack.pop()
    else:
        for index in range(len(stack) - 1, -1, -1):
            if stack[index].matches(name):
                del stack[index:]
                break


def qualified_declarations(
    text: str, *, extra_declarations: Iterable[tuple[int, str]] = (),
    keep: Callable[[Declaration], bool] | None = None,
) -> set[str]:
    """Return fully qualified command-level names, with optional extra declaration events."""

    events: list[tuple[int, str, object]] = [
        (position, "scope", (kind, name)) for position, kind, name in scopes(text)
    ]
    events.extend(
        (declaration.position, "declaration", declaration)
        for declaration in declarations(text)
    )
    events.extend((position, "extra", name) for position, name in extra_declarations)
    events.sort(key=lambda event: event[0])
    stack: list[Scope] = []
    found: set[str] = set()
    for _, kind, payload in events:
        if kind == "scope":
            scope_kind, name = payload  # type: ignore[misc]
            update_scope(stack, scope_kind, name)
            continue
        if kind == "declaration":
            declaration = payload
            assert isinstance(declaration, Declaration)
            if declaration.name is None or (keep is not None and not keep(declaration)):
                continue
            declaration_name = declaration.name
        else:
            assert isinstance(payload, str)
            declaration_name = payload
        namespaces = [component for scope in stack for component in scope.components]
        if declaration_name.startswith("_root_."):
            parts = declaration_name.removeprefix("_root_.").split(".")
        else:
            parts = [*namespaces, *declaration_name.split(".")]
        found.add(".".join(parts))
    return found


def _declaration_returns_sort(declaration: Declaration) -> bool:
    """Whether a declaration is syntactically certain to create a type or proposition."""
    if declaration.keyword in {"class", "inductive", "structure"}:
        return True
    if declaration.keyword not in {"abbrev", "def", "opaque"}:
        return False
    colon = _top_level_colon(declaration.header)
    if colon is None:
        return False
    return _expression_returns_sort(declaration.header[colon + 1:])


def own_declaration_paths(sources: dict[pathlib.Path, str]) -> set[tuple[str, ...]]:
    """Return fully qualified paths of explicitly sort-valued Tau Ceti declarations.

    Structures, classes, inductives, and definitions annotated with a result ending in ``Type``,
    ``Sort``, or ``Prop`` suppress their exact namespaces, including uses from other files.
    """
    owned: set[tuple[str, ...]] = set()
    for text in sources.values():
        names = qualified_declarations(
            text,
            keep=lambda declaration: (
                declaration.keyword in OWN_DECLARATION_KEYWORDS
                and _declaration_returns_sort(declaration)
            ),
        )
        for name in names:
            path = name.split(".")
            if path and path[0] == "TauCeti":
                owned.add(tuple(path))
    return owned


def _own_declaration_paths_of(texts: list[str]) -> set[tuple[str, ...]]:
    return own_declaration_paths({pathlib.Path(str(i)): text for i, text in enumerate(texts)})


def own_declaration_paths_parallel(
    texts: Iterable[str], context: ParsingContext | None = None,
) -> set[tuple[str, ...]]:
    """`own_declaration_paths` over all source texts, split across worker processes.

    `texts` is consumed lazily, a bounded batch at a time, so a caller streaming sources from
    disk or Git never holds the whole tree in memory.
    """
    if context is not None:
        return context.collect("ownership", texts)
    owned: set[tuple[str, ...]] = set()
    for batch in _bounded_batches(texts, lambda text: text):
        chunks = _chunks(batch)
        del batch  # the next batch is read while this name would still hold the last one
        for part in _parallel(_own_declaration_paths_of, chunks):
            owned |= part
        del chunks
    return owned


# Python stores a Lean source using up to four bytes per character (most Tau Ceti files contain
# characters outside the Basic Multilingual Plane), so a whole source tree read into memory takes
# about three times its size on disk: 2.5 GB for Tau Ceti in December 2026. Batches of parsing
# work hold at most this many characters' worth of source at once.
BATCH_BYTES = 256 * 1024 * 1024


def _bounded_batches(items: Iterable, text_of: Callable, limit: int | None = None):
    """Group `items` into consecutive lists whose texts total at most about `limit` bytes."""
    limit = BATCH_BYTES if limit is None else limit
    batch: list = []
    size = 0
    for item in items:
        batch.append(item)
        size += sys.getsizeof(text_of(item))
        if size >= limit:
            yield batch
            batch, size = [], 0
    if batch:
        yield batch


def read_source(path: pathlib.Path) -> str:
    """A Lean source as the lint reads it."""
    return path.read_text(errors="ignore")


def lean_source_paths(root: pathlib.Path) -> list[pathlib.Path]:
    """The ``*.lean`` files under `root`, in the order the lint has always visited them."""
    return list(root.rglob("*.lean"))


def _top_level_notation_receiver(binder_type: str) -> str | None:
    """Return the receiver namespace encoded by a common top-level type notation, if any."""
    stripped = binder_type.lstrip()
    continuous_map_prefix = re.match(r"C\s*\(", stripped) is not None

    depth = 0
    position = 0
    while position < len(binder_type):
        char = binder_type[position]
        if char in OPENERS:
            depth += 1
        elif char in CLOSERS:
            depth -= 1
        elif depth == 0:
            prefix = binder_type[:position].rstrip()
            for pattern, token, receiver in SPECIAL_NOTATION_RECEIVERS:
                if pattern.search(prefix) and binder_type.startswith(token, position):
                    return receiver
            for token, receiver in NOTATION_RECEIVERS:
                if binder_type.startswith(token, position):
                    end = position + len(token)
                    if (token.endswith(("[", "⟮", "⁅", "^")) or end == len(binder_type)
                            or binder_type[end].isspace()):
                        return receiver
            if any(binder_type.startswith(token, position) for token in TOP_LEVEL_CONNECTIVES):
                return None
        position += 1
    return "ContinuousMap" if continuous_map_prefix else None


def _binder_has_type(binder: str, namespace: str) -> bool:
    colon = _top_level_colon(binder)
    if colon is None:
        return False
    binder_type = binder[colon + 1:].lstrip()
    if _top_level_notation_receiver(binder_type) == namespace:
        return True
    qualified = rf"(?:_root_\.)?(?:[\w']+\.)*{re.escape(namespace)}\b"
    match = re.match(rf"@?{qualified}", binder_type)
    if match is None or binder_type[match.end():].startswith("."):
        return False
    depth = 0
    for position, char in enumerate(binder_type):
        if char in OPENERS:
            depth += 1
        elif char in CLOSERS:
            depth -= 1
        elif depth == 0 and any(binder_type.startswith(op, position)
                                for op in TOP_LEVEL_CONNECTIVES):
            return False
    return True


def _top_level_arrow_parts(text: str) -> list[str]:
    """Split ``text`` at top-level ASCII or Unicode function arrows."""
    depth = 0
    part_start = 0
    parts: list[str] = []
    position = 0
    while position < len(text):
        char = text[position]
        if char in OPENERS:
            depth += 1
        elif char in CLOSERS:
            depth -= 1
        elif depth == 0 and (char == "→" or text.startswith("->", position)):
            parts.append(text[part_start:position])
            position += 1 if char == "→" else 2
            part_start = position
            continue
        position += 1
    parts.append(text[part_start:])
    return parts


def _expression_returns_sort(text: str) -> bool:
    """Whether a result expression ends in ``Prop``, ``Sort``, or ``Type`` syntactically."""
    expression = text.strip()
    while expression.startswith("(") and _skip_balanced(expression, 0) == len(expression):
        expression = expression[1:-1].strip()

    if expression.startswith(("∀", "Π")):
        depth = 0
        for position, char in enumerate(expression):
            if char in OPENERS:
                depth += 1
            elif char in CLOSERS:
                depth -= 1
            elif char == "," and depth == 0:
                return _expression_returns_sort(expression[position + 1:])
        return False

    parts = _top_level_arrow_parts(expression)
    if len(parts) > 1:
        return _expression_returns_sort(parts[-1])
    return re.match(r"(?:Prop|Sort|Type)\b", expression) is not None


def _result_has_argument_type(header: str, namespace: str) -> bool:
    """Whether a top-level arrow in the result type has a domain named ``namespace``."""
    colon = _top_level_colon(header)
    if colon is None:
        return False
    domains = _top_level_arrow_parts(header[colon + 1:])[:-1]
    return any(_binder_has_type(f"_ : {domain}", namespace) for domain in domains)


def find_violations(
    sources: dict[pathlib.Path, str], mathlib_namespace_names: set[str],
    only: set[pathlib.Path] | None = None, owned: set[tuple[str, ...]] | None = None,
) -> list[Finding]:
    """Find recreated Mathlib type namespaces in a mapping of Tau Ceti source files.

    The textual analysis combines declaration, scope, explicit section-variable, and include/omit
    events. A finding requires a Mathlib namespace candidate and a corresponding explicit receiver
    type; rooted declarations and namespaces owned by Tau Ceti are excluded.
    """
    findings: list[Finding] = []
    # Ownership comes from every source, because a type declared in one file owns its namespace in
    # all of them; the findings, from `only` when it is given.
    if owned is None:
        owned = own_declaration_paths(sources)
    for path, text in sorted(sources.items()):
        if only is not None and path not in only:
            continue
        parsed = declarations(text)
        events: list[tuple[int, str, object]] = [
            (position, "scope", (kind, name)) for position, kind, name in scopes(text)
        ]
        events.extend((declaration.position, "declaration", declaration) for declaration in parsed)
        events.extend((position, "variables", bindings)
                      for position, bindings in variable_bindings(text))
        events.extend((position, "include", (action, names, one_shot))
                      for position, action, names, one_shot in _include_commands(text))
        events.sort(key=lambda event: event[0])

        stack: list[Scope] = []
        active_variables: list[tuple[int, VariableBinding]] = []
        included_by_depth: list[set[str]] = [set()]
        one_shot_includes: list[tuple[str, set[str]]] = []
        for _, event_kind, payload in events:
            if event_kind == "scope":
                kind, name = payload  # type: ignore[misc]
                old_depth = len(stack)
                update_scope(stack, kind, name)
                if len(stack) > old_depth:
                    included_by_depth.extend(
                        set(included_by_depth[-1]) for _ in range(len(stack) - old_depth))
                elif len(stack) < old_depth:
                    del included_by_depth[len(stack) + 1:]
                active_variables = [(depth, binding) for depth, binding in active_variables
                                    if depth <= len(stack)]
                continue

            if event_kind == "variables":
                assert isinstance(payload, list)
                active_variables.extend((len(stack), binding) for binding in payload)
                continue

            if event_kind == "include":
                action, names, one_shot = payload  # type: ignore[misc]
                if one_shot:
                    one_shot_includes.append((action, names))
                elif action == "include":
                    included_by_depth[-1].update(names)
                else:
                    included_by_depth[-1].difference_update(names)
                continue

            declaration = payload
            assert isinstance(declaration, Declaration)
            included_names = set(included_by_depth[-1])
            for action, names in one_shot_includes:
                if action == "include":
                    included_names.update(names)
                else:
                    included_names.difference_update(names)
            one_shot_includes.clear()
            namespaces = [component for scope in stack for component in scope.components]
            if not namespaces or namespaces[0] != "TauCeti":
                continue
            if declaration.name is not None and declaration.name.startswith("_root_."):
                continue
            name_prefix = declaration.name.split(".")[:-1] if declaration.name else []
            candidate_path = [*namespaces, *name_prefix]
            candidates = [namespace for index, namespace in enumerate(candidate_path[1:], start=1)
                          if namespace in mathlib_namespace_names
                          and namespace not in ORGANISATIONAL
                          and tuple(candidate_path[:index + 1]) not in owned]
            current_variables: dict[str, str] = {}
            for _, binding in active_variables:
                current_variables[binding.name] = binding.binder
            matching = [
                namespace
                for namespace in candidates
                if any(_binder_has_type(binder, namespace) for binder in declaration.binders)
                or _result_has_argument_type(declaration.header, namespace)
                or any(_binder_has_type(binder, namespace)
                       and (name in included_names
                            or re.search(rf"(?<![\w']){re.escape(name)}(?![\w'])",
                                         declaration.header))
                       for name, binder in current_variables.items())
            ]
            if not matching:
                continue

            if declaration.name is None:
                normalized = " ".join(declaration.header.split())
                digest = hashlib.sha256(normalized.encode()).hexdigest()[:12]
                declared_name = f"<anonymous instance {digest}>"
            else:
                declared_name = declaration.name
            qualified_name = ".".join([*namespaces, declared_name])
            line = text.count("\n", 0, declaration.position) + 1
            findings.append(Finding(path, line, qualified_name))

    return sorted(findings, key=lambda finding: (str(finding.path), finding.line, finding.declaration))


def read_baseline(path: pathlib.Path) -> list[str]:
    """Read the grouped baseline and return its declaration names, preserving duplicates.

    Each nonempty line is ``source-path<TAB>JSON-array-of-qualified-declaration-names``.
    """
    declarations: list[str] = []
    for line in path.read_text().splitlines():
        try:
            _, encoded = line.split("\t", 1)
            names = json.loads(encoded)
        except (ValueError, json.JSONDecodeError) as error:
            raise ValueError(f"malformed dot-notation baseline entry: {line}") from error
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError(f"malformed dot-notation baseline entry: {line}")
        declarations.extend(names)
    return declarations


def write_baseline(path: pathlib.Path, findings: list[Finding]) -> None:
    """Write findings in deterministic source-grouped JSON-line baseline format."""
    grouped: dict[pathlib.Path, list[str]] = {}
    for finding in findings:
        grouped.setdefault(finding.path, []).append(finding.declaration)
    path.write_text("".join(
        f"{source}\t{json.dumps(names, ensure_ascii=False, separators=(',', ':'))}\n"
        for source, names in grouped.items()))


def find_violations_in_files(paths: Iterable[pathlib.Path], namespace_names: set[str],
                             owned: set[tuple[str, ...]]) -> list[Finding]:
    """`find_violations` over these files, reading one at a time, in the order it reports them.

    A file's findings depend only on its own text once `owned` is known, and the stable sort
    keeps each file's own order, so this equals one `find_violations` call over all of them.
    """
    found: list[Finding] = []
    for path in sorted(paths):
        found.extend(find_violations({path: read_source(path)}, namespace_names, owned=owned))
    return sorted(found, key=lambda finding: (str(finding.path), finding.line, finding.declaration))


def _find_violations_chunk(args) -> list[Finding]:
    namespace_names, owned, paths = args
    return find_violations_in_files(paths, namespace_names, owned)


def _find_violations_parallel(paths, namespace_names, owned) -> list[Finding]:
    """`find_violations` over every source file, split across worker processes, in the same order.

    Each job reads its own files, so no process holds the whole tree.
    """
    paths = sorted(paths)
    jobs = [(namespace_names, owned, chunk) for chunk in _chunks(paths)]
    found: list[Finding] = []
    for part in _parallel(_find_violations_chunk, jobs):
        found.extend(part)
    return found


def _parse_context_chunk(job):
    kind, items = job
    result = {}
    for digest, text in items:
        if kind == "ownership":
            result[digest] = sorted(own_declaration_paths({pathlib.Path("source"): text}))
        else:
            result[digest] = sorted(_namespaces_in(text))
    return result


class ParsingContext:
    """Trusted, content-addressed parsing results, invalidated by the parser's own bytes.

    A warm run still inventories and hashes the source bytes. Only changed content
    needs parsing, including when comparing ownership against the base tree. CI
    should restore this data before candidate execution and save it only from main.
    This caches context, never findings or a successful lint result.
    """

    def __init__(self, path: pathlib.Path):
        self.path = path
        self.parser = hashlib.sha256(pathlib.Path(__file__).read_bytes() +
                                     repr((sys.version_info[:2], unicodedata.unidata_version)).encode()).hexdigest()
        self.entries = {"namespaces": {}, "ownership": {}}
        self.used = {"namespaces": {}, "ownership": {}}
        self.parsed = {"namespaces": 0, "ownership": 0}
        try:
            saved = json.loads(path.read_text())
            if saved.get("version") != 1 or saved.get("parser") != self.parser:
                return
            entries = saved["entries"]
            for kind in self.entries:
                if not isinstance(entries[kind], dict):
                    return
                for digest, value in entries[kind].items():
                    if not re.fullmatch(r"[0-9a-f]{64}", digest) or not isinstance(value, list):
                        return
                    if kind == "namespaces":
                        if any(not isinstance(name, str) for name in value):
                            return
                    elif any(not isinstance(parts, list) or not parts
                             or any(not isinstance(part, str) for part in parts) for parts in value):
                        return
            self.entries = entries
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass

    def collect(self, kind: str, texts: Iterable[str]) -> set:
        """Parse results for every text, consuming `texts` lazily.

        Only texts missing from the cache are kept, and only until a bounded batch of them has
        been parsed, so a cold cache does not hold the whole tree in memory either.
        """
        missing: dict[str, str] = {}
        size = 0
        selected = {}

        def parse_missing():
            jobs = [(kind, chunk) for chunk in _chunks(list(missing.items()))]
            for part in _parallel(_parse_context_chunk, jobs):
                selected.update(part)
                self.entries[kind].update(part)
            self.parsed[kind] += len(missing)
            missing.clear()

        for text in texts:
            digest = hashlib.sha256(text.encode()).hexdigest()
            if digest in self.entries[kind]:
                selected[digest] = self.entries[kind][digest]
            elif digest not in missing:
                missing[digest] = text
                size += sys.getsizeof(text)
                if size >= BATCH_BYTES:
                    parse_missing()
                    size = 0
        if missing:
            parse_missing()
        self.used[kind].update(selected)
        if kind == "ownership":
            return {tuple(parts) for values in selected.values() for parts in values}
        return {name for values in selected.values() for name in values}

    def save(self) -> None:
        data = {"version": 1, "parser": self.parser, "entries": self.used}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as output:
                temporary = pathlib.Path(output.name)
                json.dump(data, output, separators=(",", ":"))
            temporary.replace(self.path)
        except OSError as error:
            print(f"lint-dot-notation: could not save parsing context: {error}", file=sys.stderr)
        print("lint-dot-notation: parsed context for "
              f"{self.parsed['namespaces']} Mathlib and {self.parsed['ownership']} TauCeti "
              "new source contents")


def git_lean_sources(checkout: pathlib.Path, directory: str) -> dict[pathlib.Path, str] | None:
    """The ``*.lean`` files under ``directory`` at ``checkout``'s HEAD, without its working tree.

    Gives the texts ``rglob("*.lean")`` and ``read_text(errors="ignore")`` would read from a
    complete checkout of that commit, so CI can keep the merge-base checkout sparse. Returns
    None, meaning "no merge-base sources to compare against", if a complete checkout could render
    the files differently: any ``.gitattributes`` in the tree, or anything other than ordinary
    files under ``directory``. Also None when ``directory`` is absent, as for a missing
    ``--base-source-root``.
    """
    stream = git_lean_source_stream(checkout, directory)
    return None if stream is None else dict(stream)


def _git_environment(home: str) -> dict[str, str]:
    return {"PATH": os.defpath, "HOME": home, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}


def _git_command(checkout: pathlib.Path) -> list[str]:
    git = shutil.which("git")
    if git is None:
        raise OSError("Git is unavailable")
    return [git, "--no-replace-objects", f"--git-dir={checkout / '.git'}",
            "-c", "core.hooksPath=/dev/null", "-c", "core.attributesFile=/dev/null"]


def git_lean_source_stream(checkout: pathlib.Path, directory: str):
    """`git_lean_sources` as an iterator of ``(path, text)`` pairs, one file in memory at a time.

    Decides up front, from the tree listing alone, whether to return None; the iterator then
    reads the blobs from one ``git cat-file --batch``.
    """
    wanted = git_lean_blobs(checkout, directory)
    return None if wanted is None else _git_blob_texts(checkout, _git_command(checkout), wanted)


def git_lean_blobs(checkout: pathlib.Path, directory: str,
                   commit: str = "HEAD") -> list[tuple[str, str]] | None:
    """Path and object id of the sources `git_lean_sources` reads, at `commit`, or its None."""
    command = _git_command(checkout)
    with tempfile.TemporaryDirectory(prefix="lean-source-git-") as home:
        try:
            listing = subprocess.run(command + ["ls-tree", "-r", "-z", "--full-tree", commit],
                                     env=_git_environment(home), check=True, capture_output=True,
                                     timeout=300).stdout
        except subprocess.SubprocessError as error:
            raise OSError(f"cannot list merge-base sources in {checkout}: {error}") from error
    prefix = directory.rstrip("/") + "/"
    wanted: list[tuple[str, str]] = []
    present = False
    for record in listing.split(b"\0"):
        if not record:
            continue
        meta, _, raw_path = record.partition(b"\t")
        mode, kind, object_id = meta.decode().split()
        path = os.fsdecode(raw_path)
        if path.rsplit("/", 1)[-1] == ".gitattributes":
            return None
        if not path.startswith(prefix):
            continue
        present = True
        if kind != "blob" or mode not in ("100644", "100755"):
            return None
        if path.endswith(".lean"):
            wanted.append((path, object_id))
    if not present:
        # A complete checkout would have no such directory either.
        return None
    return wanted


def git_blob_id(data: bytes, algorithm: str = "sha1") -> str:
    """Git's object id for a file with this content, in a repository using this hash."""
    return hashlib.new(algorithm, b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _decoded(data: bytes) -> str:
    """The same decoding and newline translation as ``Path.read_text(errors="ignore")``."""
    return io.TextIOWrapper(io.BytesIO(data), errors="ignore").read()


def ownership_against_git(paths: Iterable[pathlib.Path], checkout: pathlib.Path,
                          blobs: list[tuple[str, str]], context: ParsingContext | None = None,
                          ) -> tuple[set[tuple[str, ...]], set[tuple[str, ...]]]:
    """`own_declaration_paths` of the files `paths`, and of the base sources `blobs`.

    Contents found on both sides are read once, from the files. They are recognised by their Git
    object id rather than by a list of changed paths, so no edit Git was told to ignore is missed.
    """
    base = {object_id for _, object_id in blobs}
    algorithm = "sha256" if any(len(object_id) == 64 for object_id in base) else "sha1"
    shared: set[str] = set()
    new: list[pathlib.Path] = []

    def shared_texts():
        for path in paths:
            data = path.read_bytes()
            object_id = git_blob_id(data, algorithm)
            if object_id in base:
                shared.add(object_id)
                yield _decoded(data)
            else:
                new.append(path)

    common = own_declaration_paths_parallel(shared_texts(), context)
    owned = common | own_declaration_paths_parallel(map(read_source, new), context)
    gone = [blob for blob in blobs if blob[1] not in shared]
    with contextlib.closing(_git_blob_texts(checkout, _git_command(checkout), gone)) as stream:
        return owned, common | own_declaration_paths_parallel((text for _, text in stream), context)


class MissingGitObject(OSError):
    """Git does not have a blob its tree names, as in a partial clone."""


class _GitWatchdog:
    """Kills `process` once the time spent waiting for its output exceeds `timeout` seconds.

    Only reads count: the consumer may take as long as it likes between them, as when the
    previous `subprocess.run(..., timeout=300)` collected Git's whole output before any parsing.
    """

    def __init__(self, process: subprocess.Popen, timeout: float, interval: float = 1.0):
        self.process = process
        self.timeout = timeout
        self.spent = 0.0
        self.since: float | None = None
        self.expired = False
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._watch, args=(interval,), daemon=True)
        self.thread.start()

    def _watch(self, interval: float) -> None:
        while not self.stopping.wait(interval):
            with self.lock:
                waiting = 0.0 if self.since is None else time.monotonic() - self.since
                if self.spent + waiting > self.timeout:
                    self.expired = True
                    self.process.kill()
                    return

    @contextlib.contextmanager
    def reading(self):
        with self.lock:
            self.since = time.monotonic()
        try:
            yield
        finally:
            with self.lock:
                self.spent += time.monotonic() - self.since
                self.since = None

    def stop(self) -> None:
        self.stopping.set()
        self.thread.join()


def _git_blob_texts(checkout: pathlib.Path, command: list[str], wanted: list[tuple[str, str]],
                    timeout: float = 300):
    """Stream ``wanted`` blobs from one ``git cat-file --batch``, failing as the eager read did."""
    if not wanted:
        return
    cat_file = command + ["cat-file", "--batch"]
    with tempfile.TemporaryDirectory(prefix="lean-source-git-") as home, \
            tempfile.TemporaryFile() as request:
        request.write("".join(object_id + "\n" for _, object_id in wanted).encode())
        request.seek(0)
        try:
            batch = subprocess.Popen(cat_file, stdin=request, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=_git_environment(home))
        except OSError as error:
            raise OSError(f"cannot read merge-base sources in {checkout}: {error}") from error
        watchdog = _GitWatchdog(batch, timeout)

        def git_failure() -> OSError | None:
            """The error the eager read reported when Git itself timed out or failed."""
            if watchdog.expired:
                error = subprocess.TimeoutExpired(cat_file, timeout)
            elif batch.returncode not in (None, 0, -signal.SIGKILL):
                error = subprocess.CalledProcessError(batch.returncode, cat_file)
            else:
                return None
            return OSError(f"cannot read merge-base sources in {checkout}: {error}")

        def unexpected(path) -> OSError:
            batch.kill()
            batch.wait()
            return git_failure() or OSError(f"unexpected Git object for merge-base source {path}")

        try:
            for path, object_id in wanted:
                with watchdog.reading():
                    header = batch.stdout.readline().split()
                    if header == [object_id.encode(), b"missing"]:
                        raise MissingGitObject(f"missing Git object for merge-base source {path}")
                    if len(header) != 3 or header[0].decode() != object_id or header[1] != b"blob":
                        raise unexpected(path)
                    size = int(header[2])
                    data = batch.stdout.read(size)
                    if len(data) != size or batch.stdout.read(1) != b"\n":
                        raise unexpected(path)
                yield checkout / path, _decoded(data)
            with watchdog.reading():
                batch.stdout.close()
                batch.wait()
            if error := git_failure():
                raise error
        finally:
            watchdog.stop()
            if batch.poll() is None:
                batch.kill()
                batch.wait()
            if not batch.stdout.closed:
                batch.stdout.close()


def main(argv: list[str] | None = None) -> int:
    """Exit 1 for new findings and 2 when the lint could not run, so CI can tell them apart."""
    try:
        return _main(argv)
    except OSError as error:
        print(f"lint-dot-notation: error: {error}", file=sys.stderr)
        return 2


def _main(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=pathlib.Path, default=pathlib.Path(
        "scripts/lint-dot-notation-baseline.txt"))
    parser.add_argument("--mathlib-root", type=pathlib.Path, default=pathlib.Path(
        ".lake/packages/mathlib/Mathlib"))
    parser.add_argument("--source-root", type=pathlib.Path, default=pathlib.Path("TauCeti"))
    parser.add_argument("--write-baseline", action="store_true")
    parser.add_argument("--context-cache", type=pathlib.Path, default=None,
                        help="trusted cache of per-content namespace and ownership parsing; "
                             "findings and ownership-change fallbacks are always recomputed")
    parser.add_argument("--only-modules", type=pathlib.Path, default=None,
                        help="a file of module names (one per line): report findings only in "
                             "those modules' files. A PR can add a violation only where it changes "
                             "a file, as long as the Mathlib pin is unchanged; callers lint in full "
                             "otherwise.")
    parser.add_argument("--base-source-root", type=pathlib.Path, default=None,
                        help="with --only-modules, the same source tree at the change's merge base: "
                             "if the namespaces Tau Ceti owns differ between the two, every file is "
                             "checked, because ownership decided in one file changes the findings "
                             "of others")
    parser.add_argument("--base-source-git", type=pathlib.Path, default=None,
                        help="with --only-modules, instead of --base-source-root: a Git checkout "
                             "(possibly sparse) whose HEAD is the merge base; its sources are read "
                             "from Git objects, at --source-root's path in that checkout if it "
                             "lies there, else at its name; contents a file still has are not read")
    parser.add_argument("--base-source-commit", default=None,
                        help="with --base-source-git, the merge base's object id, if not HEAD; "
                             "every file is checked if Git lacks a source it needs from there")
    args = parser.parse_args(argv)
    if args.base_source_commit is not None and (
            args.base_source_git is None or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", args.base_source_commit)):
        parser.error("--base-source-commit needs --base-source-git and a full object id")
    context = ParsingContext(args.context_cache) if args.context_cache is not None else None

    try:
        namespace_names = mathlib_namespaces(args.mathlib_root, context)
    except FileNotFoundError as error:
        print(f"lint-dot-notation: error: {error}", file=sys.stderr)
        return 2
    if not args.source_root.is_dir():
        print(f"lint-dot-notation: error: source directory not found: {args.source_root}",
              file=sys.stderr)
        return 2

    # Sources are read again wherever they are needed rather than kept: the whole Tau Ceti tree
    # takes 2.5 GB as Python strings, and a scoped run would otherwise hold its base tree too.
    paths = lean_source_paths(args.source_root)
    only = None
    if args.only_modules is not None:
        root = args.source_root.parent
        only = {root / (name.strip().replace(".", "/") + ".lean")
                for name in args.only_modules.read_text().splitlines() if name.strip()}
        print(f"lint-dot-notation: checking the {len(only)} changed module(s) only")
    base_owned = None
    blobs = None
    if only is not None and args.base_source_git is not None:
        checkout = args.base_source_git
        try:
            directory = args.source_root.resolve().relative_to(checkout.resolve()).as_posix()
        except ValueError:
            directory = args.source_root.name
        blobs = git_lean_blobs(checkout, directory, args.base_source_commit or "HEAD")
    if blobs is not None:
        try:
            owned, base_owned = ownership_against_git(paths, checkout, blobs, context)
        except MissingGitObject:
            # A developer's partial clone may lack the base of an edit Git was told to ignore, so
            # check every file. CI, which names no commit, made its base checkout: there it fails.
            if args.base_source_commit is None:
                raise
            blobs = None
    if blobs is None:
        owned = own_declaration_paths_parallel(map(read_source, paths), context)
        base = args.base_source_root
        if only is not None and args.base_source_git is None and base is not None and base.is_dir():
            base_owned = own_declaration_paths_parallel(map(read_source, lean_source_paths(base)), context)
    if only is not None and base_owned is None:
        print("lint-dot-notation: no merge-base sources to compare ownership against; "
              "checking every file")
        only = None
    elif only is not None and not base_owned <= owned:
        # Owned namespaces only exclude candidates, so additions cannot add findings to unchanged files.
        print("lint-dot-notation: this change alters which namespaces Tau Ceti owns; "
              "checking every file")
        only = None
    if context is not None:
        context.save()
    if only is not None:
        found = find_violations_in_files([path for path in paths if path in only], namespace_names, owned)
    else:
        found = _find_violations_parallel(paths, namespace_names, owned)

    if args.write_baseline:
        write_baseline(args.baseline, found)
        print(f"lint-dot-notation: wrote {len(found)} baseline entries")
        return 0
    if not args.baseline.is_file():
        print(f"lint-dot-notation: error: baseline not found: {args.baseline}", file=sys.stderr)
        return 2

    try:
        known = Counter(read_baseline(args.baseline))
    except ValueError as error:
        print(f"lint-dot-notation: error: {error}", file=sys.stderr)
        return 2
    current = Counter(finding.declaration for finding in found)
    if only is not None and base_owned != owned and current.keys() & known.keys():
        # The baseline pools its entries by name, and private declarations in different modules can
        # share one: an unchanged file may already use the entry that would cover this finding.
        print("lint-dot-notation: this change adds namespaces Tau Ceti owns, and a changed module has "
              "a finding named in the baseline; checking every file")
        only = None
        found = _find_violations_parallel(paths, namespace_names, owned)
        current = Counter(finding.declaration for finding in found)
    new_counts = current - known
    new: list[Finding] = []
    for finding in found:
        if new_counts[finding.declaration]:
            new.append(finding)
            new_counts[finding.declaration] -= 1
    # Only a full run can tell which baseline entries have gone.
    fixed = sum((known - current).values()) if only is None else 0

    print(
        f"lint-dot-notation: {len(found)} total, {sum(known.values())} grandfathered, "
        f"{len(new)} new, {fixed} ratchetable"
    )
    if fixed:
        print("lint-dot-notation: baseline entries no longer found; regenerate with --write-baseline")
    if not new:
        return 0

    print("\nA Mathlib type's namespace is nested inside `namespace TauCeti`, so dot")
    print("notation on that type does not elaborate. Move the declaration to the type's")
    print("root namespace. Watch for `open` and `variable` commands that must move with it.\n")
    print("If the namespace belongs to a Tau Ceti type, give its definition an explicit")
    print("result sort such as `: Type _` or `: Prop`.\n")
    for finding in new:
        print(f"  {finding.render()}")
    # One compiler-style line per finding, relative to the project root, so the queue's
    # log reader hands each one to a repair task with its location and the remedy.
    for finding in new:
        path = finding.path.relative_to(args.source_root.parent).as_posix()
        print(f"{path}:{finding.line}:0: error: dot-notation namespace lint: {finding.declaration} "
              "puts a Mathlib type's namespace inside `namespace TauCeti`; move the declaration "
              "to the type's root namespace, or give a Tau Ceti type's definition an explicit "
              "result sort")
    return 1


if __name__ == "__main__":
    sys.exit(main())
