# Local lint advisories

`local_lint.py` runs some checks that report without failing. They exist to let a project see a
new check's findings before it records a baseline and makes the check binding.

## `eqSidesType`

For every theorem in the changed modules whose conclusion is an equation `a = b`, the checker
(`LocalLint.lean`, `eqSidesTypeMismatch`) compares the types of `a` and `b` with the type the
equation is stated in, at transparency `instances`: instances and reducible definitions are
unfolded, ordinary definitions are not.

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

Scope and limits:

* only the two sides of a top-level equation in a theorem are compared; arguments of other
  functions, hypotheses, and `↔` statements are not examined;
* private and automatically generated declarations are skipped.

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
