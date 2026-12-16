# Dashboard performance and capacity

The queue now loads only the fields displayed on a page, uses indexes that match organization/assignee/status ordering, and limits concurrent JSON API requests before synchronous database dependencies run. Search typing is debounced for 300 ms and obsolete browser requests are aborted. A stalled queue request ends after 30 seconds with a retry button that preserves the filters. Annotation writes are not automatically retried by this change.

## Reproduction and results

Measured on September 5, 2026 against disposable local PostgreSQL 16.15, Python 3.14.3, FastAPI 0.136.0, Starlette 1.0.0, and SQLAlchemy 2.0.49. The fixture has 12,000 tasks assigned to one synthetic annotator, half in progress and half completed. Each row contains a transcript, original source data and 500 alignment words. Requests alternate between page 1, page 480, a deep status-filtered page and a substring search. This models concurrent requests against a large assigned queue, not 64 separate annotators.

| Workload | Before | After |
| --- | ---: | ---: |
| 16 concurrent requests, 160 total: p95 | 283.15 ms | 104.49 ms |
| 16 concurrent requests: throughput | 68.56 req/s | 191.65 req/s |
| 16 concurrent requests: successes | 160/160 | 160/160 |
| 64 concurrent requests, 320 total: p95 | 20,174.44 ms | 337.62 ms |
| 64 concurrent requests: successes | 134/320 | 320/320 |
| 64 concurrent requests: elapsed | 61.377 s | 1.671 s |

The before/after comparison uses the in-process ASGI transport with real PostgreSQL. The baseline restores the queue query and authentication code from commit `27434a3`, disables request admission, and omits the new indexes. The 64-request comparisons use the same 5 persistent + 10 overflow connection budget and 10-second pool wait. This is a controlled reproduction of the prior request path, not a measurement of the deployed service.

A separate check over real localhost HTTP to Uvicorn completed **320/320 requests at concurrency 64**, with **310.42 ms p95**, **212.64 requests/second**, and no failed responses. These local measurements exclude WAN latency, production hardware, reverse proxies, real audio traffic and other services. They are not a production capacity guarantee.

Raw results: [before](queue-before.json), [after](queue-after.json), [before burst](queue-before-burst.json), [after burst](queue-after-burst.json), [HTTP validation](queue-after-http.json). The retained [intermediate burst](queue-before-admission-burst.json) shows that query/presence optimization alone still failed under load; admission control was needed.

## Causes and fixes

- Queue queries previously fetched annotation JSON, full transcripts, original imported rows and unnecessary user fields, even though the response excluded them. Loading only displayed columns removes this transfer and deserialization work. A regression test requires three queue queries including serialization, preventing accidental per-row lazy loads. See [SQLAlchemy column loading](https://docs.sqlalchemy.org/en/20/orm/queryguide/columns.html).
- Every authenticated request updated and refreshed the user record. Presence writes now happen at most once per minute, with a conditional database update to coalesce concurrent processes. Authentication, session replacement, account activation and organization access are still checked on every request. Presence can be up to 60 seconds old; audit events and annotation saves retain their existing behavior.
- Under the 64-request burst, database connections were idle in transactions while worker threads waited to acquire connections. Asynchronous admission now queues JSON API requests before those synchronous dependencies consume worker threads. The per-process limit is the smaller of 32 and the connection budget. Admission/pool exhaustion returns HTTP 503 with `Retry-After: 1` instead of hanging indefinitely. Media streams are excluded from JSON admission so a long stream does not occupy a JSON slot; this benchmark does not validate mixed media saturation.
- Five composite indexes support organization/assignee/status page ordering and dataset navigation. The PostgreSQL plan for the deep filtered ID query uses `ix_tasks_queue_assignee_status` with a backward index-only scan. Ordering also includes task ID so ties remain deterministic.
- Search no longer issues a request per keystroke. Changing filters/pages cancels the obsolete browser request, and a manual retry reloads the same selection. Cancellation does not forcibly terminate a SQL query that is already running on the server.

## Deployment and scaling

Validation completed: **169 backend tests passed (2 skipped), 151 frontend tests passed**, and the production frontend build passed. Compose configuration, shell syntax and whitespace checks passed. Existing navigation tests still pass. UI tests now wait for the actual enabled controls/instructions screen before acting, without weakening their save or navigation assertions.

Apply migration `20260905_0026` once before increasing replicas, then deploy backend and frontend together. The PostgreSQL migration builds indexes concurrently to keep task writes available; see [PostgreSQL CREATE INDEX](https://www.postgresql.org/docs/current/sql-createindex.html). If a concurrent index build is interrupted, inspect `pg_index.indisvalid` and remove/rebuild only the invalid index before retrying: `IF NOT EXISTS` does not repair an invalid index. The migration was upgraded, downgraded and upgraded again against the disposable PostgreSQL database.

Backend configuration, exposed in Compose and `.env.example`:

| Variable | Default | Purpose |
| --- | ---: | --- |
| `DATABASE_POOL_SIZE` | 5 | Persistent connections per API process |
| `DATABASE_MAX_OVERFLOW` | 10 | Additional connections per API process |
| `DATABASE_POOL_TIMEOUT` | 10 | Seconds allowed for admission or connection checkout |
| `WEB_CONCURRENCY` | 1 | Uvicorn worker processes per API container |

Budget database connections across **replicas × workers × (pool size + overflow)**, plus background workers, migrations and operational headroom. More API workers also consume memory, including any per-process models. Keep CPU-heavy jobs in the existing worker service (`JOBS_INLINE=false`). Choose worker/replica counts from the deployed database's connection limit, memory and measured CPU; do not multiply these defaults blindly.

Validate dashboard/filter/page latency, 503 counts and connection usage on the deployed environment under its real peak concurrency. This change is local and has not been deployed. Exact counts and substring search are still computed live; much larger datasets may need further query-plan work or search indexes based on measured production traffic.

## Repeat the benchmark

Run from `apps/backend` with its Python dependencies activated. Use only a disposable local database named `speech_queue_bench`; the script rejects other database names and nonlocal HTTP targets. No production credentials or user data are needed.

```sh
docker run --rm -d --name speech-queue-bench -e POSTGRES_DB=speech_queue_bench -e POSTGRES_USER=bench -e POSTGRES_PASSWORD=local-benchmark-only -p 127.0.0.1:55439:5432 postgres:16-alpine
export DATABASE_URL='postgresql+psycopg://bench:local-benchmark-only@127.0.0.1:55439/speech_queue_bench'
export PYTHONPATH=.
alembic upgrade 20260803_0025
python scripts/benchmark_queue.py --seed --baseline --output ../../docs/performance/queue-before.json
python scripts/benchmark_queue.py --baseline --requests 320 --concurrency 64 --output ../../docs/performance/queue-before-burst.json
alembic upgrade head
python scripts/benchmark_queue.py --output ../../docs/performance/queue-after.json
python scripts/benchmark_queue.py --requests 320 --concurrency 64 --output ../../docs/performance/queue-after-burst.json
```

Wait for PostgreSQL readiness before migrating. Run baseline and improved workloads sequentially and keep other benchmark traffic idle. `--baseline` reads the original implementations from Git commit `27434a3`, so the historical comparison remains reproducible after committing these changes. For HTTP validation, start Uvicorn on a spare localhost port with the same database and add `--base-url http://127.0.0.1:8019`. Stop the temporary HTTP server and database after collecting results.
