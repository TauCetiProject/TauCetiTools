# Shared GitHub state

The production Tau Ceti mirror publishes `/v1/query` and `/v1/query_batch` reads
for `TauCetiProject/TauCeti` without a client token. Ordinary Tau Ceti workers
therefore need no state-service configuration. `PUBLIC_READ_REPOSITORIES` is an
explicit JSON list of public repository names, intersected with the installed
`ALLOWED_REPOSITORIES`; it is empty unless the operator configures it. Private
repositories and all administration, health, changes and activity APIs retain
their existing authentication. Custom deployments should publish only data
intended for anonymous readers. Anonymous queries serve existing mirrored data;
they never renew demand, schedule hydration or configure a repository. Public
and authenticated reads share stable, byte-bounded pagination. Temporary
continuation pages are stored in private R2 and expire after ten minutes.
Authenticated clients retain background demand.

Public queries require the `PUBLIC_QUERY_LIMIT` binding (1,200 queries per minute per client IP, including individual batch queries). Identical reads share preparation and public reads use a separate page cache bounded at sixteen entries and 12 MiB of serialized results. Shared-IP fleets have room for normal survey, dispatch and continuation bursts; public reads have no separate concurrency refusal or total-snapshot size cutoff. Set `PUBLIC_READ_REPOSITORIES = "[]"` explicitly to revoke public access; `keep_vars` preserves omitted deployment variables.

A compact `survey` query for a specific roadmap may pass `consumers: "1"`
in its query arguments. This includes PRs whose primary roadmap or standalone
`Consumer roadmap:` declaration matches the requested area, with one row per
PR. Opt-in rows include the projected `consumer_roadmaps` names. The service
keeps PR descriptions in storage and serves normal status and review facts for
the selected rows. Requests without the opt-in keep their existing selection
and response shape. Explicit PR numbers still take precedence, and the
inventory-wide author counts use their existing primary-roadmap rules.

Authenticated reporting clients can read
`GET /v1/runner-capacity/cached?repository=OWNER/REPO` without initiating
discovery, token acquisition, or provider requests. This returns `read_only: true`
with the saved snapshot and its original observation time, even after expiry;
an empty cache reports `capacity_not_prepared`. Normal scheduler discovery also
prepares `running_jobs` by hosted pool and fleet machine identity using job rows
it already fetched. These counts require an assigned runner or fresh check-run
execution state, exclude queued
destinations, and include all workflow jobs. Reporting adds no GitHub reads.
The discovery endpoint also accepts `cached_only=true`; new collectors should
use the dedicated path so an older server returns 404 rather than ignoring a
parameter and starting discovery.


Reporting clients can use authenticated `POST /v1/activity` with
`{"repository":"TauCetiProject/TauCeti","numbers":[1,2]}` (maximum 500 numbers).
It returns stored PR headers, original observation timestamps and missing IDs.
`review_passes` estimates participation by summing the cumulative `round`
counter on each cached scoreboard comment. It requires a complete cached issue
comment collection, current compact fragments, and at least one scoreboard at
the reported PR head. Invalid/missing counters return `null`. Its basis is
`scoreboard-round-counters`; it includes runner control/reply rounds reflected
in those published counters and is not an exact model-call count. These are
already-stored compact fields, batched with the other PostgreSQL activity reads;
reporting does not scan comment prose, hydrate histories, or request GitHub data.
This route is observation-only: no repository configuration, demand renewal,
repair jobs, upstream validation or installation-scheduler access. Closed PRs
without cached merge evidence have no landing timestamp. See
[activity reporting](../../docs/activity.md); reporting clients must retain stale
data or unknowns when unavailable, without direct GitHub fallback.

The Cloudflare service receives GitHub webhooks and serves repository state to
TauCeti clients. Production and test each use a separate private, read-only
GitHub App installation on `TauCetiProject/TauCeti`. The service owns those read
quotas. Authoring and commenting continue with the workers' existing credentials.

```mermaid
flowchart LR
  GH[GitHub webhooks] --> W[Cloudflare Worker]
  W --> R[R2 raw deliveries]
  W --> Q[Cloudflare Queue and dead letter queue]
  Q --> D[Repository Durable Object]
  D --> SQL[Selected SQLite or PostgreSQL store]
  C[TauCeti clients] --> W
  W --> D
  D --> I[Installation Durable Object]
  I --> A[GitHub REST and GraphQL]
  D --> R
```

The [Neon PostgreSQL backend](POSTGRES.md) retains the public API and installation
quota owner. The production repository moved to PostgreSQL on 2026-10-26; the
[accepted migration receipt](validation/migration-production-release-2026-10-26.json)
records the checks and retained recovery data. Provisioning, test isolation,
restore evidence, the performance gate and generation fencing are documented
in [POSTGRES.md](POSTGRES.md).

## Data and recovery

The Worker verifies the raw-body HMAC before durably writing a delivery to R2
and submitting its pointer to the queue. The repository object acknowledges
only after recording the event and repair jobs. Delivery IDs make replays
idempotent; timestamps and tombstones protect newer records from older events
and API responses. Large identifiers retain their decimal digits.

The selected repository store holds indexed resources, collection membership and coverage, repair
jobs with pagination state, a seven-day change journal, and stable query
snapshots. Initial inventories and histories publish complete coverage after
all pages finish. A failed page preserves the previous complete collection.

The main webhook queue admits up to sixteen concurrent consumers of up to four
messages each in production and test, handled concurrently. This overlaps delivery
I/O while the existing repository writer serializes mutations. Each message retains
its own acknowledgement, retry and durable replay behavior; the dead-letter consumer
remains at one message.
Ingestion health separates writer wait (total and maximum milliseconds per
event type/minute) from application-through-cleanup time. A growing writer wait
means that increasing delivery concurrency alone will not resolve the delay.

Deliveries that wait for the writer at the same time share its transactions.
Each writer transaction opens its own database connection and commits once, and
the serialized writer gives every waiting caller one turn, so one delivery per
transaction let arrivals outpace application. A group takes up to 16 deliveries
that are waiting when it reaches the writer and applies them in arrival order in
one transaction; at most four groups wait at once. A failed group is retried one
delivery per transaction, so a bad delivery fails only itself. Receipts, ordering
guards and the queue's retry and parking behavior are unchanged.

PostgreSQL housekeeping runs in the background from the existing cron and
maintenance hooks. Survey rebuilding coalesces independently of storage maintenance
so a slow cache cannot delay expiry, monitoring or retention-policy changes.
Cron and repair selection do not await optional housekeeping. Stored reads can
derive dirty survey projections from current fragments while the cache catches
up. SQLite retains its foreground expiry path for local storage recovery.

A survey cache write derives the projection again inside the transaction that
clears the PR's dirty mark; it never stores a value a read derived earlier.
Writers are serialized, so a comment that lands meanwhile is either in that
projection or marks the PR dirty again after it. Earlier versions stored the
read's value, which could predate a newer comment. Once per repository (meta key
`survey_recheck_version`), maintenance therefore marks every open PR's stored
projection dirty: one left stale that way is served from current fragments at
once and rebuilt with the other dirty projections, 20 per pass. A PR entering
the open inventory is also marked dirty, so one closed during
that pass is rechecked when it reopens. A deferred cache write, and each
maintenance rebuild, first checks the dirty mark again under the writer and does
nothing if another write already rebuilt the projection.

The one-time recheck and a rebuild that replaces a clean PR's stored
projection with a different value (a refresh, or hydration) change what surveys
serve. Both advance the revision, which is the survey ETag, so a conditional
request gets the new body rather than a 304, and advance the PR-query epoch
after they commit, so cached authenticated and public survey responses are not
reused. These are fenced epoch changes: a survey read still in flight across that
commit is not shared with later requests, and its response stays cached under the
previous epoch, which later requests do not use. Rebuilding a dirty
projection needs neither: while the PR was dirty, reads already derived it from
the same fragments.

Cloudflare bills Durable Object SQLite per row read and written, counting each
index entry an update touches even when the stored values do not change. On
SQLite, re-enqueueing an existing job, repeating a webhook's repair request,
setting metadata to its current value and clearing an already clear validator
therefore skip the write entirely; the stored rows are identical either way.
The next repair alarm walks the due index and stops once no later job can wake
earlier, instead of aggregating every job on each scheduling turn, and
installation accounting expiry reads only the expired prefix of the ledger.

Snapshots paginate at 500 rows or approximately 1.49 MB per page. Continuation
pages are written to private R2 (at most four uploads at a time), never to
SQLite; continuation reads individual pages rather than repeatedly decoding the
entire inventory. Each page object is the exact response body, with the fields
that validate it (repository, a SHA-256 of the query key, observed coverage,
read expiry, revision and coverage) in R2 custom metadata, so a valid page is
streamed as stored without being parsed. Pages in the older format (a JSON
envelope around the page), and any page that fails validation, take the parsing
path, which reports the precise `cursor_*` reason. The ETag of a continuation
page is its snapshot's revision either way.
Concurrent queries at the same revision share a snapshot.

Survey and `open_prs` first pages decode the whole open-PR inventory. Builds of
them are shared and limited:
- Each variant (public or authenticated, query arguments, observed coverage)
  has at most one running build and one queued follow-up. At most two inventory
  builds run at once across all variants; the rest wait in arrival order.
- A request joins the variant's running build if it began at the current PR
  epoch, or began at most 10 seconds ago with no fenced change since. Otherwise
  it joins the queued follow-up, which begins after the running build settles
  and so reflects every change committed before the request arrived.
- Fenced changes are survey projection replacements and the one-time recheck
  (above), and every `/v1/refresh-pr` reply. A client that re-reads after a
  refresh reply never receives a build begun at an earlier PR epoch.
- The staleness bound is therefore: a shared survey or `open_prs` first page
  misses a PR head, state or projection change committed before the request
  arrived only if that change was webhook-driven (or a reconciliation write) and
  the build began at most 10 seconds before the request. It never misses a
  fenced change. Within one PR epoch sharing is unchanged. Before this, every
  PR epoch change forced a new build. Responses carry the revision their build
  read, so ETags and 304s are unchanged.
- Cached first pages are kept per variant, one entry each, and reused only at
  the PR epoch their build began in, as before.

Comment, `pull_request` and `status` webhooks also start the existing idempotent
repository application immediately after durable archival, parking and queue submission.
This keeps review handoffs, PR heads and survey `statusCheckRollup` from waiting behind a
busy queue: a `pull_request` event also schedules a new head's statuses and histories, and
a `status` event is the only prompt source of a head's commit statuses. The webhook
response does not wait for application; failed or interrupted application retains the
existing queue/cron recovery input, and a later queue delivery of an applied event stops
at its committed receipt without joining the writer.
No extra GitHub read or retry owner is introduced. Comment resources and membership
retain webhook updates even when an older refresh started in the same millisecond.
Protected `immediate_application_complete` / `immediate_application_deferred` logs expose
delivery IDs, event types and elapsed time without payloads. See the retained-delivery
[diagnosis](validation/review-comment-visibility.json).

PR and issue headers and commit statuses update from webhook payloads. A
changed PR does not start a full repository survey. Open PR headers reconcile every five minutes; other full inventories reconcile
hourly, and overlapping deltas catch missed updates.

Repository-wide discovery batches the compact fragments needed by dirty review
projections alongside its related metadata. Changed summaries retain exact stored
collection membership and ordering without separate database round trips for
every PR's issue and review history. These reads do not fetch GitHub data or wait
for background hydration; incomplete histories remain explicitly incomplete.

GitHub Actions runs and jobs and check runs are not mirrored. No client reads
them, and keeping every run, job and check run for every commit was about 90%
of the repository database. CI webhooks are acknowledged without being stored,
and `checks`, `workflow_runs` and `workflow_jobs` queries answer
`status: "unavailable"` with reason `not_mirrored`, so a client uses its direct
GitHub path rather than an empty result.
Existing CI rows are removed, without an archive, with the `ci_resources`,
`ci_members`, `ci_collections` and `ci_meta` cleanup classes.
Review-comment `reactions` are not mirrored either: no client read them through
the mirror, and re-verifying every stored collection spent about 25 of the
App's calls an hour. Their queries answer `not_mirrored`, no new reaction jobs
are queued, and retained ones retire at the next maintenance sweep; stored
reaction rows are kept.
Quiet closed PRs also stop periodic history and head polling once their
baseline is complete. Webhook updates continue, and renewed client demand
reactivates background reconciliation while returning the stored result.

Raw deliveries are eligible for expiry after fourteen days only after durable
replay input or an explicit invalid-event disposition exists. There are no daily
R2 archives; any left from earlier versions expire. Staging pages after one day, and query cursors after ten minutes. R2 cursor
objects expire after a one-minute grace period and have their own retention sweep.
At the SQLite size limit, stored reads keep working and ingestion parks durably in R2
until headroom returns. The [storage recovery runbook](https://github.com/TauCetiProject/TauCetiWorker/blob/main/docs/github-state-recovery.md)
describes the admin endpoints and the example harness's recovery commands. Active resource spill objects
remain readable while referenced by the SQL state. The existing minute cron now
retries held and parked input, reconciles retained raw/DLQ deliveries, and probes
full-mode headroom automatically. See [scheduled recovery](../../docs/github-state-recovery.md)
for ownership, prepared status, release evidence, and rollback requirements.

The installation object owns token refresh, all GitHub read requests,
per-resource quotas, API selection, and accounting. Every GraphQL query asks
for `rateLimit.cost`; concurrent header differences are not point accounting.
Recent cost estimates and API latency lookups share an accounting index ordered
by API, operation and observation time. This avoids repeatedly scanning the
seven-day ledger and preserves existing cost, quota and routing decisions. The
index is built by the existing minute maintenance path and maintained with that
ledger. Startup and ordinary reads never build it. Before attempting creation,
maintenance durably flushes a one-day retry deadline, so a storage failure or
CPU-limit reset cannot cause repeated builds on subsequent startups or ticks.
The existing queries remain available while the optimization is absent.
REST 304 responses record zero primary points. Similar quota pressure permits
selection by measured latency; scarce pools are preserved for operations with
no alternative API. Batch histories and reactions reduce request cost. Nested
or outer overflow continues through the normal paginated reader.

Primary exhaustion defers that pool and tries a compatible alternative.
REST-exhausted flat review histories promote the existing GraphQL thread
reconciler, which supplies the same flat collection without duplicating a
reader. REST-capable batches can also move to REST before GraphQL exhaustion
when their measured cost/headroom makes that pool preferable.
Secondary limits pause both pools after the actual rejection and honor
`Retry-After`. HTTP-200 GraphQL quota errors are also recognized. Known data
remains available while background reads wait. New content, concurrency,
compute, point, or primary quota categories appear in protected health telemetry
and structured logs. There is no preemptive pacing of GitHub writes.
Exhaustion midway through pagination restarts the staged read in a compatible
pool; it never mixes REST pagination URLs with GraphQL cursors or publishes a
partial collection. Token renewal respects its own exhausted quota too.

Background scheduling uses requested-gap, active-change, verification, and
archival lanes, weighted 8:4:2:1 with unused shares borrowed by eligible work.
Missing requested coverage is promoted immediately without revoking actual
quota cooldowns or pagination. Old numeric priorities cannot keep historical
CI ahead of worker-needed histories. Each alarm launches up to sixteen
requests in four-request waves during a ten-second launch window. Network
calls run outside installation-wide locks; atomic quota reservations and
expiring job leases protect concurrent requests. Large nested thread histories
checkpoint one comment page per quantum instead of monopolizing a turn.

Open PR headers refresh through the existing paginated inventory every five
minutes and after base-branch pushes. Queued pushes coalesce; pushes during a
scan retain its pages and a newer generation for the next pass. GraphQL is
preferred for this inventory because REST lists omit mergeability, with REST
remaining available during GraphQL quota exhaustion. Maintenance independently
promotes at most 64 missing PR headers per turn. Unresolved `UNKNOWN` results
coalesce into another bulk inventory after one minute. When that inventory had
to use REST lists, which omit mergeability, maintenance also promotes unresolved
PR details so available REST quota can recover them. Up to eight PR details share one GraphQL
request and results use the existing bounded grouped publication path. Keeping
a detail group within one publication chunk lets bulk headers and histories
regain scheduler slots promptly. Label
overflow falls back to REST per member. No freshness requirement blocks stored
reads or worker admission. Within the existing lane shares, background headers
precede backfills for three weighted cycles out of four, with inventory headers
first; the remaining cycle serves oldest work. Real requested reads
retain their existing fresh/oldest ordering.

Maintenance independently promotes at most 64 missing status/comment collections
for current open PRs into the requested lane per turn. Already requested work is
excluded so successive turns advance through the inventory. Existing attempts,
pagination, leases, and retry deadlines are retained. Among real requests,
three turns out of four prefer newer demand and one retains oldest-due ordering;
maintenance work sorts behind real reads without creating demand records or user
latency samples. Its completion retains ordinary refresh intervals. The candidate
scan runs outside the writer transaction; promotion rechecks current state atomically.
Maintenance uses the requested lane's share but yields to active work when another
preferred lane is empty. Quota-deferred dependencies retain their demand provenance.
The existing weighted shares between lanes remain unchanged. Expiry and coverage
preparation precede the launch window rather than consuming it before jobs start.

Webhook ingestion collects each event's repair requests and schedules them with
bulk coverage, demand and job lookups after its resource changes. The event's
receipt, resources, membership and repair obligations remain one atomic commit;
retry deadlines, pagination and existing ownership are preserved. Successful
commits update a bounded latest-minute aggregate for each event type, exposed
as `ingestion` in protected PostgreSQL health. When that type next appears in a later minute,
`repository_ingest_summary` logs its completed bucket. Each bucket records committed
deliveries, application SQL round trips (excluding transaction setup/commit), and
elapsed time from application entry through commit and connection cleanup. These
are I/O-inclusive measurements; CPU is not measured. SQLite does not supply
the PostgreSQL query counter. Buckets carry their minute timestamp and can be
old; these process-local, best-effort aggregates can lose the last quiet bucket
on eviction or undercount an uncertain commit. Existing repair-arrival counters
can also include rolled-back attempts. Use durable receipts/jobs and fixed-cohort
coverage for acceptance measurements, rather than treating diagnostic counters
as a complete ledger. See [ingestion measurements](INGEST-PERFORMANCE.md).

PostgreSQL cache misses return stored or unavailable results without awaiting
writer admission for demand bookkeeping. One repository owner coalesces readers,
committing demand and initial job creation together in small groups. Failed
groups retain pending intent for a later read or the existing cron tick; no new
timer or hydration prerequisite is introduced. Uncommitted intent is local to
the instance; ordinary missing-coverage maintenance and later reads remain its
restart backstop. A bookkeeping memo never establishes complete coverage, and
an actual miss bypasses it immediately. Public and migration shadow reads do
not create demand.

An owner-level repair coordinator claims complete upstream groups before sending
requests, preserving four-group parallelism and normal batch sizes. A slot spans
fetch, preparation, publication and cleanup. Finishing one group immediately
refills its slot while other groups continue. Companion claims and lease cleanup
use bulk statements with the existing generation and key/token checks.
Writer logs distinguish demand, ingress, repair, publication and other callers
using bounded purpose names, without recording queries or payloads.

Alarm/tick handlers return after finite scheduling work. The dispatch count
bounds a scheduling quantum; productive work continues automatically across
quanta, with bounded coverage and maintenance between them. Full slots pause the
quantum until a completion, without repeatedly selecting due backlog or waiting
inside an alarm handler. Ordinary ticks retain expiry and restart recovery.
Same-owner scheduling fallback alarms resume that record without external
maintenance. Genuine ticks and future retry/lease alarms remain external. A
consumed stale fallback re-arms durable recovery even if no fill is needed;
lost or uncertain optional alarm tags recover through the ordinary external path.
The runtime may already be delivering one alarm when the next is set, so an
arriving alarm is matched with its tag by its scheduled time, not by order.
An overdue wake retained without a storage rewrite still records ordinary demand;
intent is checked again when the alarm is consumed, including a racing schedule
write. Accepted ordinary work during a continuation handler retains an external
wake. Existing mutation/schema holds keep repair wakeups future-only.
Active local key/token ownership prevents duplicate fetches after persisted lease
expiry. Existing repair/publication transactions renew matching leases near
expiry, without a heartbeat timer. Each committed member releases its local
ownership so a newer dirty generation can proceed before its siblings finish.
Protected `repair_scheduler` health diagnostics report active groups and members,
pending transport hops, selections, launch/maintenance counts, lease-renewal row
updates and accumulated slot milliseconds by the group leader's lane. These are
instance counters, include active group time and reset on owner replacement;
they are neither a durable completion ledger nor scheduling inputs.

Finite per-key/API attempt records prevent no-progress deferral and restart
loops; ordinary external wakes refresh these records. A confirmed member-data
error committed to a future ordinary retry can advance independent ready work
across a quantum; its retry settlement is recorded separately from data/checkpoint
progress and completed coverage. Backend failures, unknown outcomes and
unclassified unavailable responses do not earn this continuation credit.
Explicit data validation uses additive `failure_kind` metadata; a malformed or
truncated HTTP body and a generic JavaScript exception earn no credit. Replay
eligibility is broader than continuation eligibility. Failed untouched tails
remain excluded across internal chains until an ordinary external wake.
Quota deferrals retain their exact deadlines and carry additive
installation/pool/query scope. Unknown
scope retains ordinary bounded selection. Only a known installation reservation
restriction can use an optional bounded SQLite availability hint. PostgreSQL
receives best-effort capacity-release notifications, normally one registered
recipient per released reservation, with coalesced wakes at existing retry
deadlines when necessary. Notifications and hints never grant reservations or
become prerequisites for ordinary work; lost notifications recover through cron.
Capacity wakes preserve unrelated failed-tail and API-path records even after
a turn closes. They clear only capacity rejections known when the wake arrived;
a newer rejection cannot be cleared by an older pending hint. Partial slot
occupancy retains the owner-reported deadline without repeated empty maintenance.
The existing runner-capacity scan also registers bounded local wake recipients
after a real installation-reservation rejection. Its actual retry deadline stays
unchanged. Once that deadline passes, a still-full installation retains the
eligible registration rather than issuing another futile request and moving the
retry deadline forward. Each release wakes at most one eligible recipient per
released slot, in registration order; local recipients need no outgoing callback.
The existing timed fallback remains, failed optional availability checks fall
back to the real request, and every request still acquires its ordinary quota
reservation. This adds no reservation queue, grant or ordinary-request preflight.

Each repair archive/installation transport hop has a conservative fifteen-minute
bound, independent of total history size or queue age. The installation owner's
fourteen-minute RPC bound lets a stalled dependency recover first. Verified
transport cancellation is preferred; an uncancellable expired hop retains its
slot until automatic owner recovery, after durable key/token backoff where the
writer is usable. Unconfirmed outcomes retain ordinary lease recovery. A normal
member failure drains its neighboring archive operations without resetting the
owner. Successful paginated histories have no total-duration deadline.
Cancellable expired hops allow at most two seconds for actual cancellation
acknowledgement after cleanup before last-resort recovery; this applies only to
an already-failed transport and never to healthy work or job eligibility.

Full upstream batches retain their existing sizes. Small, independent page-one
issue-comment, status and reaction histories publish in transactions bounded by
eight members, 256 KiB of prepared data and 128 rows. Partially filled chunks run
immediately; oversized, paginated and coupled thread results use the individual
path. Preparation and staging remain outside the writer. Each member has its
own consumable input/cache, sharing transaction revisions and the change journal.
Leases are checked under the writer; a newer webhook generation can still publish
safely and leave its new repair due. Committed publication and deferral/routing
bookkeeping release only their own key/token leases atomically.

If non-publication work is actually queued on the writer, publication ends at
the next whole-history boundary and immediately queues the prepared remainder
through the existing FIFO lane. Each admission publishes at least one owned
member when one remains, skipping stale leases without an empty intermediate
commit. This changes chunk size without a wait, admission gate or queue reorder.
The protected `grouped_publication` health counters record committed admissions,
members, maximum members and queued-work yields since instance startup. They
are best-effort diagnostics, include refreshes of complete histories and can
undercount uncertain commits; they are not a missing-history drainage ledger.

A confirmed healthy member-data rollback permits one individual replay from
fresh input. Fences, backend failures and uncertain commits use durable recovery;
they do not trigger a replay loop or one connection attempt per remaining result.
Unclassified failures retry only the attempted chunk; untouched members retain
their attempts and deadlines. Adapter-classified backend failures retain the
established unfinished-group exponential retry, avoiding one costly backend
failure per tiny chunk under a persistent timeout. Confirmed member-data rollback
takes precedence over backend classification and still isolates healthy siblings.
Committed or deferred outcomes remain protected by key/token checks; failed
cleanup retains ordinary lease-expiry recovery. Completion metrics merge after commit; an uncertain commit
can undercount them, so fixed durable coverage remains the acceptance evidence.
Unsettled failed-tail members are excluded from leader/companion selection for
the rest of that alarm turn. Already committed new generations and API transitions
remain eligible. Next-alarm calculation excludes immediately due failed tails,
while retaining future retry/lease deadlines and earlier incoming alarms. A
failed tail cannot repeatedly refetch in the same turn or drive its own 100-ms
alarm loop. Existing cron/tick/retry continuation starts a fresh turn; no
persisted cooldown or new timer is added, and unrelated work remains eligible.
Compatible quota/routing/retry bookkeeping also uses bounded bulk statements,
preserving per-member deadlines, attempt increments and wait reasons. This changes
transaction cost, not the quota owner's decisions. A failed bookkeeping commit
retries its captured decision once, preserving capacity semantics and the exact
deadline. If its cause is a backend failure, the same recovery admission applies
ordinary backoff to the still-owned tail after saving those exact decisions. See
[publication measurements](PUBLICATION-PERFORMANCE.md).

Compact surveys immediately include exact-head commit statuses received by webhook,
even before the first full status collection is hydrated. The per-PR
`statusCheckRollupCoverage` field distinguishes `webhook_observed`, `complete`, and
`unavailable`. Newer contexts override older snapshots, including failures; unrelated
head SHAs never contribute. This does not declare complete comment histories or
change the coverage gate on full status queries. Public surveys remain read-only
and never wait for GitHub or hydration. Authenticated surveys also return stored
facts without awaiting per-PR dependency scheduling. The existing maintenance owner
backfills missing open-head coverage, and selected-PR reads register real demand
through their normal path. Survey validators include a representation
version so old empty-status responses cannot survive deployment through a 304.

`RECONCILIATION_SETTINGS` is an optional JSON variable with `concurrency`
(default/max 4), `dispatches` (default 16, max 100), and four positive `weights`
(default `[8,4,2,1]`). Legacy `launch_ms` values still load and appear in settings;
the elapsed launch window is retired and does not impose a cooldown. Settings
affect background reads only. Health includes lane eligibility, oldest requested age,
repair arrivals/completions/cancellations, wait reasons, requested latency p95,
and measured cost/latency by query shape and batch size.

Repair publication releases buffered staging text as it decodes pages and drops
its decoded inventory before preparing dependent jobs. PostgreSQL publication
cache groups contain at most 128 rows and 2 MiB each of old body bytes and new
serialized string storage (allowing one oversized row). Old body sizes determine
the groups before bodies are fetched, including compact listings over large
stored detail rows. Membership is decided from the final stored resource state.
Follow-up jobs are deduplicated once and processed in groups of at most 512,
reading only IDs, states, membership and scheduling fields. They do not reload
PR bodies or nested job cursors. All writes remain in the same transaction.

These limits describe PostgreSQL cache-group inputs. Decoded inventory and
objects used for merging or serialization also consume memory.

The SQLite publication fixture records process memory, a pre-refresh baseline,
and Node/V8 heap-limit metadata. It runs with a 96 MiB Node old-space flag without
forced garbage collection. A historical CI run with that flag sampled
140,267,192 bytes (133.8 MiB) of Node heap usage. Process-wide samples can include
startup allocations and uncollected garbage; Worker-isolate capacity requires
separate runtime evidence. The
[publication evidence](validation/publication-memory-native-2026-10-20.json) also
records native `recent_prs` collection/job completion observations. Those may
follow an unchanged response and do not establish full publication or measure
isolate memory usage.

For an isolate-reset investigation, temporarily set `RECONCILIATION_TRACE` to
`"true"`. Background alarm and publication stage logs contain only the backend,
operation, page number, and start timestamp. They exclude query arguments, keys,
cursors, credentials, and payloads. Tracing is disabled by default; remove the
variable after collecting the diagnostic trace.
Set it in the selected environment's Wrangler `vars` and deploy; changing the
variable restarts the object. Traces include aggregate row, repair and staged-character
counts. `publication_applied` precedes commit; only `refresh_committed` confirms
the transaction completed. Background storage work can continue after
`alarm_complete`; its completion is recorded separately as `storage_prepared`.
An opaque random `trace` correlates stages of the same job object within a
dispatch, including concurrent jobs with identical operation/page metadata.
`publication_encode_pages` records the staged size before the encoding scan.

## Synchronous PR correction

Authenticated consumers can report a selected-head contradiction with `POST /v1/refresh-pr`
and `{repository, number, expected_head, observed_head?}`. The service coalesces concurrent
requests for the same PR, performs one installation-owned full read, and commits the canonical
PR, survey inventory and affected coverage before reporting `outcome: refreshed`. The same
transaction re-derives the PR's survey review facts from its stored comments. If the
stored head already differs from the reported expectation, `outcome: already-changed` returns
that committed record without claiming a new validation. Re-select work from current facts;
a successful refresh does not prevent a later push.

The response waits for the read and committed publication outcome; there is no separate
refresh-response deadline. Existing transport and database failures remain explicit.
Unavailability includes a millisecond
`retry_at` in the body, never a `Retry-After` header. Clients must keep that deadline separate
from discovery-wide cooldowns and continue other work. Ordinary reconciliation retains the
retry obligation; no acknowledgement, disputed state or manual reset is required.

Non-head PR webhooks patch only their changed fields. Targeted full reads can correct a
misleading PR source timestamp, but newer stored inputs supersede an in-flight read. Such
reads re-arm with a fresh start and no validator rather than falsely advancing verification.
PR writes invalidate saved targeted ETags; an automatic one-time validator reset recovers
older poisoned records. Head corrections invalidate affected cached PR queries and aggregate
survey grace entries without decoding unrelated histories.

## PostgreSQL CI budget and timings

`npm run test:postgres` runs the contract suite against isolated test credentials,
with `POSTGRES_TEST_CONCURRENCY` test files (default two) running concurrently. Each
fixture creates and removes its own database schema, and the tests exercise real
database connections and SQL requests, so end-to-end time against Neon depends
strongly on runner-to-database latency. The `github-state-postgres` workflow runs
it in two places:

- Pull requests that change `services/github-state/` (or the workflow) run it
  against a disposable PostgreSQL 18 behind Neon's own proxy, started by
  `scripts/local-neon.sh` with the roles in `scripts/local-neon.sql`. The driver
  and connection code are unchanged: the proxy answers for a `*.neon.tech` test
  hostname on the runner. This needs no secrets, so fork pull requests run it too.
- Every `main` push runs it against the isolated Neon test branch, with a 60-minute
  limit. Only this run checks Neon itself: its compute and connection limits, its
  real role grants and settings, and the network between GitHub and Neon.

CI keeps the normal console reporter and also uploads per-test durations in the
`postgres-test-results-<run>-<attempt>` JUnit artifact, retained for seven days.
To produce the same report locally, set `POSTGRES_TEST_REPORT` to an output path.
The report does not change test concurrency or failure handling. An interrupted
run may leave an incomplete report; console transaction telemetry still records
connection and SQL-phase times up to cancellation.

## Client behavior

Authenticated consumers may send `X-TauCeti-Observe-Only: true` to use the
existing observation-only query path without the public query rate limit.
Authentication and repository scope still apply. These reads do not create
repair demand or revive dormant verification; consumers can request bounded
repair separately through an ordinary authenticated query when coverage is
missing. Cached selected-resource responses expose
`X-TauCeti-Checked-Revision`, the boundary through which their unchanged evidence
was revalidated. The JSON representation and ETag remain unchanged. Inventory
grace responses do not claim a newer verified boundary.

Clients request the newest available service data, including conditional reads.
They do not impose an age threshold or validate with GitHub before spending.
Unavailable coverage, invalid client credentials, or failed transport uses the
existing direct facade. A shared circuit breaker bounds repeated outage probes.
Healthy pagination can exceed the initial five-second outage interval; each
request and stalled interval remains bounded. Partial histories never become
empty results. The direct facade and service share the field/route catalog in
`tauceti_worker/github_catalog.json`.

Worker surveys use a materialized, roadmap-filtered fact snapshot instead of
fetching every PR's full comment histories. The scheduling cascade remains in
the worker for full service-outage fallback. See [compact surveys](../../docs/compact-surveys.md)
for scope rules, per-history coverage, migration, telemetry, and cross-language
contract tests.
The v1 response keeps `review.markers` as an empty array for existing clients.
Coordination comments and claims in older cached projections do not populate it.
Survey ETags include a representation tag so an older markerless cached response
is replaced once, after which ordinary conditional reads return 304 again.

```toml
max_open_prs = 128
github_state_url = "https://github-state.taucetiproject.org"
github_state_token_file = "/home/kim/.config/tauceti-github-state/client-token"
```

The cutoff defaults to eight and must be a positive integer. Read-policy
configuration changes wait for an idle round boundary; they must not interrupt
paid sessions. Direct quota failures retain publication intents privately,
including copied body files, so replay does not repeat paid authoring. Ambiguous
creates reconcile with GitHub before replay; opaque ambiguous mutations remain
pending rather than being blindly duplicated.

Shared host snapshots of TauCetiRoadmap refresh hourly and review references
every fifteen minutes. These are immutable, self-contained read-only checkouts
with leases for active users. A fetch failure can reuse the existing snapshot.

## Operator commands

Registration forms already contain the organization, webhook URL, read
permissions, and subscriptions. Register production and test separately:

- https://github-state.taucetiproject.org/setup/register
- https://github-state-test.taucetiproject.org/setup/register

Exchange the one-use manifest code on stdin. Credentials stay under the private
`~/.config/tauceti-github-state[-test]` directory. Node converts GitHub's RSA key
to PKCS8 when system OpenSSL is unavailable. `finish-exchange` can recover from
a conversion failure without consuming another registration code.

```sh
python3 services/github-state/scripts/setup.py inspect --environment test
python3 services/github-state/scripts/setup.py deploy --environment test
python3 services/github-state/scripts/setup.py bootstrap --environment test
```

`inspect` discovers the installation and checks its permissions and selected
repository using App authentication. Deployment provisions resources
idempotently and uploads secrets without printing them. Wrangler keeps remote
variables, so later code deployments preserve the App and allowlist settings.

```sh
cd services/github-state
npm ci
npm test
npm run test:publication-memory
npm run deploy -- --env test
npm run deploy -- --env ''
```

`POST /v1/activity` also derives Lean LOC from complete cached PR file lists,
checking immutable file URLs against the PR's head/base and header totals.
Derived counts are cached by PR head/base and file-collection revision, with at
most 32 uncached computations per request. It reads stored resources only: no
client demand, upstream request, repair job, or closed-PR polling is created.

`/healthz` is public and exposes only service identity/version. `/v1/health`,
`/v1/query`, `/v1/query_batch`, and `/v1/changes` require a repository-scoped
client token. Valid credentials querying an unavailable repository scope get
a structured `status:unavailable` response with no data, so that scope cannot
poison outage handling for supported repositories. Invalid credentials still
return 401. `/admin/bootstrap`, `/admin/storage[/...]` and `/admin/ingress[/...]` require the separate admin credential.
Installation tokens and private keys never reach clients.

`allow_observed=true` remains accepted on `workflow_jobs` queries for protocol
compatibility, and other operations still reject it; the answer is
`not_mirrored`.

The test environment enables `/admin/reference`: a protected, uncached
catalog-only read through its installation quota owner. It requires the admin
token and `REFERENCE_READS=true`; production disables it by default. Reference
reads share test accounting and quota reservations, and never repair the test
mirror before comparing it. No arbitrary API paths or queries are proxied. Catalog-generated measurement
batches (up to 100 aliases and twenty initial review threads) use this same
owner, returning only cost/latency/overflow summaries. `measure.py` no longer
mints an independent installation token or spends quota outside that owner.

### Pausing and resuming the test deployment

The test deployment (`tauceti-github-state-test`) is paused while no migration
or release rehearsal needs it. Run continuously, it cost about $70 a month in
Worker requests and R2 operations, almost all of it from the test App's
webhooks for every TauCeti event. It was paused on 2026-11-25 by:

- detaching the `github-state-test.taucetiproject.org` custom domain, so the
  test App's webhook deliveries fail at GitHub and never reach Cloudflare;
- clearing the test script's cron schedule and removing the Worker consumers
  of `tauceti-github-state-test-events` and its dead letter queue;
- stopping and disabling the `tauceti-github-state-shadow` user unit on
  chungus2, which compared the two mirrors every five minutes.

**Do not suspend or uninstall the `tauceti-github-state-test` App to pause
this deployment.** TauCeti CI mints installation tokens from the same App
(`pr-build / sandboxed-build`, "Select CI API credentials" and "Refresh CI
reporting credentials"), so suspending its installation fails every PR build.
For the same reason, leave the App's webhook settings and credentials alone.

The Worker script, its secrets, its Durable Objects and the
`tauceti-github-state-test` R2 bucket are kept. The paused script has no
route, cron or queue consumer. Durable Object alarms that were already
scheduled can still wake retained objects until their repair work runs out,
so confirm with the GraphQL Analytics API that the script's requests and the
bucket's R2 operations have fallen to near zero. The production Worker
(`tauceti-github-state`) is unaffected.

To resume, from `services/github-state` on current `main`:

1. `npm ci && npm run deploy -- --env test` restores the custom domain, the
   cron trigger and both queue consumers from `wrangler.jsonc`. Check that its
   output names `tauceti-github-state-test`, never `tauceti-github-state`.
   Webhook deliveries resume once the domain resolves again.
2. Webhooks sent during the pause failed and GitHub does not retry them, so
   the mirror is stale. Failed deliveries can be redelivered manually for
   three days, which may suit a short pause.
   `python3 scripts/setup.py bootstrap --environment test` re-enqueues the
   repository inventories over the retained state; it does not reset the
   mirror or wait for completion. A rehearsal that needs a clean, complete
   source should start from a fresh test import (see the
   [migration runbook](../../docs/github-state-migration.md)) and check
   coverage before relying on it.
3. If the comparison sampler is wanted again, run
   `systemctl --user enable --now tauceti-github-state-shadow.service` on
   chungus2.

### Retiring a repository

Removing a repository from `ALLOWED_REPOSITORIES` is not enough to stop it: its
retained object keeps its stored configuration and alarms, and its repair jobs
reschedule themselves. List it in `RETIRED_REPOSITORIES` (in `wrangler.jsonc`,
by name or id) instead and deploy. A retired repository leaves every
configured-repository lookup, so `/v1` reads answer `repository_unavailable`,
its webhooks are ignored, the cron skips it and raw-delivery reconciliation
passes over its retained deliveries. Its object cancels its pending alarm when
it next fires, schedules no others, and answers `410 repository_retired` to
everything except `/health` and `/storage/summary`; the installation scheduler
refuses its reads. An object still running the previous version may finish
work for a few minutes after the deploy. Its SQLite data and canonical R2
resource blobs are kept; its temporary pages and raw webhook bodies expire
under the ordinary retention rules.

To bring it back, set the entry's list to `[]` (or remove the name) and deploy;
because of `keep_vars`, deleting the variable would leave the deployed value in
place. The next cron tick wakes the object, which resumes from its retained data,
and delta reconciliation catches up the webhooks it missed.

Production retires `TauCetiProject/TauCetiRoadmap`. Its only reader, the
worker's intentions board, reads GitHub directly.


## Measurements and worker rollout

Service measurement commands remain in `scripts/measure.py`, `measure_surveys.py`,
`measure_capacity.py` and `observe_reconciliation.py`.
`npm run benchmark:history-demand` compares a full baseline source snapshot with
the current implementation on isolated PostgreSQL schemas. It measures cache-miss
responses, durable demand, fixed-cohort repair and companion claims; upstream
responses are fixtures and it makes no GitHub requests. See
[the method and results](HISTORY-DEMAND-PERFORMANCE.md) for scope and limitations.
The example worker's process-manager rollout and shadow commands live in
[TauCetiWorker/services/github-state/scripts](https://github.com/TauCetiProject/TauCetiWorker/tree/main/services/github-state/scripts).
Downstream deployment and credential setup are documented in the
[manual](../../docs/project-setup.md#github-state).

The [migration source runbook](../../docs/github-state-migration.md) describes
S2's supervised export/import, exclusive write switch, production gates and recovery protocol.
Source verification does not select PostgreSQL or constitute a release receipt.

### Shared runner-capacity discovery

`GET /v1/runner-capacity?repository=OWNER/REPO&namespace_cap=20` requires an existing client token
authorized for that configured repository. Its installation owner performs one
bounded organization inventory and shares the result for 145 seconds, coalescing
concurrent requests. It counts running GitHub-hosted jobs, excluding Namespace
and self-hosted labels, across the repositories visible to the installation.
The current deployment organization has only public repositories. Adding private
repositories requires granting the installation visibility to those repositories.

The response includes `complete`, `organization`, `busy`, `observed_at`, `retry_at`,
and refresh request counts. This is an advisory observation, not a reserved slot
or an atomic snapshot. Missing running-inventory pages or quota rejection produce
HTTP 503 with `complete:false`. Failed refreshes are cached for 145 seconds (or a
longer instructed cooldown). Routing version 2 also reports a complete observed
inventory of queued/running Namespace build jobs and queued fleet targets.
Picker, recovery, publication, and finalizer control jobs are excluded from the
build count.

Queued discovery inspects jobs as each workflow page arrives, starting with
repositories and workflows already using Namespace, with older runs first on each
page. Batched GraphQL check-suite reads supply fresh queued/running job IDs and
execution states. Completed attempts are filtered upstream and cannot inflate the
live-inventory pagination or query batch size.
Only immutable job labels and already-assigned runner identities are reused from
a compact SQLite cache. A new job ID (including a matrix expansion or rerun)
requires fresh REST details. Fresh check-run execution states and immutable routing
labels identify the running pool without refetching a newly assigned runner's
identity. Missing or paginated check-suite data uses ordinary REST discovery.
Completed REST job receipts cannot be resurrected by a delayed check-suite status.
Inactive metadata entries expire after an hour; cached metadata is never an
activity count. Parallel GraphQL batches request at most 100 suites and 200 job
nodes each to bound latency and point cost under the same three-request gate.

Large queued listings use overlapping creation-time ranges instead of shifting
offset pages. Their split instant belongs to both children, avoiding sub-second
boundary gaps; job IDs deduplicate overlaps. An overfull single second or missing
creation metadata remains explicitly unknown.
Discovered split timestamps (at most sixteen per repository) persist for an hour
of inactivity. Later scans read those ranges in parallel instead of locating the
same older pages through a serial chain. These are search hints only: each scan
freshly reads the whole overlapping partition, including both unbounded ends,
and subdivides any newly overfull range. No coverage or activity is cached.
Fresh leaf counts merge sparse neighboring ranges and remove all splits when a
queue drains, so old bursts do not permanently multiply listing requests.

Discovery has no separate per-pass or rolling-hour request allowance. It uses
actual shared installation quota accounting, the provider's secondary cooldowns,
and the existing core/GraphQL reserves. Old cached allowance failures are ignored
on upgrade without discarding immutable job labels or search boundaries.
Normal refreshes target 145 seconds from the running observation. A routing
request starts one background refresh early enough to allow the previous measured
scan duration before that point. Other callers immediately reuse the existing
observation while it remains within the client's unchanged 150-second freshness
window. The returned timestamp is never advanced; response validity ends at that
observation's true freshness boundary. Cold or expired callers await the shared
refresh. Cached-only reports never start a scan.
Queued repositories and range branches progress concurrently under one global
three-request gate, including when only a few Namespace slots remain. Saturation
still stops discovery and drains reads already in flight. Snapshot freshness is dated when running discovery begins,
so queued discovery cannot make an old running count appear current. Snapshots expose elapsed time and the running-inventory
request subtotal to distinguish request exhaustion from slow provider responses.

Discovery stops after observing at least the requested `namespace_cap` distinct
Namespace builds, or when provider allowance or inventory completeness prevents continuing. The positive integer target
(default twenty, maximum 10,000) follows the picker's configured admission cap.
One organization snapshot is shared across targets: a complete inventory answers
all caps, a sufficient lower bound answers smaller caps, and failures share one
cooldown. Only a larger cap needing more evidence upgrades discovery; that
larger target remains in use after cache expiry so mixed caps do not multiply
refresh scans. All scans serialize under the same installation quota budget. Incomplete queued
discovery preserves the complete running GitHub count as routing version 1,
plus `namespace_busy_lower_bound`, observed `queued_fleet` reservations, and
`placement_unavailable`. Distinct job IDs
are counted once, and completed pages remain useful if a later page fails.
All counts are advisory observations over the scan window. A lower bound at or
above a picker's cap is evidence of saturation. Legacy offset-based queued
pagination stays partial, because starting workflows can shift between pages. An incomplete
count below that cap does not establish spare capacity: the picker continues
through its configured destinations and native GitHub fallback. Logs show the
lower bound, inventory coverage, cap state, and partial-scan reason.

Refresh uses existing installation quota accounting, honors secondary cooldowns,
leaves at least 1,500 core requests for repository work, and shares the installation
provider accounting with other operations. Brief request-slot
contention yields within each request's acquisition window rather than invalidating the snapshot. At most three reads run simultaneously; individual requests retain their existing timeout. There is no alarm, CI event storage, or new polling task.

Pickers without a configured shared service retain bounded direct discovery.
Shared-service failure or partial coverage never fans out into a direct scan
from every picker. Visiting ordinary reports/status does not invoke capacity discovery.

Capacity discovery has no independent pass cutoff. The existing three concurrent
reads and actual shared provider quota controls still apply.
A picker may stop waiting on its HTTP request; the installation object retains
the shared scan with `waitUntil`, so a complete result can serve later pickers.
Freshness checks and incomplete-inventory handling remain in force.
