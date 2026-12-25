# Private dashboards, collection and reporting

These instructions describe a manual rollout. No production state was checked or
changed during implementation. Confirm current settings against the exact
[Railway resources](operations.md#railway-resources) before making changes.
The [benchmark](dashboard-performance.md) uses synthetic data.

## Local verification

Use the Python 3.14 virtual environment at the repo root. Make sure the local
Docker daemon is running. Leave production variables out of the shell.

```sh
.venv/bin/python -m pip install --require-hashes -r requirements.txt
docker compose --env-file /dev/null --profile queues up -d db dashboard-cache broker
make schema
make verify
DJANGO_SETTINGS_MODULE=config.settings.test CELERY_BROKER_URL=redis://127.0.0.1:56379/14 .venv/bin/python manage.py test scripts.smoke_queues
docker build -t bounced-artists:test .
docker build -t bounced-collect:test -f deploy/scrapers/Dockerfile .
sh scripts/smoke_images.sh
git diff --check
```

The test broker uses loopback only. Do not run the smoke task on an existing
queue. The image script creates a unique internal Compose network with disposable
PostgreSQL and Redis, no host ports, runs migrations/seeds, enables one synthetic
YouTube job, uses stub routes through the real supervisor, checks all six queues,
drains the workers and verifies same-day reuse in finite cron. It removes only
its own ephemeral containers. No production tokens are needed. For a dedicated
local development database, apply reviewed migrations with
`DJANGO_SETTINGS_MODULE=config.settings.local .venv/bin/python manage.py migrate --noinput`.
The test database is managed separately. Stop unused development containers with
`docker compose --env-file /dev/null --profile queues stop broker dashboard-cache`.

## Railway service settings

For the [six private scraper services](scraper-services.md), keep one daily
coordinator and follow the provider rollout separately. The following worker
settings describe the optional queue mode. Splitting providers requires no
new scheduler, cache, broker, web credential or database migration.

Use the existing Bounced Artists project, production environment, repo root build
context and same reviewed main revision for every service. Keep web and daily sync
in their existing region with the existing PostgreSQL volume. Use us-west2 for
new workers if PostgreSQL is still there. Only web receives public traffic.
The additional services below are proposed names. Create them only at an
authorized cutover. Never use a web start command for the supervisor.

| Service | Dockerfile | Start command | Replicas / initial limits |
|---|---|---|---|
| bounced-artists-web | Dockerfile | `sh scripts/start.sh` | Keep existing web settings and /ready/ |
| bounced-artists-daily-sync | deploy/scrapers/Dockerfile | `python scripts/self_hosted_sync.py` | One, cron `0 9 * * *`, restart Never |
| bounced-artists-collection | deploy/scrapers/Dockerfile | `python scripts/self_hosted_sync.py --worker` | One, 2 vCPU / 2 GiB, restart on failure |
| bounced-artists-analytics | Dockerfile | `sh scripts/queue.sh analytics` | One, 1 vCPU / 1 GiB, restart on failure |
| bounced-artists-beat | Dockerfile | `sh scripts/queue.sh beat` | Exactly one, 0.5 vCPU / 512 MiB, restart on failure |

Only web runs the pre-deploy command `sh scripts/predeploy.sh`. No public domain
or HTTP healthcheck on cron, workers, Beat, PostgreSQL or Redis. Allow at least
75 seconds for supervisor shutdown. It checks provider revisions and health on
loopback, sends TERM to Celery, waits up to 60 seconds then cleans process groups.
A failed provider health probe three times or an unexpected child exit fails
the process for Railway restart. A social source already unavailable at startup
is reported and skipped until the next restart. A streaming startup failure
still fails the supervisor. Use `python scripts/self_hosted_sync.py --health-check-only`
on a separate idle scraper container only. It binds the provider ports.

Use the existing production settings for DJANGO_SETTINGS_MODULE, DATABASE_URL,
DJANGO_SECRET_KEY, DJANGO_ALLOWED_HOSTS and DJANGO_CSRF_TRUSTED_ORIGINS. Preserve
the existing web R2 variables, domains, cookies and WEB_CONCURRENCY. Never copy
a Railway variable value into shell history or the repo. Keep Spotify, RapidAPI
and optional proxy settings on the collector only, as described in
[self-hosted scrapers](self-hosted-scrapers.md). The supervisor sets all loopback
URLs, revisions and ARTIST_SCRAPER_MODE. It does not pass Django, broker or cache
settings to providers. The collection child runs the existing offline verification
and idempotent job configuration before starting Celery.

| Variable | Services and behavior |
|---|---|
| DASHBOARD_SNAPSHOTS | Web. Default 0, use 1 only after parity. |
| DASHBOARD_CACHE_URL | Optional web-only dedicated Redis, separate host/port from the broker. Empty bypasses Redis. |
| CELERY_BROKER_URL | Private durable Redis for collection, analytics, Beat only. Use the Railway private service reference. |
| ARTIST_SYNC_MODE | Finite daily service uses cron. Queue services use queue. |
| ARTIST_DISPATCH_PAUSED | Analytics dispatcher reads this. Use 1 while staging or draining, 0 to dispatch. |
| ARTIST_CANARY_JOB | Analytics only. Optional one SyncJob UUID. Unset after canary. |
| ARTIST_SYNC_JOB_LIMIT | Analytics dispatch cap per tick, or finite cron start limit including follow-ups. |
| ARTIST_SYNC_REQUEST_LIMIT | Shared per UTC day in queue mode, per invocation in cron. Preserve the existing cap. |
| ARTIST_SYNC_JOB_REQUEST_LIMIT, ARTIST_SYNC_JOB_TIME_LIMIT | Per-profile requests including retries across cron passes and elapsed seconds per batch. Queued time capped at 400 seconds. |
| ARTIST_SYNC_SOCIAL_ROUNDS | Optional on finite cron only. Default 3 passes including the initial one. Set 1 to revert to a single pass. |
| ARTIST_SYNC_TIME_LIMIT | Whole finite invocation deadline. |
| ARTIST_SYNC_BATCH_ITEMS, ARTIST_SYNC_BATCH_PAGES | Social work per execution. Defaults 75 and 5 in queue, 750 and 50 in cron. |
| ARTIST_RECENT_DAYS | Prioritize recent dated items within each page. Default 28. Set 0 for provider order. Older and undated items remain pending. |
| COLLECTION_CONCURRENCY, ANALYTICS_CONCURRENCY | Start at 2 and 1. Both use prefetch 1. |
| REPORT_INGEST_ENABLED, GA4_READ_TOKEN, META_ADS_READ_TOKEN, META_GRAPH_VERSION | Analytics only. Leave disabled/unset until each account is authorized. |
| REPORT_MCP_ENABLED | Optional authenticated reporting tool on web. Default off. |

The broker needs a dedicated persistent volume, AOF, memory headroom, backups
and noeviction. A separate Redis database number on the same cache instance is
insufficient. Do not clear or evict broker keys. Cache loss is safe. Cache entries
expire after 120 seconds with 35 ms socket and connect timeouts, and only after a
current membership/staff and database publication check. PostgreSQL remains
authoritative. Statement triggers mark small shared projections dirty on committed
input changes, including bulk imports. Relevant revocations fail closed while
dirty. Invalidation is deliberately conservative across workspaces. Rebuilding
may be needed after unrelated edits. The next refresh reconciles missed or
interrupted work. No broker runs on a dashboard request.

## Ordered production steps

1. Before the owner pushes, pause automatic deployments of worker/cron services
   or otherwise serialize them. Verify a completed PostgreSQL backup, available
   storage and the restore procedure to an isolated destination. Record the prior
   web and cron revisions, cron schedule and paused jobs. Wait for active cron to
   finish. Do not replace the DB, volume, memberships, identities or credentials.
2. Keep snapshot reads and report ingestion disabled. In an isolated release
   shell from the reviewed web image run `python manage.py migrate --plan`.
   Expect analytics 0005_dashboard_snapshot, 0006_projection_invalidation,
   0007_private_reporting and provenance 0005_shared_budget, 0006_job_leases
   plus any separately reviewed earlier outstanding migrations. The trigger
   migration needs table ownership and a short low-traffic DDL window. The
   database also needs sufficient space for derived history. Stop on unexpected
   drift or lock contention. Let only the web pre-deploy hook run the deployment
   checks, `python manage.py migrate --noinput`, idempotent seeds and offline link
   verification. Confirm `python manage.py showmigrations analytics provenance`,
   `python manage.py migrate --check`, /health/ and /ready/ on the deployed web.
3. In that release's Railway shell, while ingestion is quiet, run the following.
   Replace the history dates with the required UTC/calendar range. Use the same
   switches with `--artist UUID` for a single workspace. Projection date filters
   select affected workspaces and preserve the whole current projection.
   History writes commit in weekly chunks. Rerun from the last unfinished week.
   The history command recomputes the following day's change too.

   ```sh
   python manage.py rebuild_dashboards
   python manage.py rebuild_dashboards --apply --resume
   python manage.py rebuild_dashboards --compare
   python manage.py rebuild_reports --since 2026-11-01 --until 2026-12-25
   python manage.py rebuild_reports --since 2026-11-01 --until 2026-12-25 --apply
   ```

   Every scope must compare equal. A mismatch or concurrent input change requires
   another `--apply` and comparison before cutover. Switch DASHBOARD_SNAPSHOTS to
   1 on web. Once the web deployment finishes, run
   `python manage.py rebuild_dashboards --compare` again in the newly deployed
   web shell. Follow [dashboard recovery](#dashboard-recovery) if any scope
   fails or still shows Preparing. Test member, revoked, missing-data and staff portfolio views,
   authenticated p95 and database load. Add cache separately if useful. Retain the
   finite cron image and schedule at this stage. It refreshes even after partial
   collections, then exits nonzero for incomplete runs. Missing rows queue one
   durable refresh and show preparing until the next finite run or refresh tick.
4. For optional queue cutover remove the daily cron schedule, stop its service
   and confirm the last process exited. Check Operations for running claims.
   Keep the old service configuration for rollback. Ensure the broker is private,
   durable and healthy. Set queue mode on the three queue services with dispatch
   paused on analytics. Deploy collection and analytics first, then one Beat.
   Use `python manage.py queue_health` in the analytics shell. Require two workers
   and consumers for streaming, social, enrichment on collection and analytics,
   marketing, reporting on analytics. Confirm Beat is running once. Watch the
   dispatch tick every 30 seconds, snapshot sweep every minute, hourly recent
   reporting and optional marketing check every 15 minutes. Beat uses static
   schedules. SyncJob owns enablement, due time, cursors and leases.
5. Pick one **already authorized due** profile job from Operations. Set
   ARTIST_CANARY_JOB on analytics to its UUID, ARTIST_SYNC_JOB_LIMIT to 1,
   ARTIST_SYNC_BATCH_PAGES to 1 and ARTIST_SYNC_BATCH_ITEMS to 10 on collection.
   Keep marketing disabled. Stop Beat and wait for any already published dispatch
   ticks to finish. Keep the analytics service paused. Issue one dispatch from
   its Railway shell with the canary variables in scope, overriding the pause
   for this single process only.

   ```sh
   ARTIST_DISPATCH_PAUSED=0 python manage.py shell -c 'from provenance.tasks import dispatch; print(dispatch.run())'
   python manage.py queue_health
   ```

   Expect one dispatch. Wait until the claim completes and run
   `python manage.py rebuild_dashboards --apply --resume`. Inspect the receipt,
   request count, continuation, persisted observations, snapshot refresh,
   queues and elapsed versus persistence time. An incomplete
   canary stays failed. Check no unrelated job ran. Clear the canary and restore
   the intended limits only after review, restart exactly one Beat, then unpause. Check pause/resume,
   stale alerts, lease expiry, retries and memory before increasing concurrency.
   In queue mode provider failures are isolated. The legacy mode still runs
   streaming before social and keeps its strict final JSON summary and exit code.

## Dashboard recovery

If the portal shows “Preparing dashboard” after switching reads, wait for web
deployment and any active collection to finish. In the **production
bounced-artists-web** Railway SSH session, run

```sh
python manage.py rebuild_dashboards --apply --compare
```

This rebuilds derived snapshots from existing records. It does not fetch
provider data. Expect `published equal` for each managed artist and the staff
portfolio. Reload `/app/` and check the staff All view. No restart, Redis flush,
report backfill or variable change is necessary. If a scope changed during
the build, wait for writes to finish and retry. If mismatches persist, use the
web rollback below and investigate the affected scope.

Web revision `ecc595a` ran a redundant artist organization update on every
deployment. PostgreSQL fired the statement trigger even with zero matching
rows, revoking all dashboards. On that revision run recovery **after** the
last web deployment. Removing the update prevents recurrence during unchanged
seeds. An existing revocation still requires a rebuild. Never clear the
revocation flag by hand, since permission changes also invalidate snapshots.

## Pause, drain and rollback

For a dashboard issue switch web DASHBOARD_SNAPSHOTS to 0 and redeploy web only.
For a cache issue unset DASHBOARD_CACHE_URL. Keep every PostgreSQL table and
trigger. For a report issue pause the affected job and disable report ingestion.

For a queue rollback set ARTIST_DISPATCH_PAUSED to 1 on analytics, let the
dispatcher reload, stop Beat and wait for pending ticks to drain. Keep consumers
running. Inspect `python manage.py queue_health`, then
`celery -A config.celery:app inspect active`,
`celery -A config.celery:app inspect reserved` and
`celery -A config.celery:app inspect scheduled` privately. Confirm empty queues,
no active/reserved tasks, and no unexpired claims. After a crash allow 510 seconds
for an executing lease or 180 seconds for an undelivered intent to expire.
Do not purge messages or manually mark receipts successful. Stop collection
and analytics gracefully. Only then restore the finite supervisor, cron mode and
the original daily schedule on one replica. Recheck the next receipt and /ready/.
Expired claims are fenced and recovered on the next eligible pass. Keep the
compatible migrated code for cron when possible. A web code rollback never
requires reversing migrations, dropping derived tables, fake migrations, or
restoring over production. If a restore is necessary, use a separate destination
and reconcile edits first.
