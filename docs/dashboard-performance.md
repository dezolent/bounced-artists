# Authenticated overview benchmark

Run from the checkout with the test settings, default loopback PostgreSQL 18,
Python 3.14 and Docker Desktop. No live profiles or production database are used.
The dedicated test creates a test database and synthetic data and runs ANALYZE
there. It never reads .env. Start the existing development DB first.

```sh
docker compose --env-file /dev/null --profile queues up -d db dashboard-cache broker
DJANGO_SETTINGS_MODULE=config.settings.test DASHBOARD_SNAPSHOTS=0 .venv/bin/python manage.py test scripts.benchmark_dashboard
DJANGO_SETTINGS_MODULE=config.settings.test DASHBOARD_SNAPSHOTS=1 .venv/bin/python manage.py test scripts.benchmark_dashboard
DJANGO_SETTINGS_MODULE=config.settings.test DASHBOARD_SNAPSHOTS=1 DASHBOARD_CACHE_URL=redis://127.0.0.1:56380 .venv/bin/python manage.py test scripts.benchmark_dashboard
```

The first row below was measured before editing application code. To reproduce it
use the same benchmark script against the original checkout. Turning reads off
in the new checkout retains bulk artwork and credit loading. Each run uses the
same fixture shape, authenticated Django client and test settings including DEBUG.
The fixture has two artists, shared identity, revisions and aliases, a missing
counter, 32 credited recordings with fallback release art, 5,799 source records
and 11,434 observations across 36 UTC dates. UUIDs are generated per run.
Values are milliseconds. After one warm-up we measured 20 requests including
rendering and session middleware. P95 is the 19th sorted sample. SQL is summed
driver execute time, excluding fetch/ORM/template work. Repeats count identical
parameterized query text beyond the first occurrence in the final sample.

| Read path | Median | p95 | Median SQL | Calls | Repeats |
|---|---:|---:|---:|---:|---:|
| Original /app/ | 432.89 | 455.07 | 245.87 | 53 | 28 |
| Snapshot /app/ without Redis | 47.54 | 52.23 | 13.51 | 19 | 0 |
| Snapshot /app/ with Redis | 47.83 | 51.14 | 13.53 | 18 | 0 |
| Authorized snapshot without Redis | 2.40 | 2.61 | 1.22 | 3 | 0 |
| Authorized Redis hit | 2.24 | 2.53 | 0.92 | 2 | 0 |

First reads took 3.11 ms from PostgreSQL and 6.91 ms filling Redis. Redis
saved one query. The one-millisecond p95 difference is within local run variation.
EXPLAIN ANALYZE with buffers on the old request showed Unique over observations
(163 current rows, 252,728 shared block hits, 104.18 ms and 4,832 history rows,
210,224 hits, 87.63 ms), a 32-row audio selection (~12 ms) and source aggregate
(~11 ms). No history scans remain on the snapshot request. Its snapshot lookup
returned one row in 0.007 ms on this small dataset. The existing unique scope
index suffices. Counts remain live and scoped. The independent Insights list
retains 24-row paging and scoped metric queries. The benchmark covers the overview,
not Insights, real network latency, concurrent production load or a browser paint.
It does not reproduce or explain all of the historical Railway response time.

## Offline collection timing

```sh
DJANGO_SETTINGS_MODULE=config.settings.test .venv/bin/python manage.py test scripts.benchmark_collection
```

An offline YouTube adapter supplied 24 video details across two pages with no
network delay. One run took 1,056.81 ms wall time. The job measured 1,032 ms,
including 1,018 ms in validated persistence. The invocation made 30 simulated
requests and saved 30 rows, with 1,557 SQL calls spending 608.80 ms in driver
execution. This deliberately isolates write cost and demonstrates why bounding
HTTP attempts alone cannot bound elapsed time. It does not measure production
request latency or diagnose the cause of a particular historical timeout.
The fixture preserves validation, transactional saves, metric revisions and
review creation. Larger real profiles still require monitoring and batching.
