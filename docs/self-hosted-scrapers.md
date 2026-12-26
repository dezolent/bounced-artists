# Deploy the self-hosted daily scrapers

The [Phase 3B runbook](queue-cutover.md) covers the optional supervised worker,
separate broker, single scheduler, staged canary and two-sample drain. Restore
the finite command and schedule together only after the drain succeeds.

For independent private services use the [Phase 3A rollout](scraper-services.md).
The bundled configuration below remains the default and the rollback path.
Apply the independent guide to each key listed in `ARTIST_REMOTE_SCRAPERS`.

See [dashboard and queue rollout](dashboard-rollout.md), [local performance](dashboard-performance.md)
and [private reporting](private-reporting.md) for the opt-in working tree changes.
Earlier dated deployment evidence does not establish their production status.

Updated locally **2026-10-29** for Spotify, Apple Music, YouTube, SoundCloud,
TikTok and Instagram. Shazam and Musixmatch collection are retired; historical evidence remains stored. **Deezer and Boomplay are excluded.**
This replaces the Omkar-hosted requests when the new cron image is selected.
The web service, PostgreSQL and existing memberships/catalog remain in place.
The original deployment described here preceded dashboard migrations. For the
current checkout, run the additive migrations in the rollout guide before updating
this service. Independent queue services are optional. Do not point a bare Celery
worker at the collection queues. Use the --worker supervisor mode after cron drains.

## What is implemented

The cron image bundles the six MIT-licensed implementations at explicit Git
revisions in [sources.json](../deploy/scrapers/sources.json), retaining licenses.
Django runs in Python 3.14. Providers run in separate Python 3.12 processes with
isolated dependencies, working directories and fixed loopback-only ports. The
supervisor starts them, checks their pinned revisions/import readiness, runs the
existing bounded daily sync, then cleans up process groups and returns its status.
Provider processes receive only their allowlisted settings, not database/Django,
R2, Omkar or official Spotify application credentials. Upstream output is suppressed. The service boundary and coordinator emit
structured request diagnostics without raw queries or credentials.

The bundled client omits the Omkar key. For split services only, a restricted
hosted fallback requires an explicit provider allowlist and coordinator credential.
Each run records `scraper_backend`, a hashed `backend_identity`, and the pinned
`scraper_revision`. Profile/storefront/backend/revision fingerprints prevent
same-day retries from reusing another backend's evidence. `collector=omkar`
identifies the software implementation; the run records where it executed.

The six base collectors retain catalog discovery, snapshots, metrics, identity checks,
grants, request/time budgets and editorial preservation. One catalog enrichment
follows accepted, attributed Spotify identities on already catalogued songs:

- **Audio Features** uses Musicae's RapidAPI `/v1/audio-features` batch API, once
  per song with missing features. Seven normalized measurements drive the radar;
  loudness, key/mode, tempo, time signature and duration appear beside it. Successful
  evidence is reused across days and audited recording merges; the returned
  `analysis_url` is retained without fetching it. Cron needs the RapidAPI host and
  key; the supervisor copies Railway's hyphenated variable names to shell-safe
  names before launching the sync. HTTP 401, 403 and 429 are recorded separately
  and stop repeated requests across the current invocation. A confirmed Musicae
  Cloudflare 1010 block is recorded as `rapid_audio_provider_blocked`; its site
  owner must address the block. Missing values are not invented or displayed as zero.
Old Shazam and Musixmatch jobs are disabled by `configure_artist_sync`; receipts
are retained. Neither server is included in the active image.

Only Dezolent, Morbeato and SRY4U remain targets. No collaborator becomes a target.
Names/ISRCs are not joins. Enrichment jobs revalidate source attribution, accepted
matches and active grants at collection/import/read time. Jobs with no valid seeds
make no platform requests; progress reports `catalog_seed_count`. Configuration
adds jobs after source catalog matches exist and preserves operator pauses/status.

Base collection runs before enrichment. A completed seed attempt saves a checkpoint;
next invocation rotates after that seed. Normal per-track failures advance the
checkpoint after their evidence is consumed, while fatal budgets/cancellation leave
that seed for replay. The checkpoint is profile/backend/revision scoped and prevents
large enrichment catalogs repeatedly restarting at the first songs. Social paging resumes from Phase 2 evidence. Streaming jobs retain
their existing same-day detail reuse and catalog rules.

## Your Railway steps

1. **Review staged and unstaged changes, stage the final versions, then commit and push to `main`.** Allow the web service to deploy
   this code too, so the new source-backed lyric previews and Insights are available.
   Leave its existing Dockerfile/start command, R2 settings and routing unchanged.

2. Open the existing **`bounced-artists-daily-sync`** service in production. In its
   build settings, set **Dockerfile Path** to:

   ```text
   deploy/scrapers/Dockerfile
   ```

   Keep repository root as the build context/root directory. Do not point Root
   Directory at `deploy/scrapers`: the image also needs the Django project.

3. In that cron service's deployment settings, set **Start Command** to:

   ```text
   python scripts/self_hosted_sync.py
   ```

   Keep daily cron **`0 9 * * *`** (09:00 UTC), restart policy **Never**, one replica,
   no web healthcheck/public domain, and region **`us-west2`**, alongside PostgreSQL.
   Apply settings directly in Railway. [railway-artist-sync.toml](../deploy/railway-artist-sync.toml)
   is a reference, not a new Config File Path; Railway's legacy Config as Code is
   deprecated and this project previously rejected selecting that path.

4. Keep the existing `DATABASE_URL`, `DJANGO_SETTINGS_MODULE`, Django settings and
   `SPOTIFY_CLIENT_ID`/`SPOTIFY_CLIENT_SECRET` references. The latter are still used
   by the official Spotify track API. The Omkar key may remain configured but will
   not be used in self-hosted mode; do not delete shared variables needed elsewhere.
   Set/review these cron limits:

   | Variable | Suggested initial value | Meaning |
   | --- | --- | --- |
   | `ARTIST_SYNC_REQUEST_LIMIT` | `24000` | Safety allowance per invocation, not a monthly API quota |
   | `ARTIST_SYNC_JOB_REQUEST_LIMIT` | `1000` | Per-profile allowance |
   | `ARTIST_SYNC_TIME_LIMIT` | `7200` | Two-hour cooperative invocation bound |
   | `ARTIST_SYNC_JOB_TIME_LIMIT` | `300` | Cooperative seconds per batch |
   | `ARTIST_SYNC_JOB_LIMIT` | `250` | Maximum starts, including follow-up batches |
   | `ARTIST_SYNC_SOCIAL_ROUNDS` | `3` | Optional. One initial pass and up to two follow-ups. Set to 1 for the previous single pass. |
   | `ARTIST_SYNC_CATALOG_ENRICHMENT` | `1` | Enable missing Spotify audio-feature jobs |

   Existing explicit values take priority over supervisor defaults, so an old
   `18000` allowance will stay `18000` unless you change it. In-flight requests or
   atomic database operations may finish after deadlines. Large initial catalogs
   can need multiple runs; evaluate real timing/coverage before increasing limits.

   **Bundled mode only.** The supervisor forces
   `ARTIST_SCRAPER_MODE=self_hosted` and sets all six loopback URLs and source
   revisions for its sync subprocess. No new Omkar key, Apple key, proxy or R2
   setting is mandatory for this setup. Startup success is not proof that every
   platform will accept Railway's egress IP.

5. Deploy the updated cron image, then run the cron **once manually**. Do not start
   overlapping manual runs. Expect:

   - `Self-hosted scraper runtime ready (6 private providers).`
   - Backend preflight JSON with three streaming `ready` entries. Social startup
     problems are reported separately and do not prevent streaming collection.
   - Job progress with `"scraper_backend": "self_hosted"`, source revisions,
     snapshot counts, elapsed/persistence time and fixed endpoint errors.
   - A final summary, process cleanup and container exit. Real partial failures
     remain failed/incomplete; they are not disguised as full success.

   In the app, verify Overview/Insights for the three customers, song metadata and
   metrics. Confirm pending audio-feature jobs have nonzero `catalog_seed_count` and that
   new data is scoped to the intended recordings. If no accepted attributed catalog
   source exists yet, collect Spotify/Apple first; the next configuration pass can
   add the dependent jobs. Review candidates before editing/using/publishing them.

The latest read-only Railway inspection during implementation still showed the
hosted image settings (`Dockerfile`, `sh scripts/sync_artist_platforms.sh`) in
`us-west2`. The latest deployment reported CRASHED. This work did not alter those
live settings, start a scrape, deploy or migrate production.

## Local verification without scraping

From the repository root:

```sh
docker build -f deploy/scrapers/Dockerfile -t bounced-scrapers:local .
docker run --rm --network none bounced-scrapers:local \
  python scripts/self_hosted_sync.py --health-check-only
```

This starts/imports all six pinned source servers, checks revision/readiness,
cleans up and exits. It does not load Django production secrets, use PostgreSQL or
contact the target platforms. It is also a safe temporary Railway Start Command
for verifying an image before changing the command back to the normal supervisor.
A health-only scheduled job collects nothing, so restore the normal command.

`python manage.py check_scraper_backends` validates current configuration without
network calls. Its `--probe` option checks self-hosted `/health` only; it never
probes the hosted Omkar service or artist endpoints. The supervisor supplies the
loopback variables only to its sync subprocess, so invoking that command in a
separate shell requires the same non-secret mode/URL configuration. Configuration
errors never print URL credentials/secret values.

## Verify a finite cron deployment

For the December 25 recovery patch, keep the existing database, service
variables and daily schedule. No new migrations or infrastructure are required.
After review, let the web service deploy the reviewed revision first, then
deploy that same revision to `bounced-artists-daily-sync` in production. Check
the actual revision on each service. Keep the scraper Dockerfile
`deploy/scrapers/Dockerfile`, start command `python scripts/self_hosted_sync.py`,
one replica, schedule `0 9 * * *` UTC, restart policy Never and no pre-deploy
command on the daily service. Do not overlap a running invocation with a manual
run or enable a second scheduler.

If dashboards need immediate refresh, use the
[web recovery command](dashboard-rollout.md#dashboard-recovery) after the last
web deployment. For local evidence see the
[Phase 2 replay](artist-platform-sync.md#phase-2-offline-verification).

### Next scheduled run checklist

1. Check the revision and single 09:00 UTC cron start. Confirm the provider
   readiness line, then streaming jobs before social jobs. Leave the queue
   scheduler off. No new variables or migrations are required.
2. Inspect the final `sync_finished` event and exit status. Expect zero
   `failed`, `skipped` and `snapshot_failures` on a complete run. Check
   `locked`, `social_blocked`, `time_limit_reached`, `request_limit_reached`
   and `job_limit_reached`. Individual batch timeouts may recover. Earlier
   `job_finished` errors remain in history. The summary counts each job by
   its final result and counts all requests and newly written source records.
   `resumed_batches` counts additional starts when present.
3. In staff Operations check last attempt, last success, pending items,
   unfinished lists, sounds, cooldowns and errors. Check YouTube detail
   progress, TikTok music and usage lists, and Instagram posts independently
   of capped Reels. Confirm provider limits and timestamps also appear in
   the artist's Insights. A continuing posts outage must remain incomplete.
4. Compare `snapshot_refreshes` and `snapshot_failures` with the dirty
   dashboard scopes. An already current scope can require no rebuild.
   Verify the artist views and staff portfolio even after a partial run.
   Investigate refresh errors separately from provider failures. Snapshot
   failures preserve the previous valid publication subject to revocation.

Railway can show Crashed when the process exits nonzero after printing
`Daily collection incomplete`. Inspect that summary before diagnosing a
process failure. An absent summary needs investigation of the provider
supervisor, deployment logs and resource usage. Do not raise all budgets or
enable automatic restarts to clear a failed status. If additional batches are
too expensive, set `ARTIST_SYNC_SOCIAL_ROUNDS=1` on the daily service and
apply the change while idle. This preserves saved progress. It disables
follow-up passes within the same invocation. It cannot restore provider access,
repair missing evidence, clear a pause, or suppress the strict incomplete exit.

## If a provider fails

Missing streaming imports/revisions/ports stop the batch before collection. Social
startup failures do not block streaming; unavailable social jobs fail explicitly
and the overall process remains nonzero. A streaming provider crash stops the
batch and cleans up all children. Platform 4xx/5xx/blocking still produce
private failure receipts while independent work continues within budget. View the
structured endpoint/error counts rather than treating every checkpoint as a new
error. The runtime will not silently fall back to the hosted quota.

The private adapter distinguishes `provider_login_required`, `provider_blocked`,
`provider_upstream_error` and `provider_internal_error` without returning upstream
exception text. Login/IP failures stop repeated calls to that endpoint within the
current job, after upstream has exhausted its own retries. Independent endpoints
continue; the job still records incomplete coverage and fails. Ordinary HTTP
400/404 and catalog identity mismatches retain their existing safeguards.
For a verified public Instagram profile the adapter can reuse the pinned web
reader on a mobile first-page connection failure, malformed JSON or HTTP 5xx.
It requires explicit public visibility (false or numeric zero) and a nonempty
page with stable IDs and codes. The returned web cursor carries its reader
across process restarts. Existing mobile cursors stay on mobile. Denials,
rate limits and unknown privacy never trigger this fallback. If posts remain unavailable, the job still
fails. Inspect `endpoint_errors` separately from the Reels coverage limit.
For a blocked bundled Instagram checkpoint after a private service cutover,
see [resuming on the original scraper](scraper-services.md#resume-blocked-instagram-jobs-after-switching-to-private-dns).
After a social endpoint exhausts its HTTP 429 retries, the client avoids further
calls to that endpoint for the current job; the incomplete job remains eligible
for a later retry. YouTube video descriptions can attach an existing song when
both an accepted streaming link and the video title identify it uniquely.
Cached details do not replace snapshots or prove a provider is accessible from Railway. See the dated
[run investigation](status.md#daily-sync-failure-investigation-2026-10-24-run-a108dbd1).

The sources support optional proxy settings. Only configure one if actual provider
errors show it is needed, and place its credential-bearing URL directly in Railway
service variables, never a command, commit or chat. Current allowlists include
`SPOTIFY_PROXY`, `APPLE_MUSIC_PROXY`, `YOUTUBE_PROXY`, `SOUNDCLOUD_PROXY`,
`TIKTOK_PROXY`, `INSTAGRAM_PROXY` and
`MUSIXMATCH_PROXY`. [Supervisor allowlists](../scripts/self_hosted_sync.py) are the
exact supported set, including narrowly scoped optional provider settings.

Source endpoints may make multiple requests internally; our HTTP attempt counts
measure local API calls plus official Spotify API calls, not every upstream fetch.
Self-hosting removes the Omkar hosted allowance, not platform limits, compute,
network or proxy costs. Apple artist play analytics still need an authorized
provider feed or a separate Apple Music for Artists export/import workflow.

## Rollback

Restore only the cron's Dockerfile Path to `Dockerfile` and Start Command to
`sh scripts/sync_artist_platforms.sh`, keep its Omkar key reference available,
and set `ARTIST_SCRAPER_MODE=hosted` / `ARTIST_SYNC_CATALOG_ENRICHMENT=0` explicitly
if switching modes outside the supervisor. Redeploy. Operator-disabled enrichment
jobs remain disabled; configuration does not silently unpause them later.
Existing source snapshots, metrics, lyric candidates, grants and catalog edits
remain stored. Do not reset PostgreSQL, delete assets or rerun migrations as a
rollback mechanism. Existing lyric candidate previews remain source-backed while
current profile/connection/grant/match authorization holds.


## Earlier verification evidence (2026-10-24)

- **545 PostgreSQL tests passed**, including existing private import/access tests,
  backend/credential separation, fingerprint isolation, source joins, lyric candidate
  authorization/preservation and interrupted-run checkpoint recovery.
- Django checks, migration-history/drift checks, generated schema consistency and
  whitespace checks passed. Domain models remain at 80; no migration was added.
- The final Docker image built successfully. With `--network none`, all eight
  pinned source processes started and the actual Django backend client reported
  eight ready health probes. No production secrets or database were supplied.
- Independent review's pause/read and interrupted-checkpoint findings were fixed
  and covered. Tests/build/probe receipts are ignored under
  `artifacts/selfhost-implementation/`.

This verifies local code, packaging and readiness. It does **not** verify a live
scrape from Railway egress; run the manual production verification after your
review, push and cron settings update. No code was committed/pushed by the agent,
and no Railway setting, deployment, production scrape or database schema changed.
