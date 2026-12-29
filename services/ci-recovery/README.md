# Continuous PR CI recovery

The Actions sweep remains a fallback. Its nominal hourly schedule can be delayed
or dropped for hours, and its twenty-dispatch limit cannot drain a large backlog.
Run the recovery timer on the authoritative queue host hourly to recover missing
builds across all authors, without a PR-count cap. Systemd serializes passes. Ordinary workflow routing and runner capacity still apply.

The sweeper shares the queue App's installation (7,150 requests an hour) with the queue, and has a
fixed share of it: a pass stops after `--api-budget 1500` of its own requests, and before consuming
the last 1,500 requests of the window (`--api-reserve 1500`). The reserve is above the queue's own
floor (`github_background_floor`, 1,000), so the sweeper always stops before the queue's admission
reads pause, and those stop before landing, dispatch and commands run short.

Install an immutable copy of this Tools checkout under
`~/TauCetiCIRecovery/releases/<revision>` and point `~/TauCetiCIRecovery/current`
at it. Copy the service and timer to `~/.config/systemd/user/`, reload the user
manager, and enable/start the timer. The wrapper requires the queue checkout and
its Python environment at `~/TauCetiQueue` (override its import path with
`TAUCETI_QUEUE_CHECKOUT`) and uses the queue host's existing GitHub App files.
Every request uses an installation token of the queue App minted per pass; it is never written
into the release or journal, and the host's personal `gh` login is not used.

Any PR author may add the `self-tested` label; it skips PR CI, and readiness and admission honour
it from any author. This pass therefore never builds a labelled head that lacks a `build` status,
and never retries its interrupted build.

The shared sweeper first snapshots every active ordinary PR build, including
`pending`, `waiting`, `queued`, `requested` and `in_progress` runs. Date windows
split inventories larger than GitHub's 1,000-result cap; equal timestamps stay
in one window. No cancellation changes a collection while it is being paginated.

An ordinary PR build is obsolete when its PR closed/merged, its explicitly tested
head differs from the current head, or inline scope eligibility accepts its persistent `self-tested`
declaration. No Actions receipt is required. Full-lint requests retain ordinary CI. Legacy dispatches without a
tested head can be cleaned up after closure but cannot prove head supersession.
Unknown identities and staging builds are preserved. Each cancellation rechecks
the specific run/attempt and then the current PR state; reopen, restored-head,
removed-label and rerun races invalidate an earlier decision. A rejected or
ambiguous cancellation is logged and reobserved on the next pass, without
repeating the POST in the same pass. Cancellation never publishes a CI verdict.
Status publication also checks closure, current head and accepted local testing.

There is no additional cleanup daemon or timer. The existing hourly recovery
pass calls the same lifecycle reconciler using the active-run inventory it
already collected, before it considers replacement builds. It catches missed
or coalesced events and interrupted cancellation attempts. Systemd continues to
serialize that existing service; worker/CI admissions remain enabled.

The generated `pr-ci-cleanup.yml` provides the fast event path for closure,
head changes and routing-label changes.
It runs only trusted default-branch tools and uses `actions: write`. Burst events
coalesce globally; the existing hourly host sweep covers any event whose pending run collapses.
A targeted pass scans that PR's branch plus manual dispatches on main, then
filters by exact PR identity. The existing hourly host sweep covers historical branches.

### Early recovery of confirmed Fleet disconnections

The host service adds `--runner-loss-limit 20`. This is a per-pass **probe**
limit, including negative results. The CLI default is zero, so the Actions
fallback never races the host on this shorter grace. Update the installed
service unit and reload systemd to opt in. The queue App needs Checks read
access. Remove the flag to revert. The existing timer still determines when
a pass runs. Ten minutes is the minimum age, not a dispatch deadline.

Ordinary builds with no `build` context normally wait 90 minutes for status
replay. A first-attempt, exact-head `pull_request_target` failure can instead
be considered after ten minutes if the sole failed job is a Fleet sandbox
stranded mid-step before the report step, with no failed steps and only the
GitHub runner-disconnection annotation. The probe reads the attempt's jobs
and, only when needed, the job's check annotations (at most two additional
read calls per probe, before transport retries). Missing evidence, holds,
queue labels, manual runs and reruns retain normal recovery. This neither
overrides a posted failure nor grants more infrastructure retries.

Candidates still pass the ordinary live head, status and active-run checks.
A newer matching completion or changed attempt seen during refresh also drops
the fast path. The early refresh includes each associated dispatch in the
recent inventory. A rerun of an older dispatch outside the snapshot can escape that check,
whether still active or completed without a status. This is not an atomic lock.
Dispatches use the existing serial writer and ordinary PR input. A status
can still arrive between the final read and dispatch. No jobs are cancelled
by the probe and no new service, periodic scan or per-host routing is added.

For reviewable previews, run `python scripts/ci_recovery.py --repo OWNER/REPO
--cleanup-only` (optionally `--pr NUMBER`); add `--apply` to cancel. JSON logs name
the PR, tested head, run attempt and cancellation reason. Each pass reports
counts, deferred API errors, the oldest observed obsolete run's age and an
`overdue` flag after five minutes. Remaining obsolete runs are visible rather
than being reported as successfully cancelled. Inspect the existing recovery service's journal.

Missing-build recovery still checks immutable current PR heads, statuses, live
builds and recent dispatches immediately before replacement. A genuine current-
head queued job keeps its place regardless of age. Empty/terminal workflow
shells can be recovered after the acquisition grace; an acquired current-head
job cannot. Explicit old heads do not reserve a newer head. Recovery validates the persistent `self-tested` declaration inline before
considering build dispatches. Staging remains controller-
owned. The shared API reserve stops a pass before exhausting the queue's budget.

An interrupted build gets one automatic retry. When a head's current `build` failure comes from a
cancelled pr-build run whose `sandboxed-build` job acquired a runner and ended `cancelled` (as a job
does at GitHub's six-hour timeout), the pass dispatches a replacement build without the startup
grace. The interrupted run must be the head's original `pull_request_target` attempt: a dispatched
or rerun build that is interrupted too is left red and reported as stuck, so a build that really
hangs never loops. The stuck-head report (below) is the retry memory: each retry is recorded there
before it is requested, so a retry that ends without a verdict is not repeated, and a pass without
a writable report (such as the Actions fallback) reports interrupted builds but never retries them.
A memory entry holds while the head's failing status is the same one (a rerun posts a new status),
and for two weeks while the PR is not seen open and ready. One listing of the last two days'
cancelled pr-build runs finds the candidates, and each costs one jobs read; the pass budget is
checked before the listing and before each jobs read. A build cut off before that window is found
through its `build` description instead ("build not run — tested H/B/T identity missing or
invalid", which PR CI posts when a run is cancelled before it records the tested head; a label
event's `skip_build` dispatch does this through the per-PR concurrency group), or through the
description PR CI posts when the build phase itself was cancelled while it ran ("build cut off: the
job was cancelled or timed out before the build finished; CI recovery retries once"): its run is read
directly, at one run read and one jobs read, and judged the same way, whatever its age. Neither
description is a verdict on the head, so neither removes `self-tested`.

A build that failed only because the CI host ran out of threads gets the same one retry. The
sandboxed build runs `lake build` under `thread_exhaustion.py`, which exits 75 when the build failed and was not cancelled,
its output has Lake's "failed to create thread: Resource temporarily unavailable" abort or leantar's
rayon `ThreadPoolBuildError` with OS error 11, and every Lake job reported with anything but `✔`
(including `⚠` and `ℹ`, which `--iofail` fails) is an `Unpacking` (cache restore) job. PR CI then posts the `build` description "infrastructure failure: the CI host ran out
of threads; CI recovery retries once" instead of the generic build failure. Such a run is a failure,
not a cancellation, so the listing never finds it: the pass reads it directly (one run read, no jobs
read) and retries the head once if the run is the head's original, completed, failed
`pull_request_target` attempt. The retry is spent for that head: the memory keeps it while the head
is current, so a later build on the same head that runs out of threads (a retry, a rerun, or a
reopen's new build) is reported as stuck rather than retried again. A Lean process that aborts with
the thread error inside a `Building` job stays an ordinary failure, since candidate code can print
the same text from a module it compiles. Candidate code that subverts the sandbox's process tree
(writing to Lake's output through /proc, then killing Lake) can still forge the verdict. That earns
at most one extra build per head, so it is accepted (thread_exhaustion.py explains why).

A build on a GitHub-hosted runner whose build phase ran past its time limit (`HOSTED_BUILD_TIMEOUT_MINUTES`,
180 minutes by default) is handled the same way. PR CI stops the phase, and when `timeout` reports
that it stopped the phase after the whole limit had elapsed, it posts the `build` description "infrastructure failure: the
build ran past the hosted runner time limit; CI recovery retries once". The retry goes through the
picker again, so it builds on Fleet when Fleet has room. Candidate code cannot claim the retry without
spending the full limit on a hosted runner. Queue batches and source candidates have no such limit.

A build that never started because a runner setup step failed (the elan, bubblewrap, Lean toolchain
or watchdog install, or the Mathlib or Lake cache download) is handled the same way. PR CI skips the
shim probe, which needs elan and bubblewrap, and posts the `build` description "infrastructure
failure: a runner setup step failed; CI recovery retries once"; the run's warning names the step. A
queue batch gets a terminal failure naming the step instead.

A build that never started because Git could not fetch from the forge is handled the same way. That is
the identity fetch in "Resolve PR head" (`ci_git.py resolve` exits 75 once every attempt of a fetch
failed or ran past its deadline; a rejected identity, such as a moved head, or a local Git failure
exits 1 and stays terminal) or the complete source history fetch (`ci_checkout.py fetch` writes
`SOURCE_TRANSFER_FAILED=1` only when every attempt of a transfer failed). PR CI posts the `build`
description "infrastructure failure: a Git fetch from the forge failed; CI recovery retries once". A
queue batch or main-integration build keeps its terminal failure.

Each pass also reports stuck heads: open, non-draft, non-`self-tested` heads that, three hours after
their last push, have no `build` status and no live pr-build, or whose build and its one retry were
both interrupted, and that carry none of the final-state labels (`awaiting-author`,
`needs-human-review`, `merge-conflict`, `hold`, `wip`, `keep`, `on-hold`). It reuses the pass's PR
inventory and live-run snapshot, so it costs no extra requests. The journal gets one JSON line per
stuck head (`stuck_head`, `reason`, `hours`) and a `stuck heads: N, oldest Xh` line. The wrapper
writes the same list to `~/.local/state/tauceti-ci-recovery/stuck-heads.json`
(`TAUCETI_CI_STUCK_REPORT` or `--stuck-report` names another path); the merge queue on this host
shows it in `tauceti-queue status` and sends one direct message when the count stays above zero for
six hours. The report keeps `stuck_since`, the first pass of the current stuck period, across passes
up to three hours apart.

Recovery dispatches the ordinary trusted default-branch build. It never approves
or merges a PR, and it never fabricates a successful status.

Inspect `journalctl --user -u tauceti-ci-recovery.service` and
`systemctl --user list-timers tauceti-ci-recovery.timer` for progress. The final
line records how many missing builds the pass dispatched. Keep the Actions
fallback, which shares live-run checks with the host process.
