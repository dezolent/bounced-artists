# Private scraper services · Phase 3A

For [Phase 3B queue cutover](queue-cutover.md), keep the current provider
selection fixed. Pass public origins and revisions to analytics, credentials
only to the authorized collector. Resolve any reviewed bundled Instagram resume
on finite cron before switching. No other private services are prerequisites.

Use this runbook after the revision is reviewed and production activation is
authorized. The default remains [bundled cron](self-hosted-scrapers.md). The
existing database and dashboard publication paths are unchanged. There is no
Phase 3A migration, volume, broker, new scheduler, or public ingress.

## Which process owns what

The daily coordinator keeps Django eligibility, official profile verification,
canonical IDs, job configuration, pagination, budgets, leases, retries,
evidence and dashboard refresh. Only the verified customer workspaces are
eligible. Spotify Web API and RapidAPI remain separate coordinator integrations.
All six private HTTP servers only fetch and adapt allowlisted routes. The web
process displays committed receipts. It needs no scraper tokens or live probes.

With no remote selection, the existing streaming gate remains strict. With
at least one remote key, streaming runs first and a failed provider leaves
unrelated work eligible. A failed required job or snapshot publication still
returns exit 1. Lost global lock or DB failure aborts the coordinator. The
existing optional worker uses the same selection and lease checks. Leave
production in cron mode.

## Local verification

Run from the repository root using the existing loopback PostgreSQL test
settings. The builds download only dependencies and the pinned source at
build time. Test networks are internal and expose no host ports. Diagnostic
routes are mounted only in the disposable fixtures. The single-provider
replay uses neither PostgreSQL nor a real upstream.

```sh
docker build -t bounced-artists:test .
docker build -t bounced-collect:test -f deploy/scrapers/Dockerfile .
for key in instagram tiktok youtube spotify apple_music soundcloud; do
  docker build -f deploy/scrapers/Provider.Dockerfile \
    --build-arg "SCRAPER_PROVIDER=$key" \
    --build-arg "RAILWAY_GIT_COMMIT_SHA=$(git rev-parse HEAD)" \
    -t "bounced-${key}:test" .
done
.venv/bin/python scripts/smoke_scrapers.py --replay instagram
.venv/bin/python scripts/smoke_scrapers.py
DJANGO_SETTINGS_MODULE=config.settings.test .venv/bin/python manage.py test provenance.tests.test_private_services provenance.tests.test_scraper_runtime portal.tests.test_collection_operations provenance.tests.test_phase2_replay provenance.tests.test_process_resume provenance.tests.test_instagram_recovery provenance.tests.test_provider_adapters
make verify
DJANGO_SETTINGS_MODULE=config.settings.test CELERY_BROKER_URL=redis://127.0.0.1:56379/14 .venv/bin/python manage.py test scripts.smoke_queues
sh scripts/smoke_images.sh
git diff --check
```

Use the [isolated test broker](dashboard-rollout.md#local-verification) only
for the separate queue test. Never point a smoke command at a shared broker.
For a single build, set `key=instagram` and execute just the loop body.
The local build label above identifies the checkout base if it contains
uncommitted changes. Railway supplies the actual Git revision on deployment.

Both Instagram replay and the full service smoke test exercise the pinned
Bottle posts route with synthetic mobile and web readers in an isolated
container. The full test also resumes a blocked Instagram checkpoint using
a temporary child with the remote selection unchanged. It compares source hashes, metric values and
revisions, job counts and published dashboard content across nine topologies.
Only time-of-day differences are ignored in dashboard timestamps. It also
stops Spotify, interrupts one Instagram page, resumes
in a fresh coordinator and changes only the Instagram image before rolling
back. It checks that the other five container IDs stay unchanged.

## Railway settings for each private service

Use the existing project, environment, repository and region. For **each**
row, select the exact service name and `main` branch. Configure the service
in the Railway dashboard before its first build. The six linked TOML profiles
are operator references. Railway's [current configuration guidance](https://docs.railway.com/config-as-code)
says new services cannot opt into the previous Config as Code workflow.

| Service and settings profile | `SCRAPER_PROVIDER` build selector | Coordinator key | Bundled port | Optional provider-only variables |
|---|---|---|---:|---|
| [scraper-instagram](../deploy/scrapers/railway/instagram.toml) | instagram | instagram | 18105 | `INSTAGRAM_PROXY` |
| [scraper-tiktok](../deploy/scrapers/railway/tiktok.toml) | tiktok | tiktok | 18104 | `TIKTOK_PROXY` |
| [scraper-youtube](../deploy/scrapers/railway/youtube.toml) | youtube | youtube | 18102 | `YOUTUBE_PROXY` |
| [scraper-spotify](../deploy/scrapers/railway/spotify.toml) | spotify | spotify | 18100 | `SPOTIFY_PROXY` |
| [scraper-apple-music](../deploy/scrapers/railway/apple-music.toml) | apple_music | apple-music | 18101 | `APPLE_MUSIC_PROXY`, `APPLE_MUSIC_TOKEN` |
| [scraper-soundcloud](../deploy/scrapers/railway/soundcloud.toml) | soundcloud | soundcloud | 18103 | `SOUNDCLOUD_PROXY`, `SOUNDCLOUD_CLIENT_ID` |

| Setting | All six services |
|---|---|
| Root / builder | Repo root `/`, Dockerfile |
| Dockerfile path | `deploy/scrapers/Provider.Dockerfile`. If using a variable, set `RAILWAY_DOCKERFILE_PATH=/deploy/scrapers/Provider.Dockerfile` |
| Build variables | `SCRAPER_PROVIDER` from the row. Railway supplies `RAILWAY_GIT_COMMIT_SHA`. No custom build command |
| Start command | `python /runtime/serve.py` |
| Service variables | `PORT=8080`, distinct `SCRAPER_TOKEN` for this service. Optional `SCRAPER_PREVIOUS_TOKEN` only during rotation |
| Capacity | One replica, always on, no cron or pre-deploy command, no volume. Start with default concurrency 2 and timeout 40 s |
| Health | HTTP GET `/health`, 90 s deployment timeout. `/live` is liveness. `/__bounced_health` is a readiness alias. Authenticated `/ready` checks the full contract |
| Restart | On Failure, 3 retries. Allow at least 10 s for shutdown and drain before changing an active service |
| Networking | Private only. No public domain, TCP proxy or externally published port |

Use the exact [Dockerfile build arguments](https://docs.railway.com/builds/dockerfiles),
[private DNS names](https://docs.railway.com/networking/private-networking) and
[health port](https://docs.railway.com/deployments/healthchecks). Standalone
Cheroot binds dual-stack `::` on `PORT`. Bundled services use loopback.
Optional `SCRAPER_CONCURRENCY` accepts 1–4 and `SCRAPER_TIMEOUT_SECONDS` accepts
1–45. The worker deadline shortens to fit the coordinator budget. Increasing
concurrency increases idle memory and possible upstream pressure. Six always-on
services use more idle resources than ephemeral cron. Inspect actual memory,
CPU and failure rates during the first two daily cycles before resizing.

Never supply a service with database access, Django keys, Redis credentials,
R2 settings, Omkar credentials, other provider secrets, official Spotify
credentials, or Railway control tokens. Each `SCRAPER_TOKEN` should be an
independently generated random value of at least 32 bytes encoded as hex
or URL-safe base64. Keep values in Railway variables only.

### Watch paths

Enter each of these [watch paths](https://docs.railway.com/builds/build-configuration)
on every scraper. Add only that provider's own settings profile from the table.

```text
/deploy/scrapers/Provider.Dockerfile*
/deploy/scrapers/requirements.txt
/deploy/scrapers/sources.json
/deploy/scrapers/fetch_sources.py
/deploy/scrapers/select_source.py
/deploy/scrapers/contract.py
/deploy/scrapers/serve.py
/deploy/scrapers/adapters.py
```

For example Instagram also watches `/deploy/scrapers/railway/instagram.toml`.
Settings profiles must be applied manually. Shared runtime, dependency and
manifest edits deliberately rebuild all six. A manifest revision change
requires updating the corresponding coordinator pin and profile, draining the
old version first. An individual restart or rollback needs no shared file edit.

## Coordinator settings

Keep `bounced-artists-daily-sync` on the existing bundled Dockerfile
`deploy/scrapers/Dockerfile` during gradual migration, with repo root `/`,
start `python scripts/self_hosted_sync.py`, one replica, cron `0 9 * * *` UTC,
restart Never, no health check or pre-deploy command. Keep `ARTIST_SYNC_MODE=cron`,
`ARTIST_SCRAPER_MODE=self_hosted`, the existing job and request budgets, official
credentials and database variables. Keep `ARTIST_SYNC_SOCIAL_ROUNDS=3` or leave it
unset. Do not enable Beat or a second scheduler.

Only when all six are remote may the daily service use the root `Dockerfile`
with the same explicit supervisor command. This avoids the bundled interpreter
and sources. Restore the bundled Dockerfile **before** returning any key to
loopback. The root image's default web command is inappropriate for cron.

For each selected key add the following variables **only on the coordinator**.
The fixed names assume `PORT=8080`. The exact expected host must resolve inside
the same project environment. Use [Railway reference variables](https://docs.railway.com/variables/reference)
for the private name and port. Use a secure reference or the same private
value provisioned separately for that provider's token. Never log its value.

```text
ARTIST_SCRAPER_INSTAGRAM_URL=http://${{scraper-instagram.RAILWAY_PRIVATE_DOMAIN}}:${{scraper-instagram.PORT}}
ARTIST_SCRAPER_INSTAGRAM_REVISION=55c98ff55b1ab671ef95c77aa1cbfa50494b74ed
ARTIST_SCRAPER_INSTAGRAM_TOKEN=${{scraper-instagram.SCRAPER_TOKEN}}

ARTIST_SCRAPER_TIKTOK_URL=http://${{scraper-tiktok.RAILWAY_PRIVATE_DOMAIN}}:${{scraper-tiktok.PORT}}
ARTIST_SCRAPER_TIKTOK_REVISION=683959302488fd773b56e2cf737e591bf12aa4be
ARTIST_SCRAPER_TIKTOK_TOKEN=${{scraper-tiktok.SCRAPER_TOKEN}}

ARTIST_SCRAPER_YOUTUBE_URL=http://${{scraper-youtube.RAILWAY_PRIVATE_DOMAIN}}:${{scraper-youtube.PORT}}
ARTIST_SCRAPER_YOUTUBE_REVISION=24c9aac64a34822a2f45641bc5989d864bf6d845
ARTIST_SCRAPER_YOUTUBE_TOKEN=${{scraper-youtube.SCRAPER_TOKEN}}

ARTIST_SCRAPER_SPOTIFY_URL=http://${{scraper-spotify.RAILWAY_PRIVATE_DOMAIN}}:${{scraper-spotify.PORT}}
ARTIST_SCRAPER_SPOTIFY_REVISION=8c8a1c81a583aef8710b832197eb2a7cc841d137
ARTIST_SCRAPER_SPOTIFY_TOKEN=${{scraper-spotify.SCRAPER_TOKEN}}

ARTIST_SCRAPER_APPLE_MUSIC_URL=http://${{scraper-apple-music.RAILWAY_PRIVATE_DOMAIN}}:${{scraper-apple-music.PORT}}
ARTIST_SCRAPER_APPLE_MUSIC_REVISION=0a32f04ad2092dda915aa34afa29a66f57924b9b
ARTIST_SCRAPER_APPLE_MUSIC_TOKEN=${{scraper-apple-music.SCRAPER_TOKEN}}

ARTIST_SCRAPER_SOUNDCLOUD_URL=http://${{scraper-soundcloud.RAILWAY_PRIVATE_DOMAIN}}:${{scraper-soundcloud.PORT}}
ARTIST_SCRAPER_SOUNDCLOUD_REVISION=0ac4f507a4b541f0770af27191fbe429b1a4236b
ARTIST_SCRAPER_SOUNDCLOUD_TOKEN=${{scraper-soundcloud.SCRAPER_TOKEN}}
```

The current [manifest](../deploy/scrapers/sources.json) is authoritative.
The local supervisor sets URLs, tokens and revision pins only for providers
still bundled. A credential cannot be shared between different providers.

### Rotation

1. Keep the existing value available in that service's `SCRAPER_PREVIOUS_TOKEN`.
   Set a fresh `SCRAPER_TOKEN` on that service only. If the coordinator uses
   a live reference, stage the change at idle and activate the service first.
2. Update that provider's coordinator token reference or private value, then
   run its authenticated probe. Confirm a fresh job receipt and matching IDs.
3. Remove `SCRAPER_PREVIOUS_TOKEN` and verify the same probe again. Restore
   the previous pair if a probe fails. Never print either token.

## Cutover and rollback

1. Review and deploy the web and daily coordinator revision with
   `ARTIST_REMOTE_SCRAPERS` absent first. Verify normal bundled execution.
   Preserve the existing web deployment and dashboard settings. No schema change.
2. Start the candidate private service alone. Configure its three coordinator
   variables while it is still unselected. The supervisor will override them
   only for bundled children during regular runs. Do not overlap scheduled work.
3. In a separate idle, same-environment coordinator shell with the proposed
   variables, use the following **read-only** checks. The prefix affects only
   this command. Use a comma-separated cumulative selection on later steps.
   Avoid a separate scheduled service for this purpose.

```sh
ARTIST_SCRAPER_MODE=self_hosted ARTIST_REMOTE_SCRAPERS=instagram python manage.py check_scraper_backends --provider instagram --json
ARTIST_SCRAPER_MODE=self_hosted ARTIST_REMOTE_SCRAPERS=instagram python manage.py check_scraper_backends --provider instagram --preflight --probe --json
```

   The first check is offline. The second reads scoped jobs and invokes only
   authenticated readiness, once with a three-second bound. It prints job IDs,
   checkpoint and same-day conflicts, source and build revisions and safe
   diagnostics. Neither check writes a receipt. The portal's probe time comes
   from the coordinator's collection attempts. Do not send secrets on the CLI.

   **If the coordinator is idle without a shell**, use the existing daily
   service's temporary Start Command below in an authorized maintenance window
   well before 09:00 UTC. Stage the candidate's URL, revision and token
   variables first. Retain any other active keys in the selection.

   ```sh
   env ARTIST_SCRAPER_MODE=self_hosted ARTIST_REMOTE_SCRAPERS=instagram python manage.py check_scraper_backends --provider instagram --preflight --probe --json
   ```

   Confirm the active deployment shows this exact command. Use the existing
   service's [Cron Runs tab](https://docs.railway.com/cron-jobs) to run it
   once if the deployment has not already run it. From the correct linked
   project the [CLI equivalent](https://docs.railway.com/cli/cron) is
   `railway cron run --service bounced-artists-daily-sync --environment production`.
   This triggers whatever command is currently active. Never use it as a
   probe with the normal collection command active. Restore
   `python scripts/self_hosted_sync.py` after the probe, including on
   failure, and verify the command and unchanged schedule before leaving
   the window. Private DNS is unavailable from a local laptop.

4. Proceed only on a ready probe, correct provider, contract version 1, expected
   full source SHA, and no unsafe jobs. Drain open checkpoints on their original
   backend first. Wait until the next UTC date if today's source rows use
   another identity. A different source revision is a different backend.
   Do not use `--force`, clear cursors, edit receipts, or change artist links
   to get around a conflict. A rejected attempt preserves the original state.
5. At idle, activate only the next selection on the daily service. At every
   step confirm matching request IDs, expected coverage by artist, no unexpected
   revisions, equivalent dashboard counts and through dates, and a clean
   `sync_finished` before continuing. Keep the next scheduled run as the
   verification point. Compare applicable scopes and content on equivalent dates.

| Step | `ARTIST_REMOTE_SCRAPERS` |
|---|---|
| Default | unset |
| 1 | `instagram` |
| 2 | `instagram,tiktok` |
| 3 | `instagram,tiktok,youtube` |
| 4 | `instagram,tiktok,youtube,spotify` |
| 5 | `instagram,tiktok,youtube,spotify,apple-music` |
| 6 | `instagram,tiktok,youtube,spotify,apple-music,soundcloud` |

**Rollback one service.** First try the previous healthy Railway deployment of
that scraper alone, with the same source pin and wire contract. This keeps
the origin and checkpoint bindings intact. Probe before retrying. For a return
to bundled mode, restore the bundled coordinator image, finish open work on
the original backend and check the target loopback binding. This example checks Instagram.

```sh
ARTIST_SCRAPER_MODE=self_hosted ARTIST_REMOTE_SCRAPERS= ARTIST_HOSTED_FALLBACK= ARTIST_SCRAPER_INSTAGRAM_URL=http://127.0.0.1:18105 ARTIST_SCRAPER_INSTAGRAM_REVISION=55c98ff55b1ab671ef95c77aa1cbfa50494b74ed python manage.py check_scraper_backends --provider instagram --preflight
```

For the actual settings remove only the affected key from the selection and
fallback list, keeping all others. Run the supervisor's `--health-check-only`
while idle to verify bundled startup and remote readiness. Return to the
normal start command. No database edits or catalog-wide forced run are needed.
If an outage prevents draining a checkpoint, recover the matching service
revision first. An incompatible switch remains blocked.

### Optional Omkar fallback

The default is off. To authorize potentially billable Omkar requests for a
specific remote provider, supply `OMKAR_API_KEY` on the coordinator and list
only approved remote keys in `ARTIST_HOSTED_FALLBACK`. This is separate from
`ARTIST_REMOTE_SCRAPERS`. A transport outage or upstream failure before the
first write can switch to the fixed hosted origin within the same budgets.
The job records `hosted_fallback` and a separate hosted backend identity.
The primary failure remains in the receipt. Finish any bound hosted work
before removing that permission. No fallback is allowed after partial writes,
with conflicting evidence or pending checkpoints, on a cooldown, auth or
identity failure, or to bypass platform restrictions. No service receives
the hosted key. A manual fallback to another URL is unsupported.

## Resume blocked Instagram jobs after switching to private DNS

An authenticated `/ready` response can succeed while the coordinator returns
`unsafe_switch`. The address is part of the backend identity even for identical
source revisions. Midnight UTC ends the previous day's evidence window. A
saved continuation and an operator block both survive midnight.

For a checkpoint older than the current and six preceding UTC dates, use
[Phase 3B.1](#phase-3b1-expired-instagram-checkpoints) below. For a recent
Instagram posts outage that began on the bundled scraper, use the following
procedure after release approval.

1. Deploy the reviewed web, daily and Instagram code together at idle. Keep
   the daily service on `deploy/scrapers/Dockerfile`, the normal supervisor
   command and the existing schedule. Keep Instagram selected remotely and
   preserve the service URL, token reference and source pin. This recovery
   needs no new Railway variables, schema migration, volume or public endpoint.
2. Inspect **Staff → Operations → Collection health → scraper-instagram →
   View artist jobs**. Confirm the affected artist's most recent failed
   receipt, `users-posts` failure and original bundled identity. The existing
   coordinator preflight also reports `blocked`, `cooldown`, `claimed`,
   `eligible_for_cron`, `bundled_resume_requested` and, for open Instagram
   jobs, `bundled_resume_compatible`. Compatibility describes the original
   backend only. Remote `safe` stays false while a different binding exists.
3. For each affected job, use **Resume on original Instagram scraper** once.
   This signed, audited staff action schedules a retry, retains the exact
   checkpoint and leaves unrelated jobs alone. It does not fetch data in
   the web request. A missing button warrants investigation of the failed
   receipt, pause, cooldown, lease, profile, fingerprint, checksum and date.
   Never edit the job cursor, override a rejected check or force a run.
4. The next eligible cron revalidates the binding and starts a temporary
   loopback child only for that job. The child receives a short-lived local
   credential and the same pinned source. It cannot use the remote service
   token or a hosted fallback. Check `job_finished` for `bundled_resume=true`,
   `topology=bundled`, actual progress and the original backend identity.
   `job_skipped` includes a job ID, platform and reason. On a posts error,
   correlate `scraper_request` by request ID and inspect `posts_reader` and
   `posts_issue`. No external error text or cursors are logged.
5. Successful completion retires the approval and continuation through the
   normal scheduler. A new eligible job uses the selected remote service
   the following UTC date. Verify its receipt, coverage and dashboard dates.
   An incomplete attempt stays on the original binding and remains subject
   to normal budgets and stall limits. Repeated failures require review.

This path requires the bundled interpreter, cron mode and a valid sealed
checkpoint within the current or six preceding UTC dates. It refuses changed
ownership, a different source revision, conflicting same-day evidence and
ambiguous prior receipts. Resolve the underlying outage if the reader still
fails. The application cannot infer that a missing feed is empty.

## Phase 3B.1 expired Instagram checkpoints

This covers both jobs still blocked after a posts outage and jobs already
marked for bundled recovery when their original UTC window expired. A
previous approval alone cannot authorize an expired attempt. The original
seven-date rule stays in place for ordinary resumes. Advancing the calendar
does not make the old window eligible again.

### Railway release order

1. In **Bounced Artists → production** inspect the existing daily service first.
   Record its deployment revision, cron, start command, provider selection,
   job pauses and latest outcomes. Confirm the last invocation has exited.
   Keep Beat and queue workers stopped. If queue processing is already active,
   follow [drain and rollback](queue-cutover.md) first. Check the backup is
   restorable and set aside a maintenance window away from 09:00 UTC. Keep
   automatic deployments off during the release. Exclude unrelated staged
   changes. Only use a reviewed revision available to Railway.
2. Deploy **bounced-artists-web** from that revision with root `/`,
   `RAILWAY_DOCKERFILE_PATH=/Dockerfile`, `ARTIST_SYNC_MODE=cron`,
   [pre-deploy command](https://docs.railway.com/deployments/pre-deploy-command)
   `sh scripts/predeploy.sh`, start `sh scripts/start.sh`, and health check
   `/ready/`. This release adds no migration. The standard pre-deploy still
   checks deployment settings, applies any outstanding migrations and runs
   existing seeds and link verification. Check `python manage.py showmigrations provenance`
   for applied `0007_queue_ownership_and_health`. Verify staff login and saved
   dashboards. Wait to approve any job until daily runs the same revision.
3. Deploy **bounced-artists-daily-sync** from the same revision, root `/`,
   `RAILWAY_DOCKERFILE_PATH=/deploy/scrapers/Dockerfile`, one replica, restart
   Never, no health check or pre-deploy, start `python scripts/self_hosted_sync.py`,
   [cron](https://docs.railway.com/cron-jobs) `0 9 * * *` UTC. Keep PostgreSQL
   references, existing quotas and other providers intact. The bundled image
   is required even while Instagram is selected remotely. Verify the following
   existing daily variables for the Instagram-only remote topology.

   ```text
   ARTIST_SYNC_MODE=cron
   ARTIST_SCRAPER_MODE=self_hosted
   ARTIST_REMOTE_SCRAPERS=instagram
   ARTIST_SCRAPER_INSTAGRAM_URL=http://${{scraper-instagram.RAILWAY_PRIVATE_DOMAIN}}:${{scraper-instagram.PORT}}
   ARTIST_SCRAPER_INSTAGRAM_REVISION=55c98ff55b1ab671ef95c77aa1cbfa50494b74ed
   ARTIST_SCRAPER_INSTAGRAM_TOKEN=${{scraper-instagram.SCRAPER_TOKEN}}
   ```

   Keep `ARTIST_HOSTED_FALLBACK` unset. The revision above is the provider
   source pin in `deploy/scrapers/sources.json`. Leave **scraper-instagram**
   private on port 8080 and unchanged if it already matches. Preserve its
   [variable reference](https://docs.railway.com/variables/reference) without
   opening the token. No new variables, scraper deployment, Redis, worker,
   volume or public networking are required for this recovery.

### Per-job review and verification

1. From an authorized private daily environment at idle run the read-only
   checks below. The first uses the daily configuration. Neither contacts
   Instagram. If no console is available, use the staff view to inspect the
   checkpoint and wait for an authorized check before cutover. Keep the
   normal scheduled command intact.

   ```sh
   python manage.py check_scraper_backends --provider instagram --preflight --json
   python manage.py queue_health --preflight --json
   ```

   An incompatible remote origin should still produce `unsafe_switch` and
   nonzero exit. Queue inventory should report `expired_instagram` for these
   jobs. Compare each full job ID, artist and `checkpoint_window` against the
   incident. Confirm the original bundled receipt and posts outage. Only
   zero-request configuration failures without evidence can be skipped
   when tracing the binding. A missing or ambiguous receipt, mixed origins,
   a changed profile or revision, a broken seal, missing page evidence, a
   claim, pause or cooldown requires investigation. Check `recovery_hold`.
2. In **Staff → Operations → Collection health → scraper-instagram → View
   artist jobs**, compare the verified bundled run ID, error, pending items
   and unfinished lists with the preflight. This evidence remains visible
   even after the run leaves the seven-day **Recent runs** list. Check
   `recovery_run_id` and `recovery_error` for the last matching attempt.
   For each independently verified
   `review_required` job choose **Approve expired Instagram recovery** once.
   Include previously pending jobs only after review. A signed form lasts
   30 minutes. Reload on a stale form. An approval schedules one eligible
   cron attempt within 48 hours. It does not fetch data. Confirm
   `expired_recovery=approved`, `bundled_resume_compatible=true` and
   `eligible_for_cron=true` on daily when due. Remote `safe` can still be
   false. Keep queue processing off.
3. Let the scheduled daily invocation run. Check each `job_finished` for
   the approved job ID, `expired_review_id`, original `window`,
   `bundled_resume=true`, `topology=bundled`, outcome, and pending counts.
   Match the review ID to the `collection.recover_expired_instagram` audit
   event. The runner rechecks the approval and saved evidence before
   collection, then verifies the upstream profile ID. It uses the existing
   request, time and item budgets. Observation timestamps are actual
   collection times. This does not backfill missing historical measurements.
4. Success retires the continuation and both approval markers. Check the
   strict `sync_finished` summary separately for unrelated failures. After
   UTC rollover recheck both preflights at idle, then verify the next
   scheduled Instagram receipts use the remote backend and dashboards
   refresh. Resume [queue cutover](queue-cutover.md) only after all gates
   pass. Same-day evidence can keep the remote switch blocked until then.

**Failure and rollback.** Expired, failed or interrupted approvals cannot
automatically start another attempt. Inspect saved progress and any
`recovery_hold` before considering another staff approval. Partial work keeps
its original window and replays verified pending items only. An expired
provider pagination token is a separate error. Never redate a window,
delete evidence, manually reset a cursor, force a run or change providers.
If rollback is required, use the existing per-job Pause for affected enabled
jobs, wait for writers to exit, then restore the previous compatible web and
daily revisions and original schedule. Keep affected jobs paused until a
recovery-aware release can review them. Preserve audit events and the
database schema. Never resume an unrelated operator pause.

## Instagram triage

1. Open **Staff → Operations → Collection health → scraper-instagram**.
   Separate last service probe, provider errors and last successful data.
   Expand the affected artist job and failed run. Copy its request ID and
   check the endpoint, pending items, cooldown and service revision.
2. Filter both `bounced-artists-daily-sync` and `scraper-instagram` logs by that
   request ID. The following reduced fields came from one synthetic run.

| Service | Endpoint | Request ID | Service HTTP | Upstream HTTP | Cause |
|---|---|---|---:|---|---|
| coordinator | users-posts | `77a48a4f-d019-4e5d-a18e-848f65784c43` | 502 | unknown | provider_upstream_error |
| scraper-instagram | users-posts | `77a48a4f-d019-4e5d-a18e-848f65784c43` | 502 | unknown | provider_upstream_error |

   Both lines used synthetic job `c35f2eca-7777-4605-bb11-16192ab2184d` and
   run `1b1e662d-6361-4e74-b5d1-e11d5a41e709`. A missing service line during
   DNS failure is expected. A service 502 does not establish the original
   platform's status. Unknown is represented by JSON null. Avoid using IDs
   as metric labels.

3. Locally run `.venv/bin/python scripts/smoke_scrapers.py --replay instagram`
   after building the images. It expects a controlled posts failure and
   validates redaction and correlation. A successful replay proves the
   diagnostic path. Live access requires a separate check.
4. Pause the affected provider if needed. Resolve credentials, roll back only
   Instagram, or wait for cooldown as appropriate. Repeat the authenticated
   probe. Resume the provider. Individually paused jobs stay paused.
5. On the affected failed job use **Retry failed batch**. It runs on the next
   eligible cron or existing queue dispatch. For an authorized immediate retry
   in an idle one-off coordinator with the same environment, use
   `python scripts/self_hosted_sync.py --retry-job JOB_UUID`. Replace `JOB_UUID`
   with the displayed failed job ID. Never set this as a permanent start
   command. It respects due time, eligibility, locks, cooldowns and held
   checkpoints. The normal verification and configuration steps still run.
6. Check `sync_finished`, the successful receipt, earlier failed receipt,
   outstanding counts, coverage and dashboards. Limited first-page Reels
   coverage can persist after posts recover. A persistent posts failure must
   keep the job incomplete and the cron exit nonzero.

### Suggested monitoring thresholds

Investigate any authentication, wrong provider, contract, revision or lock
failure immediately. Investigate two consecutive failed probes or a probe
older than 26 hours. Review three upstream failures on the same endpoint
within 24 hours, three stalled attempts, or any provider whose last success
is over 48 hours old. Respect `Retry-After` and check provider cooldowns.
Operations samples up to 20 attempts per job over seven days, keeps up to
five failed request IDs per receipt and reports call counts alongside mean
latency. Any snapshot failure deserves separate investigation through the
[dashboard recovery guide](dashboard-rollout.md#dashboard-recovery).
