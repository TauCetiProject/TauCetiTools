import Lean

/-!
# `module-system`: enforce that every `TauCeti` file opts into the module system

Human-owned governance machinery. This executable inspects the built `.olean`s of the
`TauCeti` library and fails unless **every** module in `TauCeti` was elaborated with the
`module` keyword, i.e. opts into the Lean module system.

The signal is read from the compiled artifact, not the source text: each module's
`ModuleData.isModule` flag is set by the frontend exactly when the file began with
`module`. Reading it back from the `.olean` therefore certifies the real compilation, not a
textual `grep` that a stray `module` in a comment or string could fool. Run via
`lake exe module-system` (after `lake build`).

It reads each module's main `.olean` directly with `readModuleData` rather than importing
the whole environment: we only need one `Bool` per module, so there is no reason to load
the transitive Mathlib closure. This is the same way Lean's own `readModuleDataPartsOfMod`
and Lake's builtin linter obtain `isModule`. A module-system `.olean` is split into parts
(`.olean`, `.olean.private`, `.olean.server`), but `isModule` lives in the main `.olean`
part, which `readModuleData` loads on its own; we copy the `Bool` out and free the region.

With `--modules FILE` (one dotted module name per line) only the listed modules are audited, so a
build that restored just those modules' outputs, as a lazy local verification does, can be checked.
The flag is a scope, not a skip: a listed module without an `.olean` is still a violation, and an
empty list is a valid, empty audit. Without it every module in the library is audited as before.
-/

open Lean

/-- The library whose modules must opt into the module system (the AI-owned mathematics). -/
def auditedRoot : Name := `TauCeti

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

/-- Read `isModule` out of `modData` in its own frame. The `@[noinline]` (mirroring Lake's
builtin linter) ends `modData`'s lifetime here, so the runtime drops its reference into the
mmap'd region *before* the caller frees that region — reading the `Bool` afterwards, or
letting `modData`'s reference outlive the `free`, is a use-after-free that segfaults. -/
@[noinline] def getIsModule (modData : Lean.ModuleData) : BaseIO Bool :=
  return modData.isModule

/-- Did module `m` opt into the module system? Reads `isModule` from its main `.olean`.
Returns `none` if the `.olean` is missing (a build/wiring fault, reported as a violation). -/
def moduleIsOptedIn (m : Name) : IO (Option Bool) := do
  let olean ← findOLean m
  if !(← olean.pathExists) then return none
  let (data, region) ← readModuleData olean
  let isModule ← getIsModule data
  unsafe region.free
  return some isModule

/-- The modules named by `--modules FILE`, or `none` for the whole library. -/
def selectedModules : List String → IO (Option (Array Name))
  | [] => return none
  | ["--modules", file] => do
    return some ((← IO.FS.lines file).filter (!·.isEmpty) |>.map String.toName)
  | _ => throw <| IO.userError "usage: module-system [--modules FILE]"

-- Return the exit code rather than calling `IO.Process.exit`, matching `scripts/Axioms.lean`.
def main (args : List String) : IO UInt32 := do
  initSearchPath (← findSysroot)
  let selected ← selectedModules args
  let modules ← match selected with
    | some names => pure names
    | none => auditedModules
  let mut bad : Array Name := #[]
  for m in modules do
    match ← moduleIsOptedIn m with
    | some true => pure ()
    | some false => bad := bad.push m
    | none => IO.eprintln s!"module-system: no `.olean` for {m} (did `lake build` run?)"
              bad := bad.push m
  if modules.isEmpty then
    if selected.isSome then
      IO.println "module-system: no modules selected; nothing to audit."
      return 0
    IO.eprintln s!"module-system: found 0 modules under {auditedRoot}: the audit is miswired."
    return 1
  if bad.isEmpty then
    IO.println s!"module-system: all {modules.size} {auditedRoot} module(s) opt into the module system."
    return 0
  else
    IO.eprintln s!"module-system: {bad.size} of {modules.size} {auditedRoot} module(s) do not opt \
      into the module system (their compiled `.olean` has isModule = false):"
    for m in bad do IO.eprintln s!"  {m}"
    IO.eprintln "Add `module` as the first line of each (after the copyright header), and make \
      imports `public import` where the import's contents appear in this file's public API."
    return 1
