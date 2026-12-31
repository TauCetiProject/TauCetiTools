#!/usr/bin/env python3
"""Regression tests for ``scripts/lint-dot-notation.py``."""

from __future__ import annotations

import contextlib
import io
import json
import pathlib
import random
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import lean_source as lint


def findings(source: str, namespaces: set[str] | None = None):
    return lint.find_violations({pathlib.Path("TauCeti/Test.lean"): source}, namespaces or {"Foo"})


class DotNotationLintTests(unittest.TestCase):
    def test_named_section_does_not_corrupt_namespace_stack(self):
        source = """\
public section
namespace TauCeti
namespace Foo
def before (x : Foo) := x
section Chain
def inside (x : Foo) := x
end Chain
def after (x : Foo) := x
mutual
def mutualOne (x : Foo) := x
def mutualTwo (x : Foo) := x
end
def afterMutual (x : Foo) := x
end Foo
end TauCeti
end
"""
        self.assertEqual([finding.declaration for finding in findings(source)],
                         [f"TauCeti.Foo.{name}" for name in
                          ("before", "inside", "after", "mutualOne", "mutualTwo", "afterMutual")])

    def test_attribute_anonymous_instance_and_modifiers_are_detected(self):
        source = """\
namespace TauCeti
namespace Foo
@[expose] def attributed : Foo → Foo := fun x => x
@[simp,
  expose] theorem multilineAttribute (x : Foo) : True := True.intro
instance (x : Foo) : Inhabited Foo := ⟨x⟩
instance (priority := 100) (x : Foo) : Inhabited Foo := ⟨x⟩
nonrec def nonrecursive (x : Foo) := x
scoped instance namedInstance (x : Foo) : Inhabited Foo := ⟨x⟩
local instance localInstance (x : Foo) : Inhabited Foo := ⟨x⟩
partial def partialDefinition (x : Foo) := x
unsafe def unsafeDefinition (x : Foo) := x
def implicitOnly {x : Foo} := x
def connective (x : Foo × Foo) := x
class ClassDeclaration (x : Foo) : Prop where
  property : True
structure StructureDeclaration (x : Foo) where
  field : True
end Foo
end TauCeti
"""
        result = findings(source)
        names = [finding.declaration for finding in result]
        self.assertEqual(len(result), 11)
        self.assertEqual(sum("<anonymous instance " in name for name in names), 2)
        for expected in ("attributed", "multilineAttribute", "nonrecursive", "namedInstance",
                         "localInstance", "partialDefinition", "unsafeDefinition",
                         "ClassDeclaration", "StructureDeclaration"):
            self.assertIn(f"TauCeti.Foo.{expected}", names)

    def test_root_declaration_is_not_flagged(self):
        source = """\
namespace TauCeti
namespace Foo
def _root_.Foo.correct (x : Foo) := x
def misplaced (x : Foo) := x
end Foo
end TauCeti
"""
        self.assertEqual([finding.declaration for finding in findings(source)],
                         ["TauCeti.Foo.misplaced"])

    def test_function_valued_binders_are_not_receivers(self):
        source = """\
namespace TauCeti
namespace Foo
def returnsFoo : Foo := by
  exact (default : Foo)
def takesFunction (f : Foo → Foo) := f
def takesFoo (x : Foo) := x
end Foo
end TauCeti
"""
        self.assertEqual([finding.declaration for finding in findings(source)],
                         ["TauCeti.Foo.takesFoo"])

    def test_notation_receivers_and_dotted_subtypes(self):
        source = """\
namespace TauCeti
namespace ContinuousLinearMap
def notationReceiver (T : E →L[𝕜] F) := T
def dottedSubtype (hT : ContinuousLinearMap.IsFredholm T) := hT
end ContinuousLinearMap
namespace LinearMap
def linearMapReceiver (f : M →ₗ[R] N) := f
end LinearMap
namespace Equiv
def equivReceiver (e : α ≃ β) := e
def longerNotationIsNotEquiv (e : α ≃L[𝕜] β) := e
end Equiv
namespace ContinuousMap
def continuousMapReceiver (f : C(X, Y)) := f
def continuousMapValuedFunction (f : C(X, Y) → Z) := f
end ContinuousMap
namespace ContinuousMultilinearMap
def multilinearReceiver (f : E [×n]→L[𝕜] F) := f
def multilinearValuedFunction (f : (E [×n]→L[𝕜] F) → Z) := f
end ContinuousMultilinearMap
namespace RingHom
def ringHomReceiver (f : R →+* S) := f
end RingHom
namespace AlgEquiv
def algEquivReceiver (e : A ≃ₐ[R] B) := e
end AlgEquiv
namespace LinearIsometryEquiv
def linearIsometryEquivReceiver (e : E ≃ₗᵢ[𝕜] F) := e
end LinearIsometryEquiv
namespace Homeomorph
def homeomorphReceiver (e : X ≃ₜ Y) := e
def longerHomeomorphNotation (e : G ≃ₜ* H) := e
end Homeomorph
namespace Diffeomorph
def withCornersReceiver (e : M ≃ₘ^n⟮I, J⟯ N) := e
def withCornersInfiniteReceiver (e : M ≃ₘ⟮I, J⟯ N) := e
def modelReceiver (e : E ≃ₘ^n[𝕜] F) := e
def modelInfiniteReceiver (e : E ≃ₘ[𝕜] F) := e
end Diffeomorph
namespace BialgHom
def bialgHomReceiver (f : A →ₐc[R] B) := f
end BialgHom
namespace CoalgEquiv
def coalgEquivReceiver (e : A ≃ₗc[R] B) := e
end CoalgEquiv
namespace LinearPMap
def linearPMapReceiver (f : E →ₗ.[R] F) := f
def semilinearPMapReceiver (f : E →ₛₗ.[σ] F) := f
end LinearPMap
namespace Hom
def categoryHomReceiver (f : X ⟶ Y) := f
end Hom
namespace TensorProduct
def tensorProductReceiver (x : M ⊗[R] N) := x
end TensorProduct
namespace LieHom
def lieHomReceiver (f : L →ₗ⁅R⁆ L') := f
end LieHom
end TauCeti
"""
        result = findings(source, {"AlgEquiv", "BialgHom", "CoalgEquiv",
                                   "ContinuousLinearMap", "ContinuousMap",
                                   "ContinuousMultilinearMap", "Diffeomorph", "Equiv", "Hom",
                                   "Homeomorph", "LieHom", "LinearIsometryEquiv", "LinearMap",
                                   "LinearPMap", "RingHom", "TensorProduct"})
        self.assertEqual([finding.declaration for finding in result], [
            "TauCeti.ContinuousLinearMap.notationReceiver",
            "TauCeti.LinearMap.linearMapReceiver",
            "TauCeti.Equiv.equivReceiver",
            "TauCeti.ContinuousMap.continuousMapReceiver",
            "TauCeti.ContinuousMultilinearMap.multilinearReceiver",
            "TauCeti.RingHom.ringHomReceiver",
            "TauCeti.AlgEquiv.algEquivReceiver",
            "TauCeti.LinearIsometryEquiv.linearIsometryEquivReceiver",
            "TauCeti.Homeomorph.homeomorphReceiver",
            "TauCeti.Diffeomorph.withCornersReceiver",
            "TauCeti.Diffeomorph.withCornersInfiniteReceiver",
            "TauCeti.Diffeomorph.modelReceiver",
            "TauCeti.Diffeomorph.modelInfiniteReceiver",
            "TauCeti.BialgHom.bialgHomReceiver",
            "TauCeti.CoalgEquiv.coalgEquivReceiver",
            "TauCeti.LinearPMap.linearPMapReceiver",
            "TauCeti.LinearPMap.semilinearPMapReceiver",
            "TauCeti.Hom.categoryHomReceiver",
            "TauCeti.TensorProduct.tensorProductReceiver",
            "TauCeti.LieHom.lieHomReceiver",
        ])

    def test_scoped_variable_and_dotted_name_are_detected(self):
        source = """\
namespace TauCeti
namespace Foo
variable (x : Foo)
variable {y : Foo}
def fromVariable : x = x := rfl
def implicitVariable : y = y := rfl
end Foo
def Foo.dotted (x : Foo) := x
def Foo.termType (x : Foo.term) := x
end TauCeti
"""
        self.assertEqual([finding.declaration for finding in findings(source)],
                         ["TauCeti.Foo.fromVariable", "TauCeti.Foo.dotted"])

    def test_include_and_omit_follow_scope(self):
        source = """\
namespace TauCeti
namespace Foo
variable (x : Foo)
include x
theorem included : True := True.intro
section Inner
omit x
theorem omittedInside : True := True.intro
end Inner
theorem restored : True := True.intro
omit x
theorem omittedAfter : True := True.intro
include x in
theorem includedOnce : True := True.intro
theorem omittedFinally : True := True.intro
end Foo
end TauCeti
"""
        self.assertEqual([finding.declaration for finding in findings(source)], [
            "TauCeti.Foo.included",
            "TauCeti.Foo.restored",
            "TauCeti.Foo.includedOnce",
        ])

    def test_owned_names_are_lowercase_and_matched_by_full_path(self):
        sources = {
            pathlib.Path("TauCeti/Own.lean"): """\
namespace TauCeti
def prod : Type := Nat
namespace prod
def fst (x : prod) := x
end prod
end TauCeti
""",
            pathlib.Path("TauCeti/Other.lean"): """\
namespace TauCeti
namespace prod
def correctlyOwned (x : prod) := x
end prod
end TauCeti
""",
            pathlib.Path("TauCeti/Unrelated.lean"): """\
namespace TauCeti.Other
namespace prod
def misplaced (x : prod) := x
end prod
end TauCeti.Other
""",
            pathlib.Path("TauCeti/Nested.lean"): """\
namespace TauCeti
def Quiver.IsAcyclic : Type := Nat
end TauCeti
""",
            pathlib.Path("TauCeti/NestedOther.lean"): """\
namespace TauCeti.Quiver.IsAcyclic
def correctlyNested (x : Quiver.IsAcyclic) := x
end TauCeti.Quiver.IsAcyclic
""",
        }
        self.assertEqual([finding.declaration for finding in
                          lint.find_violations(sources, {"prod", "Quiver", "IsAcyclic"})],
                         ["TauCeti.Other.prod.misplaced"])

    def test_value_declaration_does_not_exempt_a_namespace(self):
        source = """\
namespace TauCeti
def Foo : Nat := 0
namespace Foo
def stillMisplaced (x : _root_.Foo) := x
end Foo
end TauCeti
"""
        self.assertEqual([finding.declaration for finding in findings(source)],
                         ["TauCeti.Foo.stillMisplaced"])

    def test_nested_owned_type_does_not_exempt_an_outer_namespace(self):
        source = """\
namespace TauCeti.Foo
structure Owned
namespace Owned
def stillMisplaced (x : _root_.Foo) := x
end Owned
end TauCeti.Foo
"""
        self.assertEqual([finding.declaration for finding in findings(source)],
                         ["TauCeti.Foo.Owned.stillMisplaced"])

    def test_owned_type_does_not_exempt_a_nested_mathlib_named_namespace(self):
        source = """\
namespace TauCeti
def Owned : Type := Nat
namespace Owned.Foo
def stillMisplaced (x : _root_.Foo) := x
end Owned.Foo
end TauCeti
"""
        self.assertEqual([finding.declaration for finding in findings(source)],
                         ["TauCeti.Owned.Foo.stillMisplaced"])

    def test_strict_implicit_type_binder_does_not_make_a_value_an_owned_type(self):
        source = """\
namespace TauCeti
def Foo ⦃α : Type⦄ (n : Nat) : Nat := n
namespace Foo
def stillMisplaced (x : _root_.Foo) := x
end Foo
end TauCeti
"""
        self.assertEqual([finding.declaration for finding in findings(source)],
                         ["TauCeti.Foo.stillMisplaced"])

    def test_explicit_receiver_after_strict_implicit_binder_is_detected(self):
        source = """\
namespace TauCeti.Foo
theorem detected ⦃α : Type⦄ (x : _root_.Foo) : True := True.intro
end TauCeti.Foo
"""
        self.assertEqual([finding.declaration for finding in findings(source)],
                         ["TauCeti.Foo.detected"])

    def test_parenthesized_arrow_domain_does_not_make_a_value_an_owned_type(self):
        source = """\
namespace TauCeti
def Foo : (Type u) → Nat := fun _ ↦ 0
namespace Foo
def stillMisplaced (x : _root_.Foo) := x
end Foo
end TauCeti
"""
        self.assertEqual([finding.declaration for finding in findings(source)],
                         ["TauCeti.Foo.stillMisplaced"])

    def test_indexed_type_family_is_an_owned_type(self):
        source = """\
namespace TauCeti
def Foo : Nat → Type := fun _ ↦ Nat
def Bar : Nat -> Type := fun _ ↦ Nat
namespace Foo
def correctlyOwned (x : _root_.Foo 0) := x
end Foo
end TauCeti
"""
        self.assertEqual(findings(source), [])
        self.assertIn(("TauCeti", "Bar"), lint.own_declaration_paths(
            {pathlib.Path("TauCeti/Test.lean"): source}))

    def test_unannotated_type_alias_is_not_an_owned_type(self):
        source = """\
namespace TauCeti
abbrev Foo := Nat
namespace Foo
def stillMisplaced (x : _root_.Foo) := x
end Foo
end TauCeti
"""
        self.assertEqual([finding.declaration for finding in findings(source)],
                         ["TauCeti.Foo.stillMisplaced"])

    def test_prop_and_opaque_sort_results_are_owned(self):
        source = """\
namespace TauCeti
def Predicate : Prop := True
opaque Hidden : Type
def Family : ∀ n : Nat, Type := fun _ ↦ Nat
def Parenthesized : (Nat → Type) := fun _ ↦ Nat
end TauCeti
"""
        self.assertEqual(lint.own_declaration_paths(
            {pathlib.Path("TauCeti/Test.lean"): source}),
            {("TauCeti", "Predicate"), ("TauCeti", "Hidden"),
             ("TauCeti", "Family"), ("TauCeti", "Parenthesized")})

    def test_universe_annotation_is_not_part_of_a_declaration_name(self):
        source = """\
namespace TauCeti
def Foo.{u} (X : Type u) : Type u := X
namespace Foo
def correctlyOwned (x : _root_.Foo Type) := x
end Foo
end TauCeti
"""
        self.assertEqual(findings(source), [])
        self.assertIn(("TauCeti", "Foo"), lint.own_declaration_paths(
            {pathlib.Path("TauCeti/Test.lean"): source}))

    def test_missing_mathlib_checkout_fails_loudly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            source_root = root / "TauCeti"
            source_root.mkdir()
            baseline = root / "baseline.txt"
            baseline.write_text("")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                result = lint.main(
                    ["--mathlib-root", str(root / "missing"), "--source-root", str(source_root),
                     "--baseline", str(baseline)])
        self.assertEqual(result, 2)
        self.assertIn("Mathlib source directory not found", stderr.getvalue())

    def test_primed_identifier_does_not_open_a_character_literal(self):
        cleaned = lint.strip_comments_and_strings("Homeomorph.prodAssoc F F' G' ''\ndef next := 1\n")
        self.assertIn("def next", cleaned)

    def test_raw_strings_and_quoted_identifiers_preserve_following_declarations(self):
        source = ('def «"» := r#"""#\n'
                  'def text := r###"namespace Hidden "# /- text\n'
                  'def hidden := 1 "###\n'
                  'def next := 1\n')
        cleaned = lint.strip_comments_and_strings(source)
        self.assertEqual(len(cleaned), len(source))
        self.assertEqual(cleaned.count("\n"), source.count("\n"))
        self.assertIn("def next := 1", cleaned)
        self.assertNotIn("Hidden", cleaned)
        self.assertNotIn("hidden", cleaned)

    def test_quoted_namespace_is_not_truncated_to_an_unquoted_prefix(self):
        self.assertEqual(lint.scopes("namespace Foo.«bar»\nend Foo.«bar»\n"), [])

    def test_identifier_suffixes_do_not_start_raw_strings_or_characters(self):
        for prefix in ('Foo.r', 'f!r', 'f?r', '℘r'):
            source = 'def text := ' + prefix + '"\\\" /- "\ndef next := 1\n'
            with self.subTest(prefix=prefix):
                self.assertIn('def next := 1', lint.strip_comments_and_strings(source))
        source = 'def text := f!\'"\' /- "\ndef next := 1\n'
        self.assertIn('def next := 1', lint.strip_comments_and_strings(source))

    def test_literal_string_text_can_be_preserved_for_conservative_guards(self):
        source = ('def text := "set_option"\n'
                  'def raw := r#"set_option """#\n'
                  '-- set_option maxRecDepth 4000\n'
                  'def next := 1\n')
        cleaned = lint.strip_comments_and_strings(source, mask_strings=False)
        self.assertEqual(len(cleaned), len(source))
        self.assertEqual(cleaned.count("set_option"), 2)
        self.assertNotIn("maxRecDepth", cleaned)
        self.assertIn("def next := 1", cleaned)
        self.assertNotIn("set_option", lint.strip_comments_and_strings(source))

    def test_main_rejects_new_and_reports_ratchetable_findings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            mathlib = root / "Mathlib"
            source_root = root / "TauCeti"
            mathlib.mkdir()
            source_root.mkdir()
            (mathlib / "Foo.lean").write_text("namespace Foo\nend Foo\n")
            source = source_root / "Test.lean"
            source.write_text("namespace TauCeti\nnamespace Foo\ndef bar (x : Foo) := x\n"
                              "end Foo\nend TauCeti\n")
            baseline = pathlib.Path(directory) / "baseline.txt"
            baseline.write_text("")
            args = ["--mathlib-root", str(mathlib), "--source-root", str(source_root),
                    "--baseline", str(baseline)]
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(lint.main(args), 1)
                self.assertEqual(lint.main([*args, "--write-baseline"]), 0)
                source.write_text("namespace TauCeti\ndef _root_.Foo.bar (x : Foo) := x\nend TauCeti\n")
                self.assertEqual(lint.main(args), 0)
            self.assertIn("1 new", stdout.getvalue())
            self.assertIn("1 ratchetable", stdout.getvalue())
            self.assertIn("\nTauCeti/Test.lean:3:0: error: dot-notation namespace lint: "
                          "TauCeti.Foo.bar puts", stdout.getvalue())
            with contextlib.redirect_stderr(io.StringIO()):
                missing = ["--only-modules", str(root / "missing.txt")]
                self.assertEqual(lint.main([*args, *missing]), 2)


class ParsingContextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = pathlib.Path(temporary.name)
        self.path = self.root / "context.json"

    def test_warm_context_parses_no_unchanged_content(self):
        text = "namespace TauCeti\nstructure Foo where\n  x : Nat\nend TauCeti\n"
        context = lint.ParsingContext(self.path)
        expected = context.collect("ownership", [text])
        namespaces = context.collect("namespaces", ["namespace Foo\nend Foo\n"])
        with contextlib.redirect_stdout(io.StringIO()):
            context.save()
        warm = lint.ParsingContext(self.path)
        with patch.object(lint, "_parse_context_chunk", side_effect=AssertionError("parsed unchanged source")):
            self.assertEqual(warm.collect("ownership", [text, text]), expected)
            self.assertEqual(warm.collect("namespaces", ["namespace Foo\nend Foo\n"]), namespaces)
        self.assertEqual(warm.parsed, {"namespaces": 0, "ownership": 0})

    def test_only_new_content_is_parsed_and_deleted_types_are_not_retained(self):
        old = "namespace TauCeti\nstructure Foo where\n  x : Nat\nend TauCeti\n"
        unchanged = "namespace TauCeti\ndef unrelated := 1\nend TauCeti\n"
        context = lint.ParsingContext(self.path)
        context.collect("ownership", [old, unchanged])
        with contextlib.redirect_stdout(io.StringIO()):
            context.save()
        warm = lint.ParsingContext(self.path)
        self.assertEqual(warm.collect("ownership", ["module\n", unchanged]), set())
        self.assertEqual(warm.parsed["ownership"], 1)

    def test_changed_mathlib_content_is_reparsed(self):
        context = lint.ParsingContext(self.path)
        self.assertEqual(context.collect("namespaces", ["namespace Foo\nend Foo\n"]), {"Foo"})
        with contextlib.redirect_stdout(io.StringIO()):
            context.save()
        warm = lint.ParsingContext(self.path)
        self.assertEqual(warm.collect("namespaces", ["namespace Bar\nend Bar\n"]), {"Bar"})
        self.assertEqual(warm.parsed["namespaces"], 1)

    def test_invalid_cache_and_parser_changes_fall_back_to_parsing(self):
        context = lint.ParsingContext(self.path)
        context.collect("namespaces", ["namespace Foo\n"])
        with contextlib.redirect_stdout(io.StringIO()):
            context.save()
        stale = json.loads(self.path.read_text())
        stale["parser"] = "0" * 64
        for data in ("{", "[]", json.dumps(stale),
                     json.dumps({"version": 1, "parser": context.parser,
                                 "entries": {"namespaces": [], "ownership": {}}})):
            with self.subTest(data=data):
                self.path.write_text(data)
                warm = lint.ParsingContext(self.path)
                self.assertEqual(warm.collect("namespaces", ["namespace Foo\n"]), {"Foo"})
                self.assertEqual(warm.parsed["namespaces"], 1)

    def test_scoped_cached_lint_matches_full_oracle_on_type_removal(self):
        mathlib = self.root / "Mathlib"
        mathlib.mkdir()
        (mathlib / "Foo.lean").write_text("namespace Foo\nend Foo\n")
        source = self.root / "candidate/TauCeti"
        source.mkdir(parents=True)
        (source / "Types.lean").write_text(
            "namespace TauCeti\nstructure Foo where\n  x : Nat\nend TauCeti\n")
        (source / "Use.lean").write_text(
            "namespace TauCeti.Foo\ndef misplaced (x : Foo) := x\nend TauCeti.Foo\n")
        base = self.root / "base/TauCeti"
        shutil.copytree(source, base)
        baseline = self.root / "baseline.txt"
        baseline.write_text("")
        modules = self.root / "modules.txt"
        modules.write_text("TauCeti.Types\n")
        args = ["--mathlib-root", str(mathlib), "--source-root", str(source),
                "--baseline", str(baseline), "--context-cache", str(self.path)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(lint.main(args), 0)
        (source / "Types.lean").write_text("module\n")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = lint.main([*args, "--only-modules", str(modules), "--base-source-root", str(base)])
            oracle = lint.main(args[:-2])
        self.assertEqual(result, oracle)
        self.assertEqual(result, 1)
        self.assertIn("checking every file", output.getvalue())
        self.assertIn("0 Mathlib and 1 TauCeti new source contents", output.getvalue())

    def test_small_scoped_edit_reuses_context_but_recomputes_findings(self):
        mathlib = self.root / "Mathlib"
        mathlib.mkdir()
        (mathlib / "Foo.lean").write_text("namespace Foo\nend Foo\n")
        source = self.root / "candidate/TauCeti"
        source.mkdir(parents=True)
        (source / "Use.lean").write_text("namespace Foo\ndef correct (x : Foo) := x\nend Foo\n")
        base = self.root / "base/TauCeti"
        shutil.copytree(source, base)
        baseline = self.root / "baseline.txt"
        baseline.write_text("")
        modules = self.root / "modules.txt"
        modules.write_text("TauCeti.Use\n")
        args = ["--mathlib-root", str(mathlib), "--source-root", str(source),
                "--baseline", str(baseline), "--context-cache", str(self.path)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(lint.main(args), 0)
        (source / "Use.lean").write_text(
            "namespace TauCeti.Foo\ndef misplaced (x : Foo) := x\nend TauCeti.Foo\n")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(lint.main([*args, "--only-modules", str(modules),
                                        "--base-source-root", str(base)]), 1)
        self.assertIn("0 Mathlib and 1 TauCeti new source contents", output.getvalue())
        self.assertNotIn("checking every file", output.getvalue())
        self.assertIn("1 new", output.getvalue())

    def _sparse_base(self, files: dict[str, bytes | str]) -> pathlib.Path:
        """A Git checkout of ``files`` whose working tree, like CI's sparse B, lacks them."""
        base = self.root / "sparse-base"
        base.mkdir()

        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(base), "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                            *args], check=True, capture_output=True)

        git("init", "-q")
        for name, data in files.items():
            (base / name).parent.mkdir(parents=True, exist_ok=True)
            (base / name).write_bytes(data if isinstance(data, bytes) else data.encode())
        git("add", "--all")
        git("commit", "-qm", "base")
        for name in files:
            (base / name).unlink()
        return base

    def test_git_base_sources_match_a_complete_checkout(self):
        # CRLF line ends and an invalid UTF-8 byte exercise read_text's decoding.
        files = {"TauCeti/Types.lean": b"namespace TauCeti\r\nstructure Foo where\n  x : Nat\nend TauCeti\n",
                 "TauCeti/Deep/Use.lean": b"namespace TauCeti.Foo\nend TauCeti.Foo\n\xff",
                 "TauCeti/notes.md": b"not a source\n", "Other/Skip.lean": b"namespace Elsewhere\n"}
        complete = self.root / "complete"
        for name, data in files.items():
            (complete / name).parent.mkdir(parents=True, exist_ok=True)
            (complete / name).write_bytes(data)
        base = self._sparse_base(files)
        from_git = lint.git_lean_sources(base, "TauCeti")
        from_tree = {path: path.read_text(errors="ignore") for path in (complete / "TauCeti").rglob("*.lean")}
        self.assertEqual({str(p.relative_to(base)): t for p, t in from_git.items()},
                         {str(p.relative_to(complete)): t for p, t in from_tree.items()})
        self.assertIsNone(lint.git_lean_sources(base, "Absent"))

    def test_git_base_sources_refuse_attributes(self):
        base = self._sparse_base({"TauCeti/A.lean": "namespace TauCeti\n", "docs/.gitattributes": "* text\n"})
        self.assertIsNone(lint.git_lean_sources(base, "TauCeti"))

    def test_scoped_lint_reads_base_sources_from_git(self):
        mathlib = self.root / "Mathlib"
        mathlib.mkdir()
        (mathlib / "Foo.lean").write_text("namespace Foo\nend Foo\n")
        source = self.root / "candidate/TauCeti"
        source.mkdir(parents=True)
        (source / "Use.lean").write_text("namespace Foo\ndef correct (x : Foo) := x\nend Foo\n")
        base = self._sparse_base({"TauCeti/Use.lean": (source / "Use.lean").read_text()})
        baseline = self.root / "baseline.txt"
        baseline.write_text("")
        modules = self.root / "modules.txt"
        modules.write_text("TauCeti.Use\n")
        args = ["--mathlib-root", str(mathlib), "--source-root", str(source), "--baseline", str(baseline)]
        (source / "Use.lean").write_text(
            "namespace TauCeti.Foo\ndef misplaced (x : Foo) := x\nend TauCeti.Foo\n")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(lint.main([*args, "--only-modules", str(modules), "--base-source-git", str(base)]), 1)
        self.assertNotIn("checking every file", output.getvalue())
        self.assertIn("1 new", output.getvalue())
        # Ownership added since B (read from Git) excludes the finding; no other file is checked.
        (source / "Types.lean").write_text("namespace TauCeti\nstructure Foo where\n  x : Nat\nend TauCeti\n")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(lint.main([*args, "--only-modules", str(modules), "--base-source-git", str(base)]), 0)
        self.assertNotIn("checking every file", output.getvalue())

    def test_git_base_sources_stream_one_file_at_a_time(self):
        files = {f"TauCeti/M{i}.lean": f"namespace TauCeti\ndef d{i} := {i}\nend TauCeti\n" for i in range(5)}
        base = self._sparse_base(files)
        stream = lint.git_lean_source_stream(base, "TauCeti")
        first = next(stream)
        self.assertEqual(first[1], files[str(first[0].relative_to(base))])
        stream.close()  # an abandoned stream stops its git process
        self.assertEqual(len(dict(lint.git_lean_source_stream(base, "TauCeti"))), 5)
        self.assertEqual(dict(lint.git_lean_source_stream(base, "TauCeti")), lint.git_lean_sources(base, "TauCeti"))

    def test_git_base_source_failure_is_an_os_error(self):
        base = self._sparse_base({"TauCeti/A.lean": "namespace TauCeti\n"})
        stream = lint.git_lean_source_stream(base, "TauCeti")
        objects = base / ".git/objects"
        for loose in objects.glob("??/*"):
            loose.chmod(0o600)
            loose.write_bytes(b"corrupt")
        with self.assertRaises(OSError):
            list(stream)


    def test_git_deadline_counts_only_time_spent_waiting_for_git(self):
        process = subprocess.Popen(["sleep", "30"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        watchdog = lint._GitWatchdog(process, timeout=0.3, interval=0.05)
        try:
            time.sleep(0.6)  # the consumer parsing between reads: not charged
            self.assertIsNone(process.poll())
            with watchdog.reading():
                process.wait(timeout=5)  # waiting on Git: charged, so the watchdog kills it
            self.assertTrue(watchdog.expired)
        finally:
            watchdog.stop()


class BoundedMemoryTests(unittest.TestCase):
    """The lint reads sources a bounded batch at a time, with the same results as reading them all."""

    TYPES = "namespace TauCeti\nstructure Foo where\n  x : Nat\nend TauCeti\n"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = pathlib.Path(temporary.name)

    def test_batches_are_bounded_and_preserve_order(self):
        texts = ["a" * 10, "b" * 10, "c" * 10, "d"]
        batches = list(lint._bounded_batches(texts, lambda text: text, limit=2 * sys.getsizeof("a" * 10)))
        self.assertEqual(batches, [texts[:2], texts[2:]])
        self.assertEqual(list(lint._bounded_batches([], lambda text: text)), [])

    def test_small_batches_give_the_same_ownership_and_context(self):
        texts = [self.TYPES, "namespace TauCeti\nclass Bar : Prop\nend TauCeti\n", self.TYPES, "module\n"]
        expected = lint.own_declaration_paths({pathlib.Path(str(i)): t for i, t in enumerate(texts)})
        self.assertEqual(expected, {("TauCeti", "Foo"), ("TauCeti", "Bar")})
        consumed = []

        def lazily():
            for text in texts:
                consumed.append(text)
                yield text

        with patch.object(lint, "BATCH_BYTES", 1):
            self.assertEqual(lint.own_declaration_paths_parallel(lazily()), expected)
            context = lint.ParsingContext(self.root / "context.json")
            self.assertEqual(context.collect("ownership", iter(texts)), expected)
        self.assertEqual(consumed, texts)
        self.assertEqual(context.parsed["ownership"], 3)  # the repeated text is parsed once
        self.assertEqual(len(context.used["ownership"]), 3)

    def _tree(self):
        mathlib = self.root / "Mathlib"
        mathlib.mkdir()
        (mathlib / "Foo.lean").write_text("namespace Foo\nend Foo\n")
        (mathlib / "Bar.lean").write_text("namespace Bar\nend Bar\n")
        source = self.root / "TauCeti"
        (source / "Deep").mkdir(parents=True)
        for i in range(6):
            (source / f"Use{i}.lean").write_text(
                f"namespace TauCeti.Foo\ndef misplaced{i} (x : Foo) := x\nend TauCeti.Foo\n")
        (source / "Deep/Bar.lean").write_text("namespace TauCeti.Bar\ndef wrong (x : Bar) := x\nend TauCeti.Bar\n")
        return mathlib, source

    def test_full_lint_reads_each_file_in_its_worker_with_the_same_findings(self):
        mathlib, source = self._tree()
        baseline = self.root / "baseline.txt"
        args = ["--mathlib-root", str(mathlib), "--source-root", str(source), "--baseline", str(baseline)]
        sources = {path: path.read_text() for path in source.rglob("*.lean")}
        oracle = lint.find_violations(sources, lint.mathlib_namespaces(mathlib))
        self.assertEqual(len(oracle), 7)
        for batch in (1, lint.BATCH_BYTES):
            with self.subTest(batch=batch), patch.object(lint, "BATCH_BYTES", batch), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(lint.main([*args, "--write-baseline",
                                            "--context-cache", str(self.root / f"context{batch}.json")]), 0)
                self.assertEqual(lint.read_baseline(baseline), [finding.declaration for finding in oracle])
        self.assertEqual(lint._find_violations_parallel(list(sources), lint.mathlib_namespaces(mathlib),
                                                        lint.own_declaration_paths(sources)), oracle)

    def test_scoped_lint_reads_only_changed_modules_for_findings(self):
        mathlib, source = self._tree()
        base = self.root / "base/TauCeti"
        shutil.copytree(source, base)
        baseline = self.root / "baseline.txt"
        baseline.write_text("")
        modules = self.root / "modules.txt"
        modules.write_text("TauCeti.Use3\nTauCeti.Gone\n")
        read = []
        original = lint.read_source

        def recording(path):
            read.append(path)
            return original(path)

        output = io.StringIO()
        with patch.object(lint, "read_source", recording), contextlib.redirect_stdout(output):
            self.assertEqual(lint.main(["--mathlib-root", str(mathlib), "--source-root", str(source),
                                        "--baseline", str(baseline), "--only-modules", str(modules),
                                        "--base-source-root", str(base)]), 1)
        self.assertIn("1 new", output.getvalue())
        self.assertIn("TauCeti/Use3.lean:2:0: error", output.getvalue())
        # Ownership reads each head and base file once; findings re-read only the changed module.
        self.assertEqual(read.count(source / "Use3.lean"), 2)
        self.assertEqual(read.count(source / "Use0.lean"), 1)
        self.assertEqual(read.count(base / "Use0.lean"), 1)


class SharedFilesTests(unittest.TestCase):
    """A scoped lint of a checkout against its own merge base in Git, as the local checks run it.

    The oracle is the same lint with the complete base tree in a directory.
    """

    TYPE = "namespace TauCeti\nstructure {0} where\n  x : Nat\nend TauCeti\n"
    USE = "namespace TauCeti.{0}\ndef misplaced (x : {0}) := x\nend TauCeti.{0}\n"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = pathlib.Path(directory.name)
        self.mathlib = self.root / "Mathlib"
        self.mathlib.mkdir()
        (self.mathlib / "Names.lean").write_text("".join(f"namespace T{i}\nend T{i}\n" for i in range(6)))
        (self.root / "baseline.txt").write_text("")
        self.repo = self.root / "repo"
        self.source = self.repo / "TauCeti"
        self.source.mkdir(parents=True)
        self.git("init", "-q")

    def git(self, *args, repo=None):
        return subprocess.run(["git", "-C", str(repo or self.repo), "-c", "user.name=CI", "-c",
                               "user.email=ci@example.invalid", "-c", "protocol.file.allow=always", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, **files):
        """Commit `files` (module name to text) and keep a complete copy of that tree as the oracle's base."""
        for name, text in files.items():
            (self.source / f"{name}.lean").write_text(text)
        self.git("add", "--all")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        shutil.rmtree(self.root / "base", ignore_errors=True)
        shutil.copytree(self.source, self.root / "base/TauCeti", symlinks=True)

    def lint(self, *base, modules=(), source=None, cache=()):
        (self.root / "modules.txt").write_text("".join(f"TauCeti.{name}\n" for name in modules))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = lint.main(["--mathlib-root", str(self.mathlib), "--source-root", str(source or self.source),
                              "--baseline", str(self.root / "baseline.txt"), *cache,
                              "--only-modules", str(self.root / "modules.txt"), *base])
        return code, output.getvalue()

    def against_git(self, repo=None, **options):
        return self.lint("--base-source-git", str(repo or self.repo), "--base-source-commit", self.base, **options)

    def assert_agrees(self, **options):
        result = self.against_git(**options)
        self.assertEqual(result, self.lint("--base-source-root", str(self.root / "base/TauCeti"), **options))
        return result

    def test_random_changes_agree_with_a_complete_base_tree(self):
        choose = random.Random(1)
        seen = set()

        def text():
            kind = choose.choice(("type", "use", "plain"))
            i = choose.randrange(6)
            return {"type": self.TYPE, "use": self.USE}.get(kind, "def d{0} := {0}\n").format(f"T{i}")
        for trial in range(60):
            shutil.rmtree(self.source)
            self.source.mkdir()
            self.commit(**{f"M{i}": text() for i in range(8)}, Marker=f"-- {trial}\n")
            for _ in range(choose.randrange(4)):
                files = sorted(self.source.glob("*.lean"))
                path = choose.choice(files)
                action = choose.choice(("edit", "delete", "rename", "add", "copy", "swap"))
                if action == "edit":
                    path.write_text(text())
                elif action == "delete" and len(files) > 1:
                    path.unlink()
                elif action == "rename":
                    path.rename(self.source / f"R{choose.randrange(99)}.lean")
                elif action == "add":
                    (self.source / f"N{choose.randrange(99)}.lean").write_text(text())
                elif action == "copy":
                    shutil.copy(path, self.source / f"C{choose.randrange(99)}.lean")
                elif action == "swap":
                    other = choose.choice(files)
                    one, two = path.read_text(), other.read_text()
                    path.write_text(two)
                    other.write_text(one)
            old = {path.name: path.read_text() for path in (self.root / "base/TauCeti").glob("*.lean")}
            changed = [path.stem for path in sorted(self.source.glob("*.lean"))
                       if old.get(path.name) != path.read_text()]
            if trial % 3:  # the branch is ahead of its merge base, with or without edits on top
                self.git("add", "--all")
                self.git("commit", "-q", "--allow-empty", "-m", "branch")
            code, output = self.assert_agrees(modules=changed)
            if trial % 2:
                for state in ("cold", "warm"):
                    with self.subTest(trial=trial, state=state):
                        cached = self.against_git(modules=changed, cache=("--context-cache", str(self.root / "c.json")))
                        self.assertEqual(cached[0], code)
                        self.assertEqual([line for line in cached[1].splitlines() if "parsed context" not in line],
                                         output.splitlines())
            seen.add((code, "checking every file" in output))
        self.assertEqual(seen, {(0, False), (0, True), (1, False), (1, True)})

    def test_only_removed_ownership_checks_every_file(self):
        type_, use = self.TYPE.format, self.USE.format
        for name, types, scoped, expected in (
                ("added", {"New": type_("T1")}, ["New"], (0, False)),
                ("moved", {"Types": "module\n", "New": type_("T0")}, ["Types", "New"], (0, False)),
                ("removed", {"Types": "module\n"}, ["Types"], (1, True)),
                ("replaced", {"Types": type_("T1")}, ["Types"], (1, True))):
            with self.subTest(name):
                shutil.rmtree(self.repo)
                self.source.mkdir(parents=True)
                self.git("init", "-q")
                self.commit(Types=type_("T0"), Use=use("T0"))
                for module, text in types.items():
                    (self.source / f"{module}.lean").write_text(text)
                code, output = self.assert_agrees(modules=scoped)
                self.assertEqual((code, "checking every file" in output), expected)

    def test_added_ownership_does_not_share_an_unchanged_files_baseline_entry(self):
        # Private declarations in different modules can have the same name.
        use = "namespace TauCeti.T0\nprivate def f (x : T0) := x\nend TauCeti.T0\n"
        name = "TauCeti.T0.f"
        for entries, new in (([name], 1), ([name, name], 0)):
            with self.subTest(entries=len(entries)):
                shutil.rmtree(self.repo)
                self.source.mkdir(parents=True)
                self.git("init", "-q")
                self.commit(A=use)
                (self.root / "baseline.txt").write_text(f"TauCeti/A.lean\t{json.dumps(entries)}\n")
                (self.source / "B.lean").write_text(use + self.TYPE.format("Extra"))
                code, output = self.assert_agrees(modules=["B"])
                self.assertEqual((code, "checking every file" in output), (new, True))
                self.assertIn(f"2 total, {len(entries)} grandfathered, {new} new", output)
                full = io.StringIO()
                with contextlib.redirect_stdout(full):
                    self.assertEqual(lint.main(["--mathlib-root", str(self.mathlib), "--source-root", str(self.source),
                                                "--baseline", str(self.root / "baseline.txt")]), new)
                self.assertIn(f"{new} new", full.getvalue())

    def test_edits_git_does_not_report_still_change_ownership(self):
        def ignored(flag):
            self.git("update-index", flag, "TauCeti/Types.lean")
            (self.source / "Types.lean").write_text("module\n")
        for name, hide in (("assume-unchanged", lambda: ignored("--assume-unchanged")),
                           ("skip-worktree", lambda: ignored("--skip-worktree"))):
            with self.subTest(name):
                shutil.rmtree(self.repo)
                self.source.mkdir(parents=True)
                self.git("init", "-q")
                self.commit(Types=self.TYPE.format("T0"), Use=self.USE.format("T0"), Other=self.USE.format("T0"))
                hide()
                self.assertEqual(self.git("diff", "--name-only", self.base), "")
                self.assertIn("checking every file", self.assert_agrees()[1])

    def test_a_type_in_a_nested_repository_is_owned(self):
        self.commit(Use=self.USE.format("T1"))
        self.assertEqual(self.assert_agrees(modules=["Use"])[0], 1)
        (self.source / "Sub").mkdir()
        self.git("init", "-q", repo=self.source / "Sub")
        (self.source / "Sub/New.lean").write_text(self.TYPE.format("T1"))
        self.assertEqual(self.git("diff", "--name-only", self.base), "")
        code, output = self.assert_agrees(modules=["Use"])
        self.assertEqual((code, "checking every file" in output), (0, False))

    def test_a_base_with_links_or_attributes_checks_every_file(self):
        for name in ("link", "attributes"):
            with self.subTest(name):
                shutil.rmtree(self.repo)
                self.source.mkdir(parents=True)
                self.git("init", "-q")
                target = self.source / "types.txt"
                target.write_text(self.TYPE.format("T0"))
                if name == "link":
                    (self.source / "Types.lean").symlink_to("types.txt")
                else:
                    (self.repo / ".gitattributes").write_text("*.txt text\n")
                    (self.source / "Types.lean").write_text(target.read_text())
                self.commit(Use=self.USE.format("T0"))
                self.assertIn("no merge-base sources", self.against_git()[1])
                (target if name == "link" else self.source / "Types.lean").write_text("module\n")
                code, output = self.against_git()
                self.assertEqual(code, 1)
                self.assertIn("checking every file", output)

    def test_unusual_names_and_contents(self):
        crlf = self.TYPE.format("T0").replace("\n", "\r\n").encode()
        for name, data in (("Crlf", crlf), ("Bad", b"\xff" + self.TYPE.format("T1").encode()),
                           ("a b\u2028\nc \u03bb", self.TYPE.format("T2").encode()), ("Empty", b"")):
            (self.source / f"{name}.lean").write_bytes(data)
        self.commit(Use=self.USE.format("T3"), Same=self.TYPE.format("T0"))
        self.assertNotIn("checking every file", self.assert_agrees()[1])
        (self.source / "Crlf.lean").write_bytes(crlf.replace(b"\r", b""))  # other content, same ownership
        self.assertNotIn("checking every file", self.assert_agrees(modules=["Crlf"])[1])
        (self.source / "a b\u2028\nc \u03bb.lean").unlink()
        self.assertIn("checking every file", self.assert_agrees()[1])
        (self.source / "Bad.lean").write_bytes(b"\xfe")
        self.assertIn("checking every file", self.assert_agrees()[1])

    def test_only_files_with_new_content_are_read_twice_and_only_lost_content_from_git(self):
        self.commit(**{f"M{i}": self.TYPE.format(f"T{i}") for i in range(4)})
        (self.source / "M0.lean").write_text(self.TYPE.format("T0") + "-- edited\n")
        (self.source / "M1.lean").rename(self.source / "Renamed.lean")
        wanted, read = [], []
        texts, read_bytes = lint._git_blob_texts, pathlib.Path.read_bytes

        def recorded_blobs(checkout, command, blobs, *rest):
            wanted.extend(path for path, _ in blobs)
            return texts(checkout, command, blobs, *rest)

        def recorded_read(path):
            read.append(path.name)
            return read_bytes(path)
        cache = ("--context-cache", str(self.root / "context.json"))
        with patch.object(lint, "_git_blob_texts", recorded_blobs), patch.object(pathlib.Path, "read_bytes", recorded_read):
            code, output = self.against_git(modules=["M0", "Renamed"], cache=cache)
        self.assertEqual(code, 0)
        self.assertNotIn("checking every file", output)
        self.assertEqual(wanted, ["TauCeti/M0.lean"])
        self.assertEqual(sorted(name for name in read if name != "lean_source.py"),
                         ["M0.lean", "M2.lean", "M3.lean", "Renamed.lean"])
        self.assertIn(" 0 TauCeti new source contents", self.assert_agrees(modules=["M0", "Renamed"], cache=cache)[1])

    def test_sha256_repository(self):
        shutil.rmtree(self.repo / ".git")
        self.git("init", "-q", "--object-format=sha256")
        self.commit(Types=self.TYPE.format("T0"), Use=self.USE.format("T0"))
        self.assertEqual(len(self.base), 64)
        self.assertNotIn("checking every file", self.assert_agrees()[1])
        (self.source / "Types.lean").unlink()
        self.assertIn("alters which namespaces", self.assert_agrees()[1])

    def test_sources_are_parsed_in_bounded_batches(self):
        """Texts are handed over as they are read, whether the base has them or not."""
        self.commit(**{f"M{i:02}": self.TYPE.format("T0") + f"-- {i}\n" for i in range(12)})
        for i in range(6):
            (self.source / f"M{i:02}.lean").write_text(self.TYPE.format("T0") + f"-- new {i}\n")
        events = []
        parallel, read_bytes = lint._parallel, pathlib.Path.read_bytes

        def recorded_parse(function, chunks):
            events.append(f"parse {sum(map(len, chunks))}")
            return parallel(function, chunks)

        def recorded_read(path):
            events.append("read")
            return read_bytes(path)
        with patch.object(lint, "BATCH_BYTES", 1), patch.object(lint, "_parallel", recorded_parse), \
                patch.object(pathlib.Path, "read_bytes", recorded_read):
            blobs = lint.git_lean_blobs(self.repo, "TauCeti")
            owned, base = lint.ownership_against_git(sorted(self.source.glob("*.lean")), self.repo, blobs)
        self.assertEqual((owned, base), ({("TauCeti", "T0")}, {("TauCeti", "T0")}))
        # The new files are only read, each shared one is parsed before the next is read, and then
        # come the new files and the six from Git.
        self.assertEqual(events, ["read"] * 6 + ["read", "parse 1"] * 6 + ["parse 1"] * 12)

    def test_linked_worktree_and_nested_library_root(self):
        self.commit(Types=self.TYPE.format("T0"), Use=self.USE.format("T0"))
        worktree = self.root / "linked"
        self.git("worktree", "add", "-q", "--detach", str(worktree))
        self.assertTrue((worktree / ".git").is_file())
        (worktree / "TauCeti/Types.lean").unlink()
        code, output = self.against_git(repo=worktree, source=worktree / "TauCeti")
        self.assertEqual((code, "checking every file" in output), (1, True))
        deep = self.source / "Deep/Library"
        deep.mkdir(parents=True)
        (deep / "Types.lean").write_text(self.TYPE.format("T1"))
        self.commit()
        self.assertNotIn("checking every file", self.against_git(source=deep)[1])
        (deep / "Types.lean").write_text("module\n")
        self.assertIn("alters which namespaces", self.against_git(source=deep)[1])

    def test_missing_objects_and_wrong_options_never_pass(self):
        self.commit(Types=self.TYPE.format("T0"), Use=self.USE.format("T0"))
        (self.source / "Types.lean").write_text("module\n")
        blob = self.git("rev-parse", "HEAD:TauCeti/Types.lean")
        (self.repo / ".git/objects" / blob[:2] / blob[2:]).unlink()
        with contextlib.redirect_stderr(io.StringIO()):
            code, output = self.against_git()
            self.assertEqual((code, "checking every file" in output), (1, True))
            self.assertEqual(self.lint("--base-source-git", str(self.repo))[0], 2)  # as CI runs it
            self.base = "0" * 40
            self.assertEqual(self.against_git()[0], 2)
            for wrong in (["--base-source-commit", "a" * 40],
                          ["--base-source-git", str(self.repo), "--base-source-commit", "--help"],
                          ["--base-source-git", str(self.repo), "--base-source-commit=-r"]):
                with self.subTest(wrong), self.assertRaises(SystemExit) as stop:
                    self.lint(*wrong)
                self.assertEqual(stop.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
