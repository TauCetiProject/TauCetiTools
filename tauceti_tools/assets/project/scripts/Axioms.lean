import Lean

/-!
# Shared declaration-ownership and axiom audits

`lake exe axioms` and the workflow-pinned native `audit-driver` reject declarations owned
by two modules when at least one owner is in TauCeti, including compatible duplicate
user theorems. Ownership comes from each module's `constNames`, before the axiom scan
uses merged constants. Reserved auxiliaries with no explicit source declaration are exempt.

Every TauCeti declaration must depend only on `propext`, `Classical.choice`, and `Quot.sound`.
Every deferred reference in a TauCeti Verso docstring (a name declared later in its module, see
`DocReferences`) must resolve. Deferred `{forward_lean}` terms are checked by the environment lint
instead.
This catches `sorry`/`admit`, native-decision axioms, and custom axioms, including private
ones and dependencies reached through imports. Enumerating sources includes the empty
root and orphan modules. `--duplicates-only` isolates the ownership fixtures.

`ShadowAudit` emits per-owner inventory and results for the research harness
`scripts/shadow_audits.py` through the optional `--shadow-*` modes. Production workflows
do not use those modes; the default audit and its diagnostics are unchanged.

The separate canonical module-system audit is `scripts/ModuleSystem.lean`; workflows run
it after this driver to check each compiled artifact's `isModule` flag.
-/

open Lean

namespace AxiomAudit

/-- The library whose declarations are audited (the AI-owned mathematics). -/
def auditedRoot : Name := `TauCeti

/-- Axioms permitted anywhere in `TauCeti`. -/
def allowedAxioms : List Name := [``propext, ``Classical.choice, ``Quot.sound]

/-- Is `mod` the audited library root or one of its submodules? -/
def inAuditedLib (mod : Name) : Bool := mod == auditedRoot || auditedRoot.isPrefixOf mod

/-- The module name for a `.lean` source path, e.g. `TauCeti/Foo/Bar.lean ↦ TauCeti.Foo.Bar`. -/
def pathToModule (p : System.FilePath) : Name :=
  (p.withExtension "").components.foldl (fun n s => Name.mkStr n s) Name.anonymous

/-- Every `.lean` module under `dir`, recursively. -/
partial def collectLeanModules (dir : System.FilePath) : IO (Array Name) := do
  let mut acc := #[]
  for entry in (← dir.readDir) do
    if (← entry.path.isDir) then
      acc := acc ++ (← collectLeanModules entry.path)
    else if entry.path.extension == some "lean" then
      acc := acc.push (pathToModule entry.path)
  return acc

/-- Every module in the `TauCeti` library: the root `TauCeti` plus all `TauCeti/**/*.lean`.
Enumerating the source tree (rather than only importing the root) means every module is
audited regardless of the root, which is intentionally empty and imports nothing. -/
def auditedModules : IO (Array Name) :=
  return #[auditedRoot] ++ (← collectLeanModules (auditedRoot.toString : System.FilePath))

/-- Reader/State monad for the shared axiom-reachability pass: the `Environment` is read-only
and the `Std.HashMap Name Bool` memoizes, for every constant visited, whether it transitively depends on
an axiom outside `allowedAxioms`. The map is threaded across *all* candidates so the shared
`Mathlib`/`TauCeti` closure is walked once total, not re-walked per declaration. -/
abbrev AxiomCacheM := ReaderT Environment (StateM (Std.HashMap Name Bool))

/-- Does `c` transitively depend on an axiom outside `allowedAxioms`? Memoized in the shared
`Std.HashMap Name Bool`. Mirrors `Lean.collectAxioms`' traversal of each declaration's type and value, but
(a) shares one cache across every call — the stock `collectAxioms` rebuilds its state and redoes
per-call setup on each invocation, which is the ~77ms/decl that dominated the audit — and
(b) collapses the result to a single `Bool`, since the audit only needs "clean or not". A constant
is marked `false` before recursing so cycles terminate; axioms are leaves, so a back edge into an
in-progress constant contributes nothing. Adapted from Robin Arnez's mathlib-wide version
(leanprover Zulip, #general > "Checking which axioms are used in a project").

If any candidate reaches a disallowed axiom, the run fails: before the first such candidate,
earlier traversals visit only clean constants, so cannot cache a bad dependency as clean. The
first bad candidate's traversal therefore reaches a disallowed leaf. The `false` sentinel can,
in a cyclic declaration cluster, leave other members cached clean and under-count the reported
offenders, but cannot turn a failing run into a pass. This also holds for a scoped candidate set. -/
partial def reachesDisallowedAxiom (c : Name) : AxiomCacheM Bool := do
  if let some res := (← get)[c]? then return res
  modify (·.insert c false)
  let env ← read
  let anyExpr (es : Array Expr) : AxiomCacheM Bool :=
    es.anyM fun e => e.getUsedConstants.anyM reachesDisallowedAxiom
  let res ← match env.checked.get.find? c with
    | some (.axiomInfo v) =>
        if !allowedAxioms.contains c then pure true else anyExpr #[v.type]
    | some (.defnInfo v)   => anyExpr #[v.type, v.value]
    | some (.thmInfo v)    => anyExpr #[v.type, v.value]
    | some (.opaqueInfo v) => anyExpr #[v.type, v.value]
    | some (.quotInfo _)   => pure false
    | some (.ctorInfo v)   => anyExpr #[v.type]
    | some (.recInfo v)    => anyExpr #[v.type]
    | some (.inductInfo v) =>
        if (← anyExpr #[v.type]) then pure true else v.ctors.anyM reachesDisallowedAxiom
    | none                 => pure false
  modify (·.insert c res)
  return res

/-- Audit every declaration defined in `TauCeti` (in the scope, if one is given). Returns the number audited and a list of
violation messages, **already rendered to `String`**, and optional counts/messages per owner
for the shadow prototype. The authoritative entry point leaves `groupResults` disabled.

The strings must be materialized here, inside the environment callback: declaration and
axiom `Name`s loaded from `.olean`s live in a memory-mapped region that is unmapped once
`withImportModules` returns, so formatting them afterwards is a use-after-free. -/
def auditResults (only : Option (Std.HashSet Name)) (groupResults := false) :
    CoreM (Nat × Array String × NameMap (Nat × Array String)) := do
  let env ← getEnv
  let modNames := env.allImportedModuleNames
  let wanted (m : Name) : Bool := inAuditedLib m && (only.map (·.contains m)).getD true
  -- Candidate declarations: those defined in a `TauCeti` module (in the scope, if one is given).
  let candidates : Array Name := env.constants.fold (init := #[]) fun acc declName _ =>
    match env.getModuleIdxFor? declName with
    | some idx =>
      match modNames[idx.toNat]? with
      | some m => if wanted m then acc.push declName else acc
      | none => acc
    | none => acc
  -- One shared-cache pass over all candidates: near-linear in the reachable closure, vs the old
  -- per-declaration `collectAxioms` (≈77ms × candidates ≈ minutes). `run env` supplies the
  -- read-only environment; `run' {}` threads one memo map through every candidate.
  let offenders : Array Name := (candidates.filterM reachesDisallowedAxiom |>.run env).run' {}
  -- Attribution only for the (normally empty) offenders: re-collect their exact axioms with the
  -- stock API, so the violation message still names the specific disallowed axioms.
  let mut messages : Array String := #[]
  let mut results : NameMap (Nat × Array String) := {}
  if groupResults then
    for declName in candidates do
      if let some idx := env.getModuleIdxFor? declName then
        let mod := modNames[idx.toNat]!
        let (count, msgs) := (results.find? mod).getD (0, #[])
        results := results.insert mod (count + 1, msgs)
  for declName in offenders do
    let axs ← collectAxioms declName
    let bad := axs.filter fun a => !allowedAxioms.contains a
    let message := s!"  {declName} → {bad.toList}"
    messages := messages.push message
    if groupResults then
      if let some idx := env.getModuleIdxFor? declName then
        let mod := modNames[idx.toNat]!
        let (count, msgs) := (results.find? mod).getD (0, #[])
        results := results.insert mod (count, msgs.push message)
  return (candidates.size, messages, results)

-- Return the exit code (rather than `IO.Process.exit`) so the Lean runtime tears the
-- imported environment down in order; an abrupt `exit()` can segfault during teardown.
/-- The optional audit scope: `AXIOMS_ONLY_MODULES` names a file listing module names, one per line
(pr-build.yml passes the changed modules of an ordinary PR). Unset or an empty variable means
the whole library; an empty scope file selects no declarations.
Only declarations defined in the listed modules are candidates; their axiom dependencies are
still followed transitively, including dependencies in other modules. Importers are not added.

This is a fast PR preflight: unchanged source can produce different declarations when imported
macros or tactics change. Full staging and main audits catch violations in those rebuilt importers.
Lake-pin bumps and changes the module list cannot name are audited in full by the caller. -/
def scope : IO (Option (Std.HashSet Name)) := do
  match (← IO.getEnv "AXIOMS_ONLY_MODULES") with
  | none | some "" => return none
  | some path =>
    let text ← IO.FS.readFile path
    return some (Std.HashSet.ofList (((text.splitOn "\n").map (·.trimAscii.toString)).filter (· ≠ "")
      |>.map String.toName))

/-- Render the axiom result and return 1 for violations. Imported modules may be empty. -/
def report (only : Option (Std.HashSet Name)) (audited : Nat) (messages : Array String) : IO UInt32 := do
  if let some s := only then
    IO.println s!"axioms: auditing the {s.size} changed module(s) only \
      (AXIOMS_ONLY_MODULES)"
  if messages.isEmpty then
    IO.println s!"axioms: audited {audited} {auditedRoot} declaration(s); \
      all within the allowlist {allowedAxioms}."
    return 0
  else
    IO.eprintln s!"axioms: {messages.size} declaration(s) in {auditedRoot} use disallowed axioms:"
    for m in messages do IO.eprintln m
    IO.eprintln s!"allowed: {allowedAxioms}"
    return 1

end AxiomAudit

namespace DuplicateDeclarations

/-- Matchers and their alternative counts, read from each module's own entries. The audit imports
with `loadExts := false`, which skips extension import hooks, so `isMatcherCore`, and with it
Lean's reserved-name predicate for `<matcher>.congr_eq_<i>`, sees no imported matcher. -/
def importedMatchers (env : Environment) : NameMap Nat := Id.run do
  let mut matchers : NameMap Nat := {}
  for i in [:env.header.moduleData.size] do
    for entry in PersistentEnvExtension.getModuleEntries
        (σ := List Meta.Match.Extension.Entry × Meta.Match.Extension.State)
        Meta.Match.Extension.extension env i do
      matchers := matchers.insert entry.name entry.info.numAlts
  return matchers

/-- Lean's `isMatchCongrEqName?` with its realization bound: `<matcher>.congr_eq_<i>` for
`1 ≤ i ≤ numAlts`. Lean realizes these on demand in every module that needs one, so two modules
can each own a copy. -/
def isMatchCongrEqn (matchers : NameMap Nat) (name : Name) : Bool := Id.run do
  let .str parent suffix := name | return false
  let some idx := suffix.dropPrefix? Meta.Match.congrEqnThmSuffixBasePrefix | return false
  let some idx := idx.toString.toNat? | return false
  let some numAlts := matchers.find? parent | return false
  return 0 < idx && idx ≤ numAlts

/-- The functional induction principle of the packed `_unary` or `_mutual` definition behind a
well-founded definition `f`: `f._unary.induct` or `f._mutual.induct`. Since v4.38 Lean realizes it
on demand, together with the reserved `f.induct`, in every module that needs `f.induct`, so two
modules can each own a copy. It is exempt only when `f.induct` is itself a reserved name. -/
def isFunIndPackedAux (env : Environment) (name : Name) : Bool := Id.run do
  let .str (.str parent packed) "induct" := name | return false
  unless packed == "_unary" || packed == "_mutual" do return false
  return isReservedName env (.str parent "induct")

/-- Inspect the per-module data, not `env.constants`, which has already merged equal theorems.
All mmap-backed names stay inside `withImportModules`' callback. -/
def check (env : Environment) (localModules : NameSet) : IO UInt32 := do
  let modules := env.allImportedModuleNames
  -- Every violation involves a TauCeti-owned name. Index those names first, then compare
  -- them against ALL modules, including dependencies; unrelated dependency names need no owner.
  let mut localNames : NameSet := {}
  for i in [:modules.size] do
    if localModules.contains modules[i]! then
      for name in env.header.moduleData[i]!.constNames do
        localNames := localNames.insert name
  let mut owners : NameMap Name := {}
  let mut collisions : Array (Name × Name × Name) := #[]
  let mut collisionNames : NameSet := {}
  for i in [:modules.size] do
    let mod := modules[i]!
    for name in env.header.moduleData[i]!.constNames do
      if !localNames.contains name then continue
      match owners.find? name with
      | none => owners := owners.insert name mod
      | some previous =>
        if previous != mod && (localModules.contains mod || localModules.contains previous) then
          collisions := collisions.push (name, previous, mod)
          collisionNames := collisionNames.insert name
        if localModules.contains mod then owners := owners.insert name mod
  -- Declaration ranges matter only for collisions. Keep the same exemption: a reserved
  -- auxiliary is allowed only when NO module supplies a source declaration range for it.
  -- In particular, user-written `.eq_1` theorems are still checked.
  let mut explicitNames : NameSet := {}
  for i in [:modules.size] do
    for (name, _) in declRangeExt.getModuleEntries env i do
      if collisionNames.contains name then
        explicitNames := explicitNames.insert name
  let matchers := if collisions.isEmpty then {} else importedMatchers env
  let mut bad := 0
  for (name, previous, mod) in collisions do
    if !explicitNames.contains name &&
        (isReservedName env name || isMatchCongrEqn matchers name ||
          isFunIndPackedAux env name) then continue
    IO.eprintln s!"duplicate-declarations: {name} is declared in both {previous} and {mod}"
    bad := bad + 1
  if bad != 0 then
    IO.eprintln "Keep one canonical declaration and import its module from the other files."
    return 1
  IO.println s!"duplicate-declarations: checked {localModules.size} TauCeti modules and \
    {modules.size - localModules.size} dependency modules; no duplicate declarations."
  return 0

/-- Heap-owned names, shared by prefix. Nothing in the index refers to a freed module region. -/
partial def ownName (name : Name) : StateM (Std.HashSet Name) Name := do
  if let some owned := (← get).get? name then return owned
  let owned ← match name with
    | .anonymous => pure .anonymous
    | .str parent text =>
      let parent ← ownName parent
      -- String.toUTF8 allocates a fresh byte array (its runtime representation differs).
      pure (.str parent (String.fromUTF8! text.toUTF8))
    | .num parent number => pure (.num (← ownName parent) (toString number).toNat!)
  modify (·.insert owned)
  return owned

structure Owner where
  module : Name
  localModule : Bool
  safeDefinition : Bool
  constructor : Bool := false

structure NameScan where
  pending : Array Name
  seen : Std.HashSet Name
  ownedNames : Std.HashSet Name := {}
  owners : Std.HashMap Name Owner := {}
  explicitNames : Std.HashSet Name := {}
  parents : Std.HashSet Name := {}
  /-- Alternative counts of matchers that are local or the parent of a local name. -/
  matchers : NameMap Nat := {}
  /-- For each well-founded recursive definition that is local or the parent of a local name,
  the module whose `WF.eqnInfoExt` entry describes it and the entry's clique (`declNames`).
  Only an entry from the module that declares the definition is kept, as Lean's lookup does. -/
  wfInfo : NameMap (Name × Array Name) := {}
  /-- The same from `Structural.eqnInfoExt`. -/
  structuralInfo : NameMap (Name × Array Name) := {}
  /-- Sparse `casesOn` auxiliaries that are local or the parent of a local name, with the
  declaring module whose sparse `casesOn` info entry describes them. -/
  sparseCasesOn : NameMap Name := {}
  /-- Every name in `collisions`. -/
  colliding : NameSet := {}
  /-- Each colliding name with its earlier and later owner. -/
  collisions : Array (Name × Name × Name) := #[]

/-- The entries an extension named `extName` stored in `data`, with the last-entry precedence of
Lean's importer. `α` must be the extension's entry type. -/
def moduleEntriesNamed (α : Type) (extName : Name) (data : ModuleData) : Array α :=
  match data.entries.findRev? (·.1 == extName) with
  | some (_, entries) => unsafe unsafeCast entries
  | none => #[]

/-- Same exact extension-name lookup, last-entry precedence and typed interpretation as Lean's importer. -/
def moduleEntries {α β σ : Type} [Inhabited σ]
    (ext : PersistentEnvExtension α β σ) (data : ModuleData) : Array α :=
  moduleEntriesNamed α ext.name data

/-- The extension behind `Lean.Meta.getSparseCasesOnInfoCore`. It is private to its module, so it
is found by its private name; its entries are `Name × Meta.SparseCasesOnInfo`. -/
def sparseCasesOnInfoExtName : Name :=
  mkPrivateNameCore `Lean.Meta.Constructions.SparseCasesOn `Lean.Meta.sparseCasesOnInfoExt

/-- Load one module's parts, without constructing an imported environment. -/
def readParts (mod : Name) : IO (Array (ModuleData × CompactedRegion)) := do
  let path ← findOLean mod
  let first ← readModuleData path
  if first.1.isModule then
    let server ← unsafe CompactedRegion.read (α := ModuleData)
      (OLeanLevel.server.adjustFileName path) #[first.2]
    let priv ← unsafe CompactedRegion.read (α := ModuleData)
      (OLeanLevel.private.adjustFileName path) #[first.2, server.2]
    return #[first, server, priv]
  else return #[first]

/-- Consume only names, definition kinds and source declaration ranges. -/
def scanModule (mod : Name) (localModule : Bool) (parts : Array (ModuleData × CompactedRegion))
    (scan : NameScan) : IO NameScan := do
  let some (data, _) := parts.back? | throw <| IO.userError s!"missing module data: {mod}"
  let mut scan := scan
  for imported in data.imports do
    if !scan.seen.contains imported.module then
      let (name, names) := (ownName imported.module).run scan.ownedNames
      scan := { scan with
        ownedNames := names
        seen := scan.seen.insert name
        pending := scan.pending.push name }
  for i in [:data.constNames.size] do
    let name := data.constNames[i]!
    -- All local modules precede dependencies. Read dependency ConstantInfo only when
    -- its name can collide locally or supplies a parent for a reserved-name predicate.
    if !localModule && !scan.owners.contains name && !scan.parents.contains name then continue
    let (name, names) := (ownName name).run scan.ownedNames
    scan := { scan with ownedNames := names }
    if localModule then
      scan := { scan with parents := scan.parents.insert name.getPrefix }
      -- `f._unary.induct` is judged by `f.induct`, so `f` is a parent too.
      if let .str (.str f packed) "induct" := name then
        if packed == "_unary" || packed == "_mutual" then
          scan := { scan with parents := scan.parents.insert f }
    if let some previous := scan.owners[name]? then
      if previous.module != mod && (localModule || previous.localModule) then
        scan := { scan with collisions := scan.collisions.push (name, previous.module, mod),
                            colliding := scan.colliding.insert name }
      if previous.localModule && !localModule then continue
    scan := { scan with owners := scan.owners.insert name {
      module := mod, localModule,
      safeDefinition := data.constants[i]! matches .defnInfo { safety := .safe, .. }
      constructor := data.constants[i]! matches .ctorInfo _ } }
  for entry in moduleEntries (σ := List Meta.Match.Extension.Entry × Meta.Match.Extension.State)
      Meta.Match.Extension.extension data do
    if !localModule && !scan.parents.contains entry.name then continue
    let (name, names) := (ownName entry.name).run scan.ownedNames
    scan := { scan with ownedNames := names,
                        matchers := scan.matchers.insert name entry.info.numAlts }
  -- Keep an entry only when this module declares the constant it describes (it owns it now).
  let declaredHere (entryName : Name) : Bool :=
    (localModule || scan.parents.contains entryName) &&
      (scan.owners[entryName]?.map (·.module)) == some mod
  for (entryName, info) in moduleEntries Elab.WF.eqnInfoExt.toPersistentEnvExtension data do
    if !declaredHere entryName then continue
    let (name, names) := (ownName entryName).run scan.ownedNames
    let (declNames, names) := (info.declNames.mapM ownName).run names
    scan := { scan with ownedNames := names, wfInfo := scan.wfInfo.insert name (mod, declNames) }
  for (entryName, info) in moduleEntries Elab.Structural.eqnInfoExt.toPersistentEnvExtension data do
    if !declaredHere entryName then continue
    let (name, names) := (ownName entryName).run scan.ownedNames
    let (declNames, names) := (info.declNames.mapM ownName).run names
    scan := { scan with ownedNames := names,
                        structuralInfo := scan.structuralInfo.insert name (mod, declNames) }
  for (entryName, _) in moduleEntriesNamed (Name × Meta.SparseCasesOnInfo)
      sparseCasesOnInfoExtName data do
    if !declaredHere entryName then continue
    let (name, names) := (ownName entryName).run scan.ownedNames
    scan := { scan with ownedNames := names, sparseCasesOn := scan.sparseCasesOn.insert name mod }
  for (name, _) in moduleEntries declRangeExt.toPersistentEnvExtension data do
    if !localModule && !scan.owners.contains name then continue
    let (name, names) := (ownName name).run scan.ownedNames
    scan := { scan with ownedNames := names, explicitNames := scan.explicitNames.insert name }
  return scan

/-- A small batch overlaps module reads. Task results and all mmap-backed ModuleData references
are destroyed before returning only owned metadata and region handles to the caller. -/
@[noinline] def scanBatch (batch : Array Name) (firstLocal : Nat) (scan : NameScan) :
    IO (NameScan × Array CompactedRegion) := do
  let reads ← batch.mapM fun mod => IO.asTask (readParts mod)
  let mut scan := scan
  let mut regions := #[]
  for i in [:batch.size] do
    let parts ← IO.ofExcept reads[i]!.get
    scan ← scanModule batch[i]! (i < firstLocal) parts scan
    regions := regions ++ parts.map (·.2)
  return (scan, regions)

/-- Common reserved-name predicates whose answers depend only on the scanned metadata.
Use Lean's suffix predicates. Other generated-name cases go through the existing checker.
A matcher congruence equation is recognised from the scanned matcher entries. For equations we require the exact parent to be a safe definition and exclude matcher names:
Lean.Meta.declFromEqLikeName then succeeds, and its body is exposed in the non-module audit
so mkEqLikeNameFor returns this exact name. No dependency axiom summaries are involved.

Since v4.38 Lean also realizes these in every module that needs them, so two modules can each own a
copy; each mirrors the reserved-name predicate the import checker applies:
- `C.hinj` for a constructor `C` (`Lean.Meta.Injective`);
- `p.else_eq` for a sparse `casesOn` auxiliary `p` (`Lean.Meta.Constructions.SparseCasesOnEq`);
- `f.induct` and `f.induct_unfolding` for a safe well-founded or structural recursive `f`, and
  `f.mutual_induct` and `f.mutual_induct_unfolding` when `f` heads a mutual clique
  (`Lean.Meta.Tactic.FunInd.isFunInductName`);
- `f._unary.induct` and `f._mutual.induct` when `f.induct` is one of these (`isFunIndPackedAux`).

Metadata about `parent` counts only when `parent` does not itself collide and the entry comes from
the module that declares it. -/
def commonReservedName (scan : NameScan) (name : Name) : Bool := Id.run do
  if isMatchCongrEqn scan.matchers name then return true
  -- Lean.Meta.Tactic.FunInd.isFunInductName, with the entries read from the scan.
  let funInduct (parent : Name) (suffix : String) : Bool := Id.run do
    if scan.colliding.contains parent then return false
    let some info := scan.owners[parent]? | return false
    unless info.safeDefinition do return false
    let fromOwner (entry : Option (Name × Array Name)) : Option (Array Name) :=
      match entry with
      | some (mod, declNames) => if mod == info.module then some declNames else none
      | none => none
    let wf := fromOwner (scan.wfInfo.find? parent)
    let structural := fromOwner (scan.structuralInfo.find? parent)
    if suffix == "induct" || suffix == "induct_unfolding" then
      return wf.isSome || structural.isSome
    if suffix == "mutual_induct" || suffix == "mutual_induct_unfolding" then
      if let some declNames := wf then
        if declNames.size > 1 then return declNames[0]! == parent
      if let some declNames := structural then
        if declNames.size > 1 then return declNames[0]! == parent
    return false
  if let .str (.str f packed) "induct" := name then
    if packed == "_unary" || packed == "_mutual" then return funInduct f "induct"
  let .str parent suffix := name | return false
  let some info := scan.owners[parent]? | return false
  if Meta.isHCongrReservedNameSuffix suffix || suffix == Meta.congrSimpSuffix then return true
  if Meta.isEqnLikeSuffix suffix && info.safeDefinition then
    let .str _ base := parent.eraseMacroScopes | return false
    return !base.startsWith "match_"
  if suffix == "hinj" then return info.constructor
  if suffix == "else_eq" then
    return !scan.colliding.contains parent && scan.sparseCasesOn.find? parent == some info.module
  return funInduct parent suffix

/-- Scan the metadata of `modules` and their transitive imports without importing them. -/
def scanAll (modules : Array Name) : IO NameScan := do
  let mut scan : NameScan := { pending := modules, seen := .ofArray modules }
  let mut i := 0
  while i < scan.pending.size do
    let batch := scan.pending.extract i (i + 4)
    let (next, regions) ← scanBatch batch (modules.size - i) scan
    for region in regions.reverse do unsafe region.free
    scan := next
    i := i + batch.size
  return scan

/-- Check declaration ownership after the kernel-checked build. Full audits also validate
combined-import compatibility. An actual collision or an uncommon generated-name exception uses the existing checker, with
its existing diagnostics and policy. This adds no new audit failure or persistent cache. -/
def scanNames (modules : Array Name) : IO Bool := do
  let scan ← scanAll modules
  for (name, _) in scan.collisions do
    if scan.explicitNames.contains name || !commonReservedName scan name then return false
  IO.println s!"duplicate-declarations: checked {modules.size} TauCeti modules and \
    {scan.pending.size - modules.size} dependency modules; no duplicate declarations."
  return true

/-- Report every collision after the joint import stopped at the first one: Lean's importer
names only the first incompatible constant, and the checker above never runs. The scan reads the
same metadata as `scanNames`. A declaration without a source range whose prefix is itself a
colliding name (a structure's recursors, auxiliaries of a reported theorem) is left to its parent's line. A
common reserved name such as a lazily generated equation is listed only when nothing else is, so
the failure always names a collision. Returns the number reported. -/
def reportImportCollisions (modules : Array Name) : IO Nat := do
  let scan ← scanAll modules
  let names : NameSet := scan.collisions.foldl (fun s (name, _) => s.insert name) {}
  let hasCollidingPrefix (name : Name) : Bool := Id.run do
    let mut parent := name.getPrefix
    while !parent.isAnonymous do
      if names.contains parent then return true
      parent := parent.getPrefix
    return false
  let roots := scan.collisions.filter fun (name, _) =>
    scan.explicitNames.contains name || !hasCollidingPrefix name
  let primary := roots.filter fun (name, _) =>
    scan.explicitNames.contains name || !commonReservedName scan name
  let reported := if primary.isEmpty then roots else primary
  for (name, previous, mod) in reported do
    IO.eprintln s!"duplicate-declarations: {name} is declared in both {previous} and {mod}"
  if !reported.isEmpty then
    IO.eprintln "Keep one canonical declaration and import its module from the other files."
  return reported.size

end DuplicateDeclarations

namespace DocReferences

/-- A deferred check site, described as in `lake lint --builtin-lint`. -/
def describeSite : Doc.DeferredCheckSite → String
  | .decl n => s!"the docstring of `{n}`"
  | .moduleDoc i => s!"module docstring #{i + 1}"

/-- The source line of a deferred check's docstring, when the import carries it. -/
def siteLine? (mod : Name) : Doc.DeferredCheckSite → CoreM (Option Nat)
  | .decl n => return (← findDeclarationRanges? n).map (·.range.pos.line)
  | .moduleDoc i => do
    let some snippets := getVersoModuleDoc? (← getEnv) mod | return none
    return snippets[i]?.map (·.declarationRange.pos.line)

/-- Whether a deferred check elaborates a `{forward_lean}` term (the project's
`scripts/DocRoles.lean`). The audit skips these: parsing a term needs the notation that imported
modules register, which this import, loading no environment extensions, does not have. The
environment lint, whose import is a full one, elaborates them (`lint-env.sh`, `LocalLint.lean`). -/
def isTermCheck (c : Doc.DeferredCheck) : Bool :=
  c.check.typeName == `TauCeti.PostponedTerm

/-- Run the deferred checks that TauCeti's Verso docstrings recorded, such as references to
declarations later in the same module, except `{forward_lean}` terms (`isTermCheck`). Lean
elaborates a docstring before those declarations exist, so it records the reference instead of
resolving it; `lake lint --builtin-lint` would resolve it later. This runs the same `Lean.Doc.DeferredCheck.run` on the environment the audit
has already imported: no second import, and one pass over the recorded checks. Failures are
rendered inside the callback, like every other imported name. -/
def check (env : Environment) : IO UInt32 := do
  let modules := env.allImportedModuleNames
  let mut recorded := 0
  for i in [:modules.size] do
    if AxiomAudit.inAuditedLib modules[i]! then
      recorded := recorded +
        ((Doc.deferredCheckExt.getModuleEntries env i).filter (!isTermCheck ·)).size
  let ctx : Core.Context := { fileName := "<doc-references>", fileMap := default }
  let report : CoreM Nat := do
    let failures ← Doc.DeferredCheck.run AxiomAudit.inAuditedLib
      (shouldCheck := fun c => pure !isTermCheck c)
    for (mod, c, msg) in failures do
      let file := (System.mkFilePath (mod.components.map toString)).withExtension "lean"
      let line := match ← siteLine? mod c.site with
        | some l => s!":{l}"
        | none => ""
      let context := if c.sourceString.isEmpty then "" else s!" ({c.sourceString})"
      IO.eprintln s!"{file}{line}: error: in {describeSite c.site}{context}: {← msg.toString}"
    return failures.size
  let (failed, _) ← report.toIO ctx { env }
  if failed == 0 then
    IO.println s!"doc-references: resolved {recorded} deferred docstring references in TauCeti \
      modules."
    return 0
  IO.eprintln s!"doc-references: {failed} of {recorded} deferred docstring references do not \
    resolve. Fix the name, or declare it before the docstring and use an ordinary role."
  return 1

end DocReferences

namespace ShadowAudit

/-- Data-only module inventory for the isolated shadow harness. Paths and imported names are
rendered while their mmap regions are alive. No result records are read by this driver. -/
def inventory (env : Environment) (locals : NameSet) : IO (Array Json) := do
  let mut entries := #[]
  for i in [:env.header.moduleNames.size] do
    let mod := env.header.moduleNames[i]!
    let data := env.header.moduleData[i]!
    let path ← findOLean mod
    entries := entries.push <| Json.mkObj [
      ("module", toJson mod.toString), ("local", toJson (locals.contains mod)),
      ("path", toJson path.toString),
      ("relative", toJson (modToFilePath "." mod "olean").toString),
      ("imports", toJson (data.imports.map (·.module.toString)))]
  return entries

/-- Results grouped by owner for comparison only, unscoped unless the shadow harness supplies
an incremental scope. Ownership is always recomputed globally, even on collisions. The normal
production entry point and exit status are unchanged. -/
def snapshot (env : Environment) (locals : NameSet) (inventoryOnly : Bool)
    (only : Option (Std.HashSet Name) := none) : IO UInt32 := do
  let entries ← inventory env locals
  if inventoryOnly then
    IO.println s!"shadow-audit-snapshot: {(Json.mkObj [("inventory", toJson entries)]).compress}"
    return 0
  let ownership ← DuplicateDeclarations.check env locals
  let (count, messages, results) ← Prod.fst <$> Core.CoreM.toIO (AxiomAudit.auditResults only true)
    { fileName := "<shadow-full-axioms>", fileMap := default } { env }
  let axioms ← AxiomAudit.report only count messages
  let mut rows := #[]
  for mod in locals do
    if !(only.map (·.contains mod)).getD true then continue
    let (n, msgs) := (results.find? mod).getD (0, #[])
    rows := rows.push <| Json.mkObj [("module", toJson mod.toString),
      ("count", toJson n), ("messages", toJson msgs)]
  IO.println s!"shadow-audit-snapshot: {(Json.mkObj [
    ("inventory", toJson entries), ("results", toJson rows),
    ("ownership_status", toJson ownership.toNat), ("axioms_status", toJson axioms.toNat)
  ]).compress}"
  return max ownership axioms

end ShadowAudit

/-!
## Import and teardown discipline

One private-level import loads the full artifact parts without executing candidate
initializers (`loadExts := false`). `trustLevel := 1024` accepts constants as type-correct:
these checks follow a kernel-checked build and do not validate arbitrary compiled proofs.
Byte integrity alone does not establish proof correctness.

`withImportModules` keeps mmap-backed names alive through both checks and frees the
regions before returning an exit code. Render every imported name inside the callback.
The ownership, axiom and docstring-reference checks all run and report, and the exit status
fails if any fails.
When the import itself fails on an incompatible duplicate, the metadata scan then reports every
colliding declaration, not only the first; the axiom scan needs that environment, so it does not run.
-/

/-- Print a phase and write best-effort epoch timestamps to `AUDIT_PHASES_FILE`, if set. -/
def phase (name : String) : IO Unit := do
  IO.println s!"audit-driver: phase {name}"
  (← IO.getStdout).flush
  if let some path ← IO.getEnv "AUDIT_PHASES_FILE" then
    -- Telemetry is best-effort and never decides audit success.
    try
      let timestamp ← IO.Process.output { cmd := "date", args := #["+%s.%N"] }
      if timestamp.exitCode == 0 then
        let file ← IO.FS.Handle.mk path .append
        file.putStr s!"{name}\t{timestamp.stdout.trimAscii}\n"
    catch _ => pure ()

/-- Run ownership, axioms, then deferred docstring references (all always, failing if any fails),
or ownership alone with `--duplicates-only`.
The research-only `--shadow-inventory` prints the complete JSON module inventory and returns 0.
`--shadow-snapshot` runs full ownership/axiom checks and emits JSON results per owner;
`--shadow-incremental` does the same with the axiom scope from `AXIOMS_ONLY_MODULES`
(exactly the listed modules). Both result modes return the maximum ownership/axiom status.
Production workflows do not use these shadow modes or consume their JSON output.
Return 0 on success, 1 on an audit/import failure, and 2 on unsupported arguments.
The environment callback/CoreM adapter is inlined from importGraph's `Core.withImportModules`
(Kim Morrison, Paul Lezeau; Apache 2.0). -/
def main (args : List String) : IO UInt32 := do
  if !args.isEmpty && args != ["--duplicates-only"] &&
      args != ["--shadow-inventory"] && args != ["--shadow-snapshot"] &&
      args != ["--shadow-incremental"] then
    IO.eprintln "usage: audit-driver [--duplicates-only|--shadow-inventory|--shadow-snapshot|--shadow-incremental]"
    return 2
  try
    if args != ["--duplicates-only"] then phase "audit-import"
    initSearchPath (← findSysroot)
    let modules ← AxiomAudit.auditedModules
    if modules.size <= 1 then
      throw <| IO.userError "duplicate-declarations: no TauCeti source modules found"
    let localModules := modules.foldl (fun s n => s.insert n) ({} : NameSet)
    let only ← AxiomAudit.scope
    if args == ["--duplicates-only"] then
      phase "audit-duplicates"
      if ← DuplicateDeclarations.scanNames modules then return 0
      phase "audit-import"
    unsafe withImportModules (modules.map fun m => { module := m }) {}
      (fun env => do
        if args == ["--shadow-inventory"] || args == ["--shadow-snapshot"] then
          return ← ShadowAudit.snapshot env localModules (args == ["--shadow-inventory"])
        if args == ["--shadow-incremental"] then
          return ← ShadowAudit.snapshot env localModules false only
        phase "audit-duplicates"
        let ownership ← DuplicateDeclarations.check env localModules
        if args == ["--duplicates-only"] then return ownership
        -- The axiom scan is independent of ownership, so it runs and reports after a collision too.
        phase "audit-axioms"
        let (audited, messages, _) ← Prod.fst <$> Core.CoreM.toIO (AxiomAudit.auditResults only)
          { fileName := "<axioms>", fileMap := default } { env }
        let axioms ← AxiomAudit.report only audited messages
        -- Docstring references are independent of both, so they run and report regardless.
        phase "audit-doc-references"
        let docs ← DocReferences.check env
        return max (max ownership axioms) docs) (trustLevel := 1024)
  catch e =>
    IO.eprintln s!"audit-driver: {e}"
    -- `Lean.throwAlreadyImported`. The scan only adds diagnostics; the status stays a failure.
    if ((toString e).splitOn "environment already contains '").length > 1 then
      try
        discard <| DuplicateDeclarations.reportImportCollisions (← AxiomAudit.auditedModules)
      catch scanError => IO.eprintln s!"audit-driver: {scanError}"
    if args.isEmpty then
      IO.eprintln "audit-driver: axioms were not checked: the TauCeti modules could not be imported."
    return 1
