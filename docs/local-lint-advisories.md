# Local lint advisories

`local_lint.py` runs some checks that report without failing. They exist to let a project see a
new check's findings before it records a baseline and makes the check binding.

## `eqSidesType`

For every theorem in the changed modules whose conclusion is an equation `a = b`, the checker
(`LocalLint.lean`, `eqSidesTypeMismatch`) compares the types of `a` and `b` with the type the
equation is stated in, at transparency `implicit`: reducible, instance and `[implicit_reducible]`
definitions are unfolded, ordinary definitions are not. `implicit` is the transparency at which
`simp` and `rw` compare implicit and instance-implicit arguments, which is where the types of the
rewritten terms appear, so a difference it resolves (`(f ∘ g) x` against `f (g x)`, `id x`
against `x`) cannot leave a term of the wrong type.

Lean accepts an equation whose sides have types that agree only after unfolding a definition,
because elaboration unifies at default transparency. Such a lemma is a hazard: after rewriting
with it the goal contains a term whose type is not, to `simp`, `rw` and instance search, the type
expected at that position. The standard example is a normed space `F` against its type synonym
`TangentSpace 𝓘(𝕜, F) y`, which carries its own instances:

```lean
theorem mvfderiv_apply_eq_mfderiv_apply (f : M → F) (x : M) (v : TangentSpace I x) :
    mvfderiv I f x v = mfderiv I 𝓘(𝕜, F) f x v
```

The left side has type `F`, the right side `TangentSpace 𝓘(𝕜, F) (f x)`. The repair is to state
the identification, here `NormedSpace.fromTangentSpace (f x) (mfderiv I 𝓘(𝕜, F) f x v)`.

### What is not reported

A mismatch is not reported when it disappears once projections of structure instances are
reduced in both types (`agreeUpToProjections`, then `reduceProjections`):

* a projection of a structure (not a class) whose argument unfolds, at default transparency, to a
  constructor application: `(mk a b).2` becomes `b`, and `F.obj X`, for a definition `F` whose
  body is a structure instance, becomes that instance's `obj` field applied to `X`;
* a class projection applied to an instance, as transparency `instances` already reduces it
  (`⇑f` for a bundled map);
* reducible and `[implicit_reducible]` definitions, which may hide such a projection
  (Mathlib's `TopPair.fst P` is `P.right`).

No other definition is unfolded, so the hazard above stays reported: a type synonym against its
body (`TangentSpace I x` against `E`, `HomotopyGroup N X x` against the quotient it is defined as,
`Matrix m n α` against `m → n → α`), the product of tangent spaces against the tangent space of
the product, and tangent spaces or objects at points that agree only after unfolding an ordinary
definition.

Why: in the survey that motivated this, most findings were of this kind. `TopPair.ofSubsetMap_fst`
is stated in `TopPair.fst ⟶ TopPair.fst`, between the ambient spaces of two pairs built by
`TopPair.ofSubset`, and its right side has type `X ⟶ Y`; `↑(((normalizedCubicalChainComplex R).obj X).X n)` stands against the module
`NormalizedCubicalChain X R n` it is defined as. These are the statements `@[simps]` generates, and
`dsimp` and `simp` rewrite the projection to the field, so both forms have the same simp-normal
form. The exclusion is a judgement: the projection of a bundled object can still carry instances
that agree with those of the field only after unfolding (the carrier of a `ModuleCat` object built
by a definition), and such statements are no longer reported.

The reduction gets a twentieth of the declaration's heartbeat budget; a mismatch it has not
explained by then is reported. A declaration whose whole check exhausts its budget is skipped.

Scope and limits:

* only the two sides of a top-level equation in a theorem are compared; arguments of other
  functions, hypotheses, and `↔` statements are not examined;
* private and automatically generated declarations are skipped.

### Checking the check

`tests/test_local_lint.py` (`NativeLint`, run when `TAUCETI_LOCAL_LINT_FIXTURE` names a Lake
project with Batteries built) builds a module `Fixture.EqSides` with a type synonym `Syn` carrying
its own `Add` instance and a definition `mkPair` whose body is a structure instance, and checks that
exactly `syn_eq` (`Syn Nat` against `Nat`) and `pair_syn` (`(mkPair (Syn Nat) Bool).fst` against
`Nat`) are reported, while `pair_fst` and `pair_first` (the projection, also behind an
abbreviation) are not.

## Making an advisory binding

By default a finding prints as `advisory: eqSidesType <declaration>: <detail>` and the lint still
passes. Setting `TAUCETI_LOCAL_LINT_ENFORCE=eqSidesType` (a space-separated list of check names)
turns its findings into ordinary findings: each `eqSidesType <declaration>` pair must then be in
the project's `scripts/lint-baseline.txt`, or the lint fails. An advisory whose pair is already in
the baseline is not printed.

Before a project enforces the check it needs baseline entries for its existing findings. This
check is not part of the full-library environment lint (`lint-env.sh`), whose linter sets are
fixed, so `lint-env.sh --update` does not produce those entries; collect them by running
`local_lint.py` over every module.

Known gap: `lint-env.sh` compares the baseline with its own linters only. It would report
`eqSidesType` entries as no longer violating (a non-failing ratchet reminder), and
`lint-env.sh --update` would remove them. Enforcing this check therefore also needs `lint-env.sh`
to leave entries of advisory checks alone, or the entries to live in a separate file.
