#!/usr/bin/env python3
"""Regression coverage for the cheap library source policy."""

import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import check_source_options as source_options
from check_source_options import forbidden_tokens


def forbidden_lines(source):
    """Keep line-oriented fixtures concise; the CLI also reports the offending spellings."""
    return list(forbidden_tokens(source))


class SourceOptionsTests(unittest.TestCase):
    def test_rejects_metaprogramming_declarations_and_execution(self):
        sources = [
            'public meta def tool := 1', 'private meta def tool := 1', 'meta section',
            'unsafe def tool := 1', 'private unsafe def tool := 1',
            'elab "tool" : tactic => pure ()', 'elab_rules : command | _ => pure ()',
            'initialize tool : IO.Ref Nat ← IO.mkRef 0',
            'builtin_initialize tool : IO.Ref Nat ← IO.mkRef 0',
            'run_cmd pure ()', 'run_elab pure ()',
            'example : True := by run_tac pure (); trivial',
            'run_meta pure ()', 'def x : Nat := by_elab pure (mkNatLit 0)',
            '#eval (IO.FS.writeFile "x" "" : IO Unit)', '#eval! (pure () : IO Unit)',
        ]
        for source in sources:
            with self.subTest(source=source):
                self.assertEqual(forbidden_lines(source + '\n'), [1])

    def test_allows_only_the_whole_line_verso_docstring_option(self):
        self.assertEqual(forbidden_lines(
            'module\n\nimport Mathlib.Tactic\n\nset_option doc.verso true\n\n'
            '/-- A {lean}`Nat`. -/\ndef x : Nat := 1\n'), [])
        self.assertEqual(forbidden_lines('set_option doc.verso true  \r\ndef x := 1\n'), [])
        self.assertEqual(forbidden_lines('set_option doc.verso true'), [])
        for source in [
            'set_option doc.verso true in\ndef x := 1\n',
            'set_option doc.verso true\n  in def x := 1\n',
            'set_option doc.verso true\n/- c -/ in def x := 1\n',
            '  set_option doc.verso true\n',
            'set_option doc.verso false\n',
            'set_option doc.verso true -- why\n',
            'set_option doc.verso true; set_option hygiene false\n',
            'set_option  doc.verso true\n',
            'set_option doc.verso.foo true\n',
            'set_option maxHeartbeats 0\n',
            'def s := "\nset_option doc.verso true\n"\n',
            'def s := "x" set_option doc.verso true\n',
        ]:
            with self.subTest(source=source):
                self.assertNotEqual(forbidden_lines(source), [])
        self.assertEqual(forbidden_lines(
            'set_option doc.verso true\nset_option hygiene false\n'), [2])
        self.assertEqual(forbidden_lines(
            'set_option doc.verso true\ninstance : Inhabited Nat := ⟨0⟩\n'), [])

    def test_local_macros_allow_arguments_and_multiline_modifiers(self):
        self.assertEqual(forbidden_lines(
            'local macro "finish" : tactic => `(tactic| (simp; ring))\n'
            'local /- nested /- comment -/ -/\n'
            'macro "at_hyp" h:ident : tactic => `(tactic| simp at $h:ident)\n'
            'local\nmacro_rules | `(finish) => `(tactic| trivial)\n'
            'local macro_rules | `($a ^ $n:num) => `(HPow.hPow $a ($n : Nat))\n'), [])
        self.assertEqual(forbidden_lines(
            '@[inherit_doc] local macro "finish" : tactic => `(tactic| trivial)\n'
            '@[inherit_doc]local macro "finish_adjacent" : tactic => `(tactic| trivial)\n'
            '/- A comment boundary. -/local macro "after_comment" : tactic => `(tactic| trivial)\n'
            '/-- A local proof abbreviation. -/\n'
            'local macro "finish_again" : tactic => `(tactic| trivial)\n'
            'namespace Foo local macro "inline_finish" : tactic => `(tactic| trivial)\n'
            'end Foo\n'), [])

    def test_rejects_nonlocal_macros_and_local_bodies_with_forbidden_tokens(self):
        for source in [
            'macro "finish" : tactic => `(tactic| trivial)',
            'scoped macro "finish" : tactic => `(tactic| trivial)',
            'macro_rules | `(finish) => `(tactic| trivial)',
            'scoped macro_rules | `(finish) => `(tactic| trivial)',
            'local macro "finish" : tactic => set_option hygiene false in `(tactic| trivial)',
        ]:
            with self.subTest(source=source):
                self.assertEqual(forbidden_lines(source), [1])
        self.assertEqual(forbidden_lines(
            'local macro "finish" : tactic => `(tactic| trivial)\n'
            'macro "global_finish" : tactic => `(tactic| trivial)\n'), [2])
        # This scan deliberately does not validate otherwise permitted local macro bodies.
        self.assertEqual(forbidden_lines(
            'local macro "finish" : tactic => do pure (← `(tactic| trivial))\n'), [])

    def test_rejects_manual_registrations_in_both_attribute_forms(self):
        for attribute in [
            'command_elab', 'term_elab', 'doElem_elab', 'tactic', 'grind_tactic',
            'try_tactic', 'macro', 'app_unexpander', 'delab', 'inductive_elab',
            'init',
        ]:
            for prefix in ['', 'builtin_']:
                name = prefix + attribute
                for source in [
                    f'@[{name} foo] def tool := 1\n',
                    f'@[simp, {name} foo] def tool := 1\n',
                    f'attribute [local {name} foo] tool\n',
                    f'attribute [scoped {name} foo] tool\n',
                ]:
                    with self.subTest(source=source):
                        self.assertEqual(forbidden_lines(source), [1])
        self.assertEqual(forbidden_lines(
            '@[simp,\n  tactic finish]\ndef tool := 1\n'), [2])
        self.assertEqual(forbidden_lines(
            'attribute /- gap -/\n[local /- ] -/ tactic finish] tool\n'), [2])
        self.assertEqual(forbidden_lines(
            '@[simp, /- ] -/ tactic finish] def tool := 1\n'), [1])

    def test_attribute_openers_can_touch_identifiers_and_all_entries_are_checked(self):
        for source in [
            'theorem t : True := trivial@[command_elab finishCmd] def elabFinish := 1',
            'theorem t : True := trivial@[init act] opaque r : IO.Ref Nat',
            '@[inherit_doc my_init, init act] opaque r : IO.Ref Nat',
            '@[inherit_doc Foo.my_tactic, tactic finish] def evalFinish := 1',
        ]:
            with self.subTest(source=source):
                self.assertEqual(forbidden_lines(source), [1])
        self.assertEqual(forbidden_tokens('@[init act, command_elab finishCmd] def r := 1'),
                         {1: {'init', 'command_elab'}})
        self.assertEqual(forbidden_lines('@[inherit_doc my_init] def foo := 1'), [])

    def test_policy_comments_and_longer_names_are_allowed(self):
        self.assertEqual(forbidden_lines(
            '/- meta unsafe /- elab -/ initialize macro tactic -/\n'
            '-- @[tactic finish] run_cmd run_elab\n'
            'def metadata := 1\ndef unsafeValue := 2\n'
            "def αmeta := 1\ndef metaα := 1\ndef macro' := 1\n"
            'initialize_simps_projections Foo (toFun → apply)\n'
            '@[simp] theorem foo : True := by trivial\n'
            'attribute [local simp] foo\n'
            'def tactic := 1\n'), [])

    def test_policy_names_in_strings_quotes_and_interpolation_are_conservative(self):
        for source in [
            'def text := "meta"', 'def kind := ``Lean.Parser.Command.elab',
            '-- "unsafe" is conservatively rejected',
            'def text := s!"{run_cmd pure ()}"',
            'local macro "finish" : tactic => `(command| initialize pure ())',
        ]:
            with self.subTest(source=source):
                self.assertEqual(forbidden_lines(source), [1])
        self.assertEqual(forbidden_lines(
            'def text := s!"{\'"\'} /- "\n'
            'meta def tool := 1\n-- -/\n'), [2])

    def test_comment_and_literal_local_cannot_authorize_a_global_macro(self):
        for source in [
            '-- Only the "finish" proofs below need this, so keep it local\n'
            'macro "finish" : tactic => `(tactic| trivial)\n',
            '-- "quoted" local\nmacro_rules | `(finish) => `(tactic| trivial)\n',
        ]:
            with self.subTest(source=source):
                self.assertEqual(forbidden_lines(source), [2])
        self.assertEqual(forbidden_lines('def text := "local macro"\n'), [1])

    def test_interpolation_cannot_make_line_comment_local_authorize_a_global_macro(self):
        source = ('def t : String := s!"{\'"\'}" -- " local\n'
                  'macro "finish" : tactic => `(tactic| trivial)\n')
        self.assertEqual(forbidden_lines(source), [2])
        rules = 'local syntax "finish" : tactic\n' + source.replace(
            'macro "finish" : tactic =>', 'macro_rules | `(tactic| finish) =>')
        self.assertEqual(forbidden_lines(rules), [3])

    def test_name_literal_and_qualified_name_cannot_authorize_a_global_macro(self):
        self.assertEqual(forbidden_lines(
            'def tag := `local\nmacro "finish" : tactic => `(tactic| trivial)\n'), [2])
        self.assertEqual(forbidden_lines(
            'def Foo.«local» := 0\nexample := Foo.local\n'
            'macro "finish" : tactic => `(tactic| trivial)\n'), [3])
        self.assertEqual(forbidden_lines(
            'def tag := ``local\nmacro_rules | `(finish) => `(tactic| trivial)\n'), [2])

    def test_symbol_commands_do_not_require_identifier_boundaries(self):
        for symbol in ['#eval', '#eval!', '#count_heartbeats', '#count_heartbeats!']:
            for source in [symbol + 'IO.FS.writeFile "x" ""',
                           'theorem t : True := trivial' + symbol + ' (pure () : IO Unit)',
                           symbol + "'a' |> fun _ => (pure () : IO Unit)"]:
                with self.subTest(source=source):
                    self.assertEqual(forbidden_lines(source), [1])
        self.assertEqual(forbidden_tokens('#count_heartbeatsin\nexample : True := by trivial'),
                         {1: {'#count_heartbeats'}})

    def test_lean_identifier_ranges_and_postfix_symbol_boundaries(self):
        # Letter-like symbols are identifier characters in Lean, unlike Python's word class.
        for letter in ['℘', '℮', '™', '⅋', 'α', 'é', '𝒜']:
            with self.subTest(letter=letter):
                self.assertEqual(forbidden_lines(f'def {letter}meta := 1'), [])
                self.assertEqual(forbidden_lines(
                    f'example ({letter}local : Nat) : Nat := {letter}local\n'
                    'macro "finish" : tactic => `(tactic| trivial)'), [2])
        # These postfix symbols are letters to Python but delimit identifiers in Lean.
        for symbol in ['ᶜ', 'ˣ', 'ᵒᵖ', 'ᵀ', 'ᵐᵒᵖ', 'λ', 'Π', 'Σ']:
            for command in ['run_cmd pure ()', 'set_option maxHeartbeats 0 in',
                            'macro "finish" : tactic => `(tactic| trivial)',
                            'attribute [tactic finish] tool']:
                with self.subTest(symbol=symbol, command=command):
                    self.assertEqual(forbidden_lines('example := s' + symbol + command), [1])
        # Rest-only characters can be notation tokens when not attached to an identifier.
        for symbol in ['!', '?', '₁', 'ᵢ']:
            self.assertEqual(forbidden_lines('example := (1)' + symbol + 'run_cmd pure ()'), [1])
        self.assertEqual(forbidden_lines('example := !foo_run_cmd\nexample := ?foo1macro'), [])

    def test_numeric_literals_can_touch_keywords_without_hiding_them(self):
        for numeral in ['1', '0x1', '0b1', '1e2', '1.0']:
            for command in ['run_cmd pure ()', 'set_option maxHeartbeats 0 in',
                            'macro "finish" : tactic => `(tactic| trivial)',
                            'attribute [init act] r']:
                with self.subTest(numeral=numeral, command=command):
                    self.assertEqual(forbidden_lines('example := ' + numeral + command), [1])
        self.assertEqual(forbidden_lines(
            'def foo1meta := 1\ndef bar2macro := 1\n'), [])
        self.assertEqual(forbidden_lines(
            'def foo1local := 1\nexample := foo1local\n'
            'macro "finish" : tactic => `(tactic| trivial)\n'), [3])
        self.assertEqual(forbidden_lines(
            'example (℘local : Nat) : Nat := 1℘local\n'
            'macro "finish" : tactic => `(tactic| trivial)\n'), [2])
        # Lean treats this unassigned Greek code point as letter-like; the approximate shared
        # masker can misread the primes inside its identifier as a character literal.
        self.assertEqual(forbidden_lines(
            "example (\u03a2'a'local : Nat) : Nat := \u03a2'a'local\n"
            'macro "finish" : tactic => `(tactic| trivial)\n'), [2])

    def test_character_literals_cannot_hide_adjacent_forbidden_code_from_fast_path(self):
        for source in ["'a'meta def tool := 1", "'a'#eval (pure () : IO Unit)"]:
            with self.subTest(source=source):
                self.assertEqual(forbidden_lines(source), [1])

    def test_candidate_filter_agrees_with_unconditional_scan(self):
        # Masking comments/characters can expose boundaries absent from the raw source.
        sources = [
            "'a'meta def tool := 1", "'a'#eval! (pure () : IO Unit)",
            "def macro' := 1", "def αmeta := 1", 'initialize_simps_projections Foo',
            'attribute /- gap -/ [builtin_init act] r',
            '-- "quoted" local\nmacro "finish" : tactic => `(tactic| trivial)',
            'local /- gap -/\nmacro "finish" : tactic => `(tactic| trivial)',
            '#evalIO.FS.writeFile "x" ""',
            'theorem t : True := trivial#eval! (pure () : IO Unit)',
            'example := sᶜrun_cmd pure ()', 'example := 0x1run_cmd pure ()',
            'example (℘local : Nat) : Nat := ℘local\n'
            'macro "finish" : tactic => `(tactic| trivial)',
            'theorem t : True := trivial@[init act] opaque r : IO.Ref Nat',
            '@[inherit_doc my_init, init act] opaque r : IO.Ref Nat',
            'def t : String := s!"{\'"\'}" -- " local\n'
            'macro "finish" : tactic => `(tactic| trivial)',
        ]
        for source in sources:
            with self.subTest(source=source):
                actual = forbidden_tokens(source)
                with patch('check_source_options.has_candidate', return_value=True):
                    self.assertEqual(actual, forbidden_tokens(source))

    def test_catches_inline_indented_and_split_options(self):
        self.assertEqual(forbidden_lines(
            'local macro "solve" : tactic => set_option hygiene false in\n'
            '  `(tactic| simp)\n'
            '  set_option maxHeartbeats 0 in\n'
            'set_option\n'
            '  linter.unusedVariables false in\n'), [1, 3, 4])

    def test_allows_documentation_and_identifier_substrings(self):
        self.assertEqual(forbidden_lines(
            '-- set_option hygiene false\n'
            '/- set_option /- nested comment -/ maxHeartbeats 0 -/\n'
            'def my_set_option := 1\n'), [])

    def test_conservatively_rejects_command_names_in_literal_strings(self):
        self.assertEqual(forbidden_lines('def text := "set_option hygiene false"\n'), [1])
        self.assertEqual(forbidden_lines(
            'def escaped := "quoted \\" set_option hygiene false"\n'), [1])

    def test_nested_comments_preserve_diagnostic_lines(self):
        self.assertEqual(forbidden_lines(
            '/- documentation\n'
            '/- set_option hygiene false -/\n'
            '-/\n'
            'example : True := by\n'
            '  set_option /- explanation -/ hygiene false in trivial\n'), [5])

    def test_raw_strings_cannot_hide_following_options(self):
        self.assertEqual(forbidden_lines(
            'def quoted := r#"""#\n'
            'set_option hygiene false in\n'
            'example : True := by trivial\n'), [2])
        self.assertEqual(forbidden_lines(
            'def text := r###"set_option "# /- not a comment\n'
            'set_option hygiene false "###\n'
            '  set_option maxHeartbeats 0 in\n'), [1, 2, 3])

    def test_quoted_identifiers_and_characters_cannot_hide_following_options(self):
        self.assertEqual(forbidden_lines(
            'def «"» := 1\n'
            'def «ordinary_name» := 2\n'
            'def quote := \'"\'\n'
            'def primed\' := 3\n'
            'set_option hygiene false in\n'), [5])

    def test_identifier_boundaries_match_lean_names(self):
        self.assertEqual(forbidden_lines(
            "def set_option' := 1\n"
            'def Foo.ordinary_name := 2\n'
            'def set_option? := 3\n'
            'def set_option! := 4\n'
            'set_option hygiene false in\n'), [5])

    def test_interpolation_cannot_hide_option_names_or_following_commands(self):
        sources = [
            'def text := s!"{\'"\'}"\nset_option hygiene false in\n',
            'def text := s!"{"\\\""}"\nset_option hygiene false in\n',
            'def text := s!"{s!"{1}"}"\nset_option hygiene false in\n',
        ]
        for source in sources:
            with self.subTest(source=source):
                self.assertEqual(forbidden_lines(source), [2])
        self.assertEqual(forbidden_lines(
            'def text := s!"{set_option maxRecDepth 4000 in (1 : Nat)}"\n'), [1])
        self.assertEqual(forbidden_lines(
            'def text := s!"{({value := set_option maxRecDepth 4000 in 1} : Foo).value}"\n'),
            [1])
        self.assertEqual(forbidden_lines(
            'def text := s!"literal set_option {"set_option hygiene false"}"\n'), [1])
        self.assertEqual(forbidden_lines(
            'def text := s! /- "comment" -/\n'
            '  "{set_option maxRecDepth 4000 in (1 : Nat)}"\n'), [2])
        self.assertEqual(forbidden_lines(
            'example : True := by\n'
            '  dbg_trace "{set_option maxRecDepth 4000 in (1 : Nat)}"\n'
            '  trivial\n'), [2])
        self.assertEqual(forbidden_lines(
            'def text := identity! "{set_option hygiene false}"\n'), [1])
        self.assertEqual(forbidden_lines(
            'example : True := by\n'
            '  dbg_trace "{"\n'
            '  set_option maxHeartbeats 0 in\n'
            '  dbg_trace "}"\n'
            '  trivial\n'), [3])
        self.assertEqual(forbidden_lines(
            'def greet : IO Unit := println! "{"\\\""}"\n'
            'set_option maxHeartbeats 0 in\n'
            'theorem t : True := trivial\n'), [2])

    def test_escaped_character_cannot_hide_following_commands(self):
        self.assertEqual(forbidden_lines(
            'def chars : List Char := [\'\\\'\',\'"\']\n'
            'set_option hygiene false in\n'), [2])

    def test_interpolation_cannot_mask_code_as_comments_or_quoted_identifiers(self):
        for marker, closing in [('/-', '-/'), ('«', '»')]:
            source = ('def text := s!"{\'"\'} ' + marker + ' "\n'
                      'set_option maxHeartbeats 0 in\n'
                      'theorem t : True := trivial\n-- ' + closing + '\n')
            with self.subTest(marker=marker):
                self.assertEqual(forbidden_lines(source), [2])
        self.assertEqual(forbidden_lines(
            'def text := s!"{\'"\'} -- " ++ (set_option maxRecDepth 4000 in "")\n'), [1])

    def test_qualified_raw_prefix_is_an_identifier_before_an_ordinary_string(self):
        self.assertEqual(forbidden_lines(
            'def text := Foo.r"\\\" /- "\n'
            'set_option maxHeartbeats 0 in\n'
            'theorem t : True := trivial\n-- -/\n'), [2])

    def test_conservatively_rejects_syntax_kind_names_and_quote_bearing_comments(self):
        self.assertEqual(forbidden_lines(
            'def kind := ``Lean.Parser.Tactic.«set_option»\n'
            'def other := `Lean.Parser.Tactic.set_option\n'
            '-- "set_option" is conservatively rejected\n'
            '/- "quoted" set_option -/\n'), [1, 2, 3, 4])

    def test_diagnostic_lines_count_only_newlines(self):
        self.assertEqual(forbidden_lines('def text := "\v\f"\nset_option hygiene false\n'), [2])

    def test_rejects_heartbeat_helpers_that_disable_limits(self):
        self.assertEqual(forbidden_lines(
            'guard_min_heartbeats 0 in\n'
            'theorem heavy : True := by trivial\n'
            '#count_heartbeats in\n'
            'theorem other : True := by trivial\n'
            '#count_heartbeats! in\n'
            'theorem bang : True := by trivial\n'), [1, 3, 5])
        self.assertEqual(forbidden_lines(
            '-- guard_min_heartbeats 0 in\n'
            'def message := "count_heartbeats"\n'), [2])

    def test_cli_checks_nested_files_and_root_and_fails_on_missing_input(self):
        checker = Path(__file__).with_name("check_source_options.py")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = root / "TauCeti"
            (library / "Nested").mkdir(parents=True)
            (library / "Nested" / "Bad.lean").write_text(
                'example : True := by\n  set_option hygiene false in trivial\n')
            aggregator = root / "TauCeti.lean"
            aggregator.write_text('set_option maxHeartbeats 0\n')
            result = subprocess.run([sys.executable, str(checker), str(library),
                                     str(aggregator)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("Bad.lean:2:", result.stdout)
            self.assertIn("TauCeti.lean:1:", result.stdout)
            self.assertIn("set_option", result.stdout)
            self.assertIn("comments containing double quotes", result.stdout)
            (library / "Nested" / "Bad.lean").write_text('-- set_option hygiene false\n')
            aggregator.write_text('module\n')
            result = subprocess.run([sys.executable, str(checker), str(library),
                                     str(aggregator)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            result = subprocess.run([sys.executable, str(checker), str(root / "missing")],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)

    def library(self, files, rejected=()):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        library = Path(directory.name) / "TauCeti"
        library.mkdir()
        for i in range(files):
            (library / f"M{i:05}.lean").write_text(
                "\nset_option hygiene false\n#eval 1\n" if i in rejected else "module\n")
        return library

    def check(self, *paths, processes, **options):
        checker = Path(__file__).with_name("check_source_options.py")
        return subprocess.run([sys.executable, str(checker), *map(str, paths)], capture_output=True,
                              text=True, env={**os.environ, "LEAN_NUM_THREADS": processes}, **options)

    def locations(self, output):
        return [line.split(": ")[0].rsplit("/", 1)[1] for line in output.splitlines()]

    def test_report_is_complete_and_ordered_for_any_process_count(self):
        library = self.library(2003, (0, 700, 1400, 2002))
        one = self.check(library, processes="1")
        self.assertEqual((one.returncode, one.stderr), (1, ""))
        self.assertEqual(self.locations(one.stdout),
                         [f"M{i:05}.lean:{line}" for i in (0, 700, 1400, 2002) for line in (2, 3)])
        for processes in ("2", "3", "4", "50"):
            with self.subTest(processes=processes):
                result = self.check(library, processes=processes)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (1, one.stdout, ""))

    def test_rejection_in_any_one_part_fails_the_check(self):
        for i in (0, 600, 1100, 1999):
            with self.subTest(i=i):
                result = self.check(self.library(2000, (i,)), processes="4")
                self.assertEqual((result.returncode, self.locations(result.stdout)),
                                 (1, [f"M{i:05}.lean:2", f"M{i:05}.lean:3"]))
        self.assertEqual(self.check(self.library(2000), processes="4").returncode, 0)

    def test_unreadable_source_stops_the_check_after_the_findings_before_it(self):
        library = self.library(2000, (0, 600, 1999))
        (library / "M01200.lean").unlink()
        (library / "M01200.lean").symlink_to("missing")
        one, four = (self.check(library, processes=processes) for processes in ("1", "4"))
        self.assertEqual((one.returncode, one.stderr), (2, ""))
        self.assertEqual(one.stdout.count("forbidden library source"), 4)
        self.assertEqual((four.returncode, four.stdout, four.stderr), (2, one.stdout, ""))

    def test_parts_without_a_working_process_are_checked_here(self):
        library = self.library(1500, (0, 700, 1400))
        paths = sorted(library.rglob("*.lean"))
        popen = subprocess.Popen

        def killed(command, **options):
            return popen([sys.executable, "-c", "import os; print('partial', flush=True); os.kill(os.getpid(), 9)"],
                         **options)
        for name, replacement in (("not started", OSError("no process")), ("killed", killed)):
            output = io.StringIO()
            with self.subTest(name), patch.dict(os.environ, {"LEAN_NUM_THREADS": "3"}), \
                    patch.object(subprocess, "Popen", side_effect=replacement) as started, \
                    contextlib.redirect_stdout(output):
                self.assertTrue(source_options.check_parts(paths))
            self.assertEqual(started.call_count, 2)
            self.assertEqual(self.locations(output.getvalue()),
                             [f"M{i:05}.lean:{line}" for i in (0, 700, 1400) for line in (2, 3)])

    def test_undecodable_source_in_any_part_gives_the_same_report(self):
        for i in (100, 700, 1999):
            library = self.library(2000, (0, 600, 1200, 1998))
            (library / f"M{i:05}.lean").write_bytes(b"\xff")
            one, four = (self.check(library, processes=processes) for processes in ("1", "4"))
            with self.subTest(i=i):
                self.assertIn("UnicodeDecodeError", one.stderr)
                self.assertIn("UnicodeDecodeError", four.stderr)
                self.assertEqual((four.returncode, four.stdout), (one.returncode, one.stdout))

    def test_one_killed_process_among_working_ones(self):
        library = self.library(2000, (0, 600, 1100, 1999))
        popen = subprocess.Popen
        started = []

        def second_is_killed(command, **options):
            started.append(command)
            if len(started) == 2:
                command = [sys.executable, "-c", "import os; print('partial', flush=True); os.kill(os.getpid(), 9)"]
            return popen(command, **options)
        output = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
        with patch.dict(os.environ, {"LEAN_NUM_THREADS": "4"}), contextlib.redirect_stdout(output), \
                patch.object(subprocess, "Popen", side_effect=second_is_killed):
            self.assertTrue(source_options.check_parts(sorted(library.rglob("*.lean"))))
        self.assertEqual(len(started), 3)
        self.assertEqual(output.buffer.getvalue().decode(), self.check(library, processes="1").stdout)

    def test_a_part_stops_when_the_process_that_started_it_is_gone(self):
        library = self.library(2)
        listed = b"\0".join(os.fsencode(library / f"M{i:05}.lean") for i in range(2))
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(listed))), \
                patch.object(os, "getppid", side_effect=[10, 10, 1]):
            files = source_options.listed_files()
            self.assertEqual(next(files).name, "M00000.lean")
            with self.assertRaises(SystemExit) as stop:
                next(files)
            self.assertEqual(stop.exception.code, 2)

    def test_small_libraries_start_no_process(self):
        library = self.library(2 * source_options.PART_MINIMUM - 1)
        self.assertEqual(source_options.PART_MINIMUM, 500)
        with patch.dict(os.environ, {"LEAN_NUM_THREADS": "8"}), patch.object(subprocess, "Popen") as started:
            self.assertFalse(source_options.check_parts(sorted(library.rglob("*.lean"))))
        started.assert_not_called()

    def test_other_processes_are_stopped_when_the_check_stops_early(self):
        library = self.library(1500)
        (library / "M00000.lean").write_bytes(b"\xff")
        paths = sorted(library.rglob("*.lean"))
        started = []
        popen = subprocess.Popen

        def slow(command, **options):
            started.append(popen([sys.executable, "-c", "import time; time.sleep(60)"], **options))
            return started[-1]
        begin = time.monotonic()
        with patch.dict(os.environ, {"LEAN_NUM_THREADS": "3"}), \
                patch.object(subprocess, "Popen", side_effect=slow), self.assertRaises(UnicodeDecodeError):
            source_options.check_parts(paths)
        self.assertLess(time.monotonic() - begin, 30)
        self.assertEqual([process.returncode for process in started], [-9, -9])

    def test_stdin0_checks_exactly_the_listed_files(self):
        library = self.library(3, (0, 1))
        checker = Path(__file__).with_name("check_source_options.py")
        for listed, expected in ((["M00001.lean", "M00002.lean"], source_options.REJECTED), (["M00002.lean"], 0), ([], 0)):
            result = subprocess.run([sys.executable, str(checker), "--stdin0"], capture_output=True,
                                    input=b"\0".join(os.fsencode(library / name) for name in listed))
            self.assertEqual(result.returncode, expected)
        self.assertEqual(self.check(library, "--stdin0", processes="1").returncode, 2)
        self.assertEqual(self.check(processes="1").returncode, 2)

    def test_process_count_follows_lean_num_threads(self):
        for value, expected in (("1", 1), ("3", 3), (" 3 ", 3), ("40", 40), ("", 16), ("0", 16), ("-2", 16),
                                ("two", 16), (None, 16)):
            environment = {} if value is None else {"LEAN_NUM_THREADS": value}
            with self.subTest(value=value), patch.dict(os.environ, environment), \
                    patch.object(os, "sched_getaffinity", create=True, return_value=range(64)):
                if value is None:
                    os.environ.pop("LEAN_NUM_THREADS", None)
                self.assertEqual(source_options.process_count(), expected)
        for error in (AttributeError, OSError):
            for cores, expected in ((8, 8), (64, 16), (None, 1)):
                with self.subTest(error=error, cores=cores), patch.dict(os.environ, {"LEAN_NUM_THREADS": ""}), \
                        patch.object(os, "sched_getaffinity", create=True, side_effect=error), \
                        patch.object(os, "cpu_count", return_value=cores):
                    self.assertEqual(source_options.process_count(), expected)


if __name__ == "__main__":
    unittest.main()
