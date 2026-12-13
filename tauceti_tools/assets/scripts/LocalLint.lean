import Batteries.Tactic.Lint

/-! Worker-local diagnostics. Import only the selected modules and check only declarations
originating in those modules, including docstrings and nolint entries. Full-library coverage
and calibration belong to CI. Compiled once per toolchain/dependency identity. -/

open Lean Core Meta Batteries.Tactic.Lint

structure Finding where
  linter : String
  declaration : String
  detail : String
  deriving ToJson

/-- Match docBlame's declaration kinds, with legacy/private imports for doc visibility. -/
def documentable (name : Name) : MetaM Bool := do
  if (← getEnv).isPrivateOrAutoDecl name then return false
  if ← isInstance name then return false
  if let .str p _ := name then
    if ← isInstance p then return false
  if let .str _ s := name then
    if s == "parenthesizer" || s == "formatter" || s == "delaborator" || s == "quot" then
      return false
  match ← getConstInfo name with
  | .axiomInfo .. | .opaqueInfo .. | .inductInfo .. => return true
  | .defnInfo info => return !((← isProjectionFn name) && (← isProp info.type))
  | _ => return false

/-- One reduction step of `agreeUpToProjections`, or `none` if `e` is not one of these redexes:
* a projection of a structure (not a class) whose argument unfolds, at default transparency, to a
  constructor application: `(mk a b).2` becomes `b`, and `F.obj X`, for a definition `F` whose
  body is a structure instance, becomes that instance's `obj` field applied to `X`. `@[simps]`
  lemmas and `dsimp` perform this reduction, so both forms have one simp-normal form;
* a class projection applied to an instance that reduces to a constructor at transparency
  `instances`, as `whnfI` does: `⇑f` for a bundled map is a projection of its structure;
* a `[reducible]` or `[implicit_reducible]` definition, which transparency `implicit` unfolds
  anyway and which may hide such a projection (Mathlib's `TopPair.fst P` is `P.right`).
Other definitions are never unfolded, so a type synonym such as `TangentSpace I x` stays. -/
def reduceProjectionStep? (e : Expr) : MetaM (Option Expr) := do
  if let .proj s i c := e then
    return ← if isClass (← getEnv) s then withReducibleAndInstances <| reduceProj? e
      else withDefault <| project? c i
  let .const f _ := e.getAppFn | return none
  if let some info ← getProjectionFnInfo? f then
    let args := e.getAppArgs
    if args.size ≤ info.numParams then return none
    if info.fromClass then return ← withReducibleAndInstances <| unfoldProjInst? e
    let some field ← withDefault <| project? args[info.numParams]! info.i | return none
    return some (mkAppN field args[info.numParams + 1:]).headBeta
  unless (← getReducibilityStatus f) matches .reducible | .implicitReducible do return none
  if ← isInstance f then return none
  return (← withTransparency .implicit <| unfoldDefinition? e).map (·.headBeta)

/-- Whether `t` and `u` are definitionally equal at transparency `implicit`, the transparency at
which `simp` and `rw` compare implicit arguments, types among them: reducible, instance and
`[implicit_reducible]` definitions unfold, other definitions do not. -/
def agreeImplicit (t u : Expr) : MetaM Bool :=
  withTransparency .implicit <| withNewMCtxDepth <| isDefEq t u

/-- Apply `reduceProjectionStep?` at the head of `e`, with `whnfCore` (beta, iota and projections
of constructor applications, no unfolding) in between, until neither applies. -/
partial def reduceHeadProjections (e : Expr) : MetaM Expr := do
  let e ← whnfCore e
  match ← reduceProjectionStep? e with
  | some r => reduceHeadProjections r
  | none => return e

/-- Whether `t` and `u` agree at transparency `implicit` once projections of structure instances
are reduced (`reduceProjectionStep?`). Arguments are compared first and a head is reduced only
where they disagree, so the reduction stays near the difference; reducing everything can unfold
whole chain complexes, at about a second a declaration. -/
partial def agreeUpToProjections (t u : Expr) : MetaM Bool := do
  if ← agreeImplicit t u then return true
  if ← congruent t u then return true
  let t' ← reduceHeadProjections t
  let u' ← reduceHeadProjections u
  if t' == t && u' == u then return false
  agreeUpToProjections t' u'
where
  /-- The same head and binder structure (up to eta), with arguments that agree up to
  projections. -/
  congruent (t u : Expr) : MetaM Bool := do
    match t.consumeMData, u.consumeMData with
    | .forallE n d b bi, .forallE _ d' b' _ | .lam n d b bi, .lam _ d' b' _ =>
      unless ← agreeUpToProjections d d' do return false
      withLocalDecl n bi d fun x => agreeUpToProjections (b.instantiate1 x) (b'.instantiate1 x)
    | .lam n d b bi, u => withLocalDecl n bi d fun x =>
      agreeUpToProjections (b.instantiate1 x) (mkApp u x)
    | t, .lam n d b bi => withLocalDecl n bi d fun x =>
      agreeUpToProjections (mkApp t x) (b.instantiate1 x)
    | t, u =>
      let as := t.getAppArgs
      let bs := u.getAppArgs
      if as.isEmpty || as.size != bs.size then return false
      unless ← agreeImplicit t.getAppFn u.getAppFn do return false
      for a in as, b in bs do
        unless ← agreeUpToProjections a b do return false
      return true

/-- Reduce every `reduceProjectionStep?` redex anywhere in `e`. This also settles the mismatches
that `agreeUpToProjections` misses because a projection must be reduced above the first
difference, and runs only where that cheaper comparison fails. -/
def reduceProjections (e : Expr) : MetaM Expr :=
  Meta.transform e (skipConstInApp := true) (post := fun e => do
    let e := e.headBeta
    match ← reduceProjectionStep? e with
    | some r => return .visit r
    | none => return .done e)

/-- For a theorem whose conclusion is an equation `a = b`, check that the types of `a` and `b`
both agree with the type of the equation at transparency `implicit` (`agreeImplicit`).
Elaboration accepts an equation whose sides have types that agree only after unfolding an
ordinary definition, such as a vector space and a type synonym for it carrying its own instances;
rewriting with such a lemma leaves a term of the wrong type in the goal.

A mismatch is not reported when it disappears once projections of structure instances are reduced
(`agreeUpToProjections`, then `reduceProjections`). Types that differ only by projections of
structure instances (`TopPair.fst ⟶ TopPair.fst` against `X ⟶ Y`,
`↑((F.obj X).X n)` against the module it is defined as, `Fin (A.whitneySum D).rank` against
`Fin (A.rank + D.rank)`) are what `@[simps]` produces, not a type synonym with instances of its
own. Returns a description of the mismatch, or `none` if the statement is fine or is not an
equation. -/
def eqSidesTypeMismatch (name : Name) : MetaM (Option String) := do
  let .thmInfo info ← getConstInfo name | return none
  if (← getEnv).isPrivateOrAutoDecl name then return none
  forallTelescope info.type fun _ body => do
    let some (α, lhs, rhs) := body.eq? | return none
    let agrees (e : Expr) : MetaM Bool := do
      let t ← inferType e
      if ← agreeImplicit t α then return true
      -- The reduction gets a twentieth of the heartbeat budget; a mismatch that it has not
      -- explained by then is reported.
      let reduced : MetaM Bool := do
        if ← agreeUpToProjections t α then return true
        agreeImplicit (← reduceProjections t) (← reduceProjections α)
      let budget (c : Core.Context) := { c with maxHeartbeats := c.maxHeartbeats / 20 }
      tryCatchRuntimeEx (withTheReader Core.Context budget <| withCurrHeartbeats reduced)
        fun _ => pure false
    let lhsOk ← agrees lhs
    let rhsOk ← agrees rhs
    if lhsOk && rhsOk then return none
    let side (ok : Bool) (label : String) (e : Expr) : MetaM String := do
      if ok then return ""
      return s!" the {label} side has type {← ppExpr (← inferType e)};"
    return some s!"the equation is stated in {← ppExpr α}, but{← side lhsOk "left" lhs}\
      {← side rhsOk "right" rhs} the types agree only after unfolding definitions"

unsafe def main (args : List String) : IO UInt32 := do
  let [modulesFile, markerFile, catalogFile] := args
    | IO.eprintln "usage: local-lint <modules-file> <marker-file> <linter-catalog>"; return 2
  let modules := (← IO.FS.lines modulesFile).filter (!·.isEmpty) |>.map String.toName
  if modules.isEmpty then
    IO.eprintln "local-lint: no modules requested"; return 2
  initSearchPath (← findSysroot)
  enableInitializersExecution
  let catalogs := (← IO.FS.lines catalogFile).filter (!·.isEmpty) |>.map String.toName
  let imports := modules ++ catalogs.filter (!modules.contains ·)
  let env ← importModules (imports.map ({ module := · })) {} (trustLevel := 1024)
    (loadExts := true)
  let ctx : Core.Context := { fileName := "local-lint", fileMap := default }
  let result ← Prod.fst <$> (CoreM.toIO · ctx { env }) do
    let idxs := modules.filterMap env.getModuleIdx?
    unless idxs.size == modules.size do throwError "requested lint module missing from environment"
    let decls := env.constants.fold (init := #[]) fun names name _ =>
      if (env.getModuleIdxFor? name).any idxs.contains then names.push name else names
    let mut findings : Array Finding := #[]
    let mut scanned := 0
    let mut documented := 0
    -- A stable imported Lean declaration calibrates doc visibility without importing any
    -- unrelated TauCeti module. Empty or theorem-only scopes need no documented declaration.
    unless (← findDocString? env `Lean.Expr).isSome do
      throwError "local-lint: imported docstrings unavailable (Lean.Expr calibration failed)"
    for name in decls do
      if ← MetaM.run' (documentable name) then
        scanned := scanned + 1
        if (← findDocString? env name).isSome then
          documented := documented + 1
        else
          findings := findings.push ⟨"docString", name.toString, "missing documentation string"⟩
    let mut nolints : Array (String × String) := #[]
    for idx in idxs do
      for (name, linters) in Batteries.Tactic.Lint.nolintAttr.ext.getModuleEntries env idx do
        for linter in linters do nolints := nolints.push (linter.toString, name.toString)
    let linters ← getChecks (slow := true) (runOnly := none) (runAlways := none)
    let linters := linters.filter (·.name != `docBlame)
    if linters.isEmpty then throwError "local-lint: no default environment linters registered"
    let results ← lintCore decls linters (inIO := true)
    for (linter, violations) in results do
      for (name, message) in violations do
        let detail ← (← addMessageContext message).toString
        findings := findings.push ⟨linter.name.toString, name.toString, detail⟩
    -- Advisory unless `local_lint.py` is told to enforce it: see `eqSidesTypeMismatch`. It runs
    -- after the linters so that its heartbeats cannot push them over their limit, and each
    -- declaration gets its own heartbeat budget; one that exhausts it is skipped.
    let mut advisories : Array Finding := #[]
    for name in decls do
      let check := withCurrHeartbeats (eqSidesTypeMismatch name)
      if let some detail ← MetaM.run' (tryCatchRuntimeEx check fun _ => pure none) then
        advisories := advisories.push ⟨"eqSidesType", name.toString, detail⟩
    return Json.mkObj [
      ("modules", toJson modules.size), ("declarations", toJson decls.size),
      ("doc_scanned", toJson scanned), ("documented", toJson documented),
      ("linters", toJson linters.size), ("nolints", toJson nolints),
      ("findings", toJson findings), ("advisories", toJson advisories)]
  IO.println s!"{(← IO.FS.readFile markerFile).trimAscii} {result.compress}"
  return 0
