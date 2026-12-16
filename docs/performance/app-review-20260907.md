# Additional application optimization review — 7 September 2026

These changes extend the existing dataset-navigation, page-selection and queue-performance work. All changes are local; nothing has been deployed. The review focused on shared authentication, audio delivery and admin metrics, where code inspection found additional costs under concurrent use.

## Implemented

| Area | Previous behavior | Change |
| --- | --- | --- |
| Token refresh | Concurrent JSON/download requests each refreshed an expired token. Late responses could overwrite a new login or restore a logged-out session. Any refresh error cleared the login. | Share one refresh attempt per expired session within the browser tab, reuse it for late 401 responses, verify stored credentials before writing/retrying, and clear credentials only for rejected authentication. A 10-second deadline aborts a stalled refresh and allows a subsequent retry. Temporary server/network errors preserve the login. |
| Audio database usage | Audit refresh and full-recording lookup left a transaction open while preparing/delivering audio. | Release the session after audit and required lookup, before resolving, combining or delivering files. Audit recording and full-recording access checks remain covered by tests. |
| Audio memory | A Range request read the entire requested range into one bytes object; `bytes=0-` could buffer an entire recording. | Stream local audio ranges with reads of at most 64 KiB, preserving range contents, status and headers. This bounds application read buffers, not total process memory. |
| Metrics comparison | Word/character edit distance calculated the full matrix rows even for identical or mostly identical transcripts. | Remove matching prefixes and suffixes before comparison and use the shorter remainder for the working row. Error counts are unchanged. |

## Evidence

- The six new refresh tests reproduced failures before the fix and now pass. They cover shared JSON/download refresh, late 401 responses, logout, replacement login, failed old refresh, temporary overload and stalled-refresh recovery.
- Both database-release tests fail against the original media route. With the fix, another connection can be acquired from a one-connection pool during audio preparation, and the audit event is persisted. Existing single-file/full-recording playback tests pass.
- Three range tests verify exact open-ended, bounded and suffix-range bytes and headers, bounded reads, and file closure after normal consumption. The old implementation buffered each range during response construction and failed these checks.
- Metrics distance is checked against an independent full-matrix oracle for all 961 pairs of binary strings up to length four, both as strings and lists. Additional cases cover long common context, insertion/deletion, Unicode and empty input. Existing metrics endpoint tests pass.
- Full validation: **181 backend tests passed, 2 skipped; 157 frontend tests passed; production frontend build passed; `git diff --check` passed.**

Synthetic comparison microbenchmark (median of three runs, original function from Git commit `27434a3`):

| Comparison | Before | After | Error count |
| --- | ---: | ---: | ---: |
| Identical text, 1,488 characters | 266.74 ms | 0.056 ms | 0 |
| Local correction, roughly 1,490 characters | 266.51 ms | 0.077 ms | 4 |
| Local correction, 205 words | 4.03 ms | 0.011 ms | 1 |
| Entirely different text, 500 characters | 29.03 ms | 28.93 ms | 500 |

[Raw measurements](metric-distance-20260907.json). This measures only the comparison function, not endpoint latency or production capacity. Completely different transcripts retain quadratic comparison cost.

## Remaining priorities

1. **Precompute or cache admin report metrics.** `MetricsService.get_admin_metrics` still loads all matching tasks and transcript variants and computes reports synchronously. The comparison improvement reduces common-case CPU work, but memory and repeated computation still grow with the report size. The next substantial change should compute per-task scores when transcript versions change and aggregate those scores, with explicit freshness and invalidation rules.
2. **Profile broad substring search and counts with production-sized data.** Task search uses leading-wildcard `ILIKE` over external ID and file location. Existing ordering indexes do not specifically index these substrings. Collect representative query plans before choosing text-search indexes and accounting for their write/storage cost.
3. **Validate combined queue, audio, upload and report traffic.** The earlier 12K queue benchmark and these isolated regressions do not establish mixed-workload capacity. Audio remains outside JSON admission; releasing its database session earlier reduces contention but does not impose a separate audio concurrency limit. Measure connection waits, memory, CPU, endpoint latency and 503 rates before selecting replica/worker counts.

Refresh coalescing applies within one browser tab. Cross-tab coordination and production mixed-workload testing were not added in this change. The earlier queue migration/deployment requirements remain in [the queue performance report](queue-performance.md).
