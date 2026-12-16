# Production metrics performance

Measured 3 December 2026 on annotator-tool-amc (IRIS 16: 39,092 tasks and 110,973 scored source pairs). The service measurements use real PostgreSQL, read-only repeatable-read transactions, and no synthetic production writes. They exclude browser/WAN latency.

| Measurement | Time |
| --- | ---: |
| Original complete metrics calculation | 63.412 s |
| First optimization | 11.434 s |
| Final optimized calculation | 6.337 s |
| Final repeated calculation, without response caching | 7.274 s |

The first comparison returned identical metric sections on one database snapshot. The final projection/normalization comparison also returned identical sections on a repeatable-read snapshot; that comparison used the already-verified native exact distance in the reference path to avoid another long CPU-bound run. Generated-at timestamps, idle minutes and elapsed session minutes are excluded from comparisons because wall-clock time advances. Exact distance is checked against an independent full-matrix oracle; normalization is checked against the original implementation over Unicode samples.

## Changes

- Exact word/character Levenshtein distance uses RapidFuzz without cutoffs or approximate matching. Normalization preserves NFKC, case folding, punctuation and whitespace semantics. See the [official distance documentation](https://rapidfuzz.github.io/RapidFuzz/Usage/distance/Levenshtein.html).
- One read-only task projection replaces duplicate ORM task loads. Transcript variants use one scoped column query instead of many select-in batches. Empty PII/masking arrays avoid JSON decoding while populated historical values remain included.
- Audit and status reads fetch only actor, task, status and timestamps. Indexed task subqueries replace a bind parameter for every task. Security totals aggregate in PostgreSQL rather than loading every security event and its payload.
- A bounded process-local snapshot cache holds at most 32 organization/filter combinations for 15 seconds. Same-key requests share one computation. Authentication, account activation, session replacement, role and organization access are checked before every cache lookup. Errors are not cached. Set `METRICS_SNAPSHOT_TTL_SECONDS=0` to disable; allowed range is 0–60 seconds. Each worker has its own cache. The response's existing `generated_at` and UI Updated timestamp identify the snapshot age. Cached user activity/metadata can also be up to this age.
- At most two admin metrics requests enter the database dependency path together. Additional reports wait asynchronously, leaving the remaining normal database admission slots available for annotation requests. Admission expiry returns retryable 503. Cancellation releases both semaphores.
- Obsolete browser metrics requests are aborted on filter/organization changes and unmount. A 30-second deadline ends stalled requests, including stalled session refresh. The page offers an explicit retry and distinguishes loading/unavailable task counts from an empty result. No automatic annotation-write retries were added.

## Database and deployment

The production queue/navigation migration `20260905_0026` and its indexes were already present. These changes require **no new database migration** and do not alter annotation records, permissions, assignments or metric definitions. No VM/PostgreSQL restart is required. Backend code and dependency staging, spare-port verification, frontend production build, cutover and post-deploy timings are documented below once verified.

## Validation

The regression suite checks query count and absence of historical JSON payloads, unchanged error-rate/productivity semantics, cache scope/expiry/coalescing/failure, authorization after cached results, admission capacity/cancellation, frontend timeout/retry/abort behavior, and existing dataset navigation. Local production frontend build passed. Production capacity still depends on dataset size, hardware, other workloads and worker count; a single measured organization is not an unlimited capacity guarantee.

## Verified production deployment

Deployed application commit `50a8bda57a3179ae7f2f1ecc5b943de96390667e` on 3 December 2026. Source is committed and pushed on `codex/metrics-performance-deploy`. The frontend was also built on the Linux VM using the existing Linux dependencies and correct public API URL. Both candidates were validated on loopback spare ports before cutover; temporary candidate services were stopped afterward.

Production HTTP measurements from the VM through the public HTTPS endpoint:

| Check | Observed |
| --- | ---: |
| Full IRIS16 metrics, cold snapshot | 7.695 s |
| Same metrics, warm snapshot | 21.25 ms |
| Task pagination during concurrent filtered metrics | 84.8–311.9 ms |
| People Activity endpoint | 390.2 ms |
| Login/tasks/metrics/people/upload documents plus all linked JS/CSS | 156–189 ms each |

All 12 requests in the mixed workload returned 200. Four simultaneous same-filter metrics requests shared the snapshot; eight queue requests included pages 1, 200 and 1500. These are bounded service/HTTP checks from the VM, not browser-WAN timings or a broad capacity certification. All inspected frontend assets returned 200. A read-only live navigation check covered 20 pending cases and confirmed all 20 next cases remained with the same organization, upload job, assignee and pending status.

188 backend tests passed, 2 existing skips; 161 frontend tests passed. Local and Linux production frontend builds passed. Public login and health returned 200. The browser was signed out, so authenticated browser interactions were not revalidated; authenticated production API requests and the frontend component tests passed. No persistent credentials were created, no passwords were changed, and no existing annotation writes were submitted by these checks. API verification used short-lived signed tokens for the existing admin session without replacing that session.

The backend now runs as the enabled `annotation-backend.service` from `/opt/annotation-backend/current`, replacing the legacy terminal-launched development reloader. The prior runtime environment and application `.env` were preserved in private files. Dataset storage and the existing Python environment remain on `/mnt/amc-data`; the application source and RapidFuzz dependency are on local disk. PostgreSQL was not restarted (postmaster start remained 20 July 2026); the VM was not restarted. Application processes were gracefully replaced during deployment. No service warnings were recorded in the final journal check.

Active backend/frontend release directories end in `20261203-50a8bda`. Retained backend rollback source: `/opt/annotation-backend/releases/20261203-legacy-f1071e6`; retained frontend rollback: `/opt/annotation-frontend/releases/20261201-recovery-f1071e6`. To roll back, atomically repoint the relevant `current` symlink to the retained release and restart only its application service. Do not restart PostgreSQL or the VM. Validate `/health`, `/login`, authenticated API data and browser behavior after a rollback. The backend launch script resolves `current`, so its source, environment and vendor paths follow the rollback target together.

Raw metadata-only evidence: [production measurement JSON](admin-metrics-production-20261203.json). This file contains no transcripts, audio, passwords or access tokens.
