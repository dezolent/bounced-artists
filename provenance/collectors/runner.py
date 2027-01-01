"""Daily collection with a PostgreSQL process lock and immutable source snapshots."""
import hashlib
import os
import time
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, transaction
from django.db.models import Exists, Max, Q
from django.utils import timezone

from analytics.models import MetricDefinition, MetricObservation, MetricSeries, dimension_hash
from artists.models import ArtistProfileLink
from artists.customer_workspaces import collection_artists
from catalog.models import PlatformObject, RecordingPlatformMatch
from provenance.models import AuditEvent, EntityTarget, ReviewCandidate, ReviewItem, SourceRecord, SyncJob, SyncRun
from provenance.validation import SECRET_KEYS
from .checkpoints import CHECKPOINT_ERRORS, Continuation, Progress, content_hash, profile_scope
from .http import Budget, CollectionError, ENDPOINT_NAMES, safe_error_code
from .backends import bundled_instagram, credential, scraper_backend, topology
from .instagram_recovery import review_expired
from .cutover import instagram_resume_target, select_backend
from .private import UNAVAILABLE
from deploy.scrapers.contract import VERSION, category, utc
from .providers import PLATFORMS, REUSABLE_ENDPOINTS, SnapshotCache, collect, profile_locator
from . import catalog as catalog_discovery
from .catalog_services import enrichment_platform

JOB_TYPE = "daily_public_platform"
LOCK_ID = 1837012026

STREAMING_SERVICES = ("spotify", "spotify-audio-features", "apple-music", "soundcloud")
SOCIAL_SERVICES = ("youtube", "instagram", "tiktok")


def streaming_service_jobs(jobs):
    """Order all due streaming jobs before any social collection."""
    return sorted((job for job in jobs if enrichment_platform(job) in STREAMING_SERVICES),
                  key=lambda job: (STREAMING_SERVICES.index(enrichment_platform(job)),
                                   getattr(job.connection.artist, "bootstrap_key", "") != "dezolent", str(job.pk)))


def social_media_jobs(jobs):
    """Collect YouTube first, then Instagram and TikTok."""
    return sorted((job for job in jobs if enrichment_platform(job) in SOCIAL_SERVICES),
                  key=lambda job: (SOCIAL_SERVICES.index(enrichment_platform(job)), str(job.pk)))


def run_streaming_services(jobs, run_job):
    """Run all selected streaming jobs before considering social jobs."""
    return all(run_job(job) for job in jobs)


def run_social_media(jobs, run_job, *, rounds, slots, request_limit, total_budget, summary):
    """Finish the first pass before revisiting only advancing, incomplete profiles."""
    pending = [(job, request_limit, None) for job in jobs]
    for batch in range(rounds):
        following = []
        for job, remaining, ready_at in pending:
            if slots <= 0:
                summary["job_limit_reached"] = True
                return
            if total_budget.used >= total_budget.limit:
                summary["request_limit_reached"] = True
                return
            if ready_at and timezone.now() < ready_at:
                continue  # Never sleep through a provider outage.
            slots -= 1
            run = run_job(job, remaining, resume=bool(batch))
            if batch and run is not None:
                summary["resumed_batches"] = summary.get("resumed_batches", 0) + 1
            if summary.get("time_limit_reached"):
                return
            if run is None:  # No longer eligible, paused or throttled.
                continue
            counts = run.counts_json
            remaining -= counts["requests"]
            if remaining <= 0 and run.status == "failed":
                summary["job_request_limit_reached"] = True
            if counts.get("expired_review_id"):
                continue  # Never spend a second social round on a one-attempt approval.
            if not counts["advanced"] or remaining <= 0 or counts["outcome"] not in {"partial", "continuation"}:
                continue
            causes = {code for errors in counts["endpoint_errors"].values() for code in errors}
            causes.add(run.error_summary)
            if not causes <= {"batch_limit", "job_time_limit", "provider_upstream_error"}:
                continue
            ready_at = None
            if "provider_upstream_error" in causes:
                if batch:
                    continue
                ready_at = run.finished_at + timedelta(seconds=30)
            following.append((job, remaining, ready_at))
        if not following:
            break
        pending = following


def reserve_audio_request(organization_id):
    """Reserve a billable attempt before I/O; use a rolling day as a safe ceiling."""
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [1837012027])
        if AuditEvent.objects.filter(action='audio_features.request_reserved', created_at__gte=timezone.now() - timedelta(hours=24)).count() >= 10:
            return False
        AuditEvent.objects.create(organization_id=organization_id, action='audio_features.request_reserved', target_label='Audio feature request', change_json={'provider': 'musicae'})
        return True


def eligible_profiles():
    from portal.querysets import active_rows
    return active_rows(ArtistProfileLink.objects.filter(
        verification_status="verified", artist__in=collection_artists(), platform__slug__in=PLATFORMS,
    )).select_related("artist", "platform")


def safe_payload(value):
    """Providers can return credential-shaped fields, including SoundCloud tokens."""
    if isinstance(value, dict):
        return {k: safe_payload(v) for k, v in value.items()
                if str(k).lower().replace("-", "_") not in SECRET_KEYS | {"secret_token", "api_token", "token", "set_cookie"}}
    if isinstance(value, list):
        return [safe_payload(v) for v in value]
    return value


class MetricWriter:
    """Invocation-local lookups; never reuse state after a rolled-back job."""
    def __init__(self):
        self.definitions = {}
        self.series = {}
        self.revisions = {}


def record_metrics(source, obj, endpoint, body, day, *, writer=None, new_object=False):
    writer = writer or MetricWriter()
    if endpoint in {"spotify-track", "spotify-audio-features"}:
        return  # Official catalog metadata is separate from Omkar audience metrics.
    if endpoint == "channel-details":
        body = body.get("channel", {})
    elif endpoint == "video-details":
        body = body.get("video", {})
    stats = body.get("stats") or {}
    values = {key: stats.get(key, body.get(key)) for key in (
        "followers", "monthly_listeners", "world_rank", "plays", "likes", "reposts",
        "comments", "downloads", "tracks", "playlists", "playcount", "subscriber_count",
        "video_count", "view_count", "like_count", "comment_count", "follower_count",
        "following_count", "post_count", "play_count", "repost_count",
        "share_count", "save_count", "friend_count", "liked_video_count",
    )}
    if obj.service.slug == "tiktok" and obj.object_type in {"video", "usage_video"}:
        # TikTok calls its view counter play_count. Keep the native payload as
        # evidence, but normalize the observed counter for cross-platform views.
        values["view_count"] = values.pop("play_count")
    dimensions = [({"scope": "public"}, values)]
    for city in stats.get("top_cities") or []:
        if isinstance(city, dict):
            dimensions.append(({"scope": "public", **{k: city.get(k) for k in ("city", "region", "country")}}, {"city_listeners": city.get("listeners")}))
    pending = []
    for dims, metrics in dimensions:
        for code, raw in metrics.items():
            if raw is None or isinstance(raw, bool):
                continue
            try:
                value = Decimal(str(raw))
            except (InvalidOperation, ValueError):
                continue
            if not value.is_finite() or value < 0 or value >= 10 ** 18:
                continue
            definition_key = (obj.service_id, code)
            definition = writer.definitions.get(definition_key)
            if definition is None:
                definition, _ = MetricDefinition.objects.get_or_create(service=obj.service, code=code, definition_version=1, defaults={
                    "unit": "rank" if code == "world_rank" else "count",
                    "aggregation_rule": "rolling" if code in {"monthly_listeners", "city_listeners"} else "cumulative" if code in {"playcount", "plays", "view_count", "play_count", "downloads"} else "gauge", "period_type": "daily_snapshot",
                })
                writer.definitions[definition_key] = definition
            series_key = (source.organization_id, definition.pk, obj.pk, dimension_hash(dims))
            series = writer.series.get(series_key)
            if series is None:
                keys = dict(organization=source.organization, metric_definition=definition, platform_object=obj,
                            dimensions_hash=series_key[-1], source_method="omkar")
                # Social objects inserted in this transaction have no prior
                # series or revisions. Keep the shared streaming lookup path.
                if new_object and obj.service.slug in SOCIAL_SERVICES:
                    series = MetricSeries.objects.create(**keys, dimensions_json=dims)
                    writer.revisions[(series.pk, day)] = 0
                else:
                    series, _ = MetricSeries.objects.get_or_create(**keys, defaults={"dimensions_json": dims})
                writer.series[series_key] = series
            pending.append((series, value))
    if not pending:
        return
    end = day + timedelta(days=1)
    missing = {series.pk for series, _ in pending if (series.pk, day) not in writer.revisions}
    previous = dict(MetricObservation.objects.filter(series_id__in=missing, period_start=day, period_end=end)
                    .values("series_id").annotate(revision=Max("revision")).values_list("series_id", "revision")) if missing else {}
    observations, revisions = [], {}
    for series, value in pending:
        key = (series.pk, day)
        revision = revisions.get(key, writer.revisions.get(key, previous.get(series.pk, 0))) + 1
        observation = MetricObservation(series=series, period_start=day, period_end=end,
            observed_at=source.observed_at, value=value, source_record=source,
            revision=revision, quality_status="pending")
        # bulk_create skips save(); explicitly retain every field, relationship,
        # uniqueness and constraint validation before the atomic insert.
        observation.full_clean()
        observations.append(observation)
        revisions[key] = revision
    MetricObservation.objects.bulk_create(observations)
    writer.revisions.update(revisions)


@transaction.atomic
def persist(run, row, observed_at):
    from provenance.leases import fence
    fence(run.sync_job)
    conn = run.sync_job.connection
    if row.endpoint == "spotify-audio-features":
        from .audio_features import validate_feature_row
        if not validate_feature_row(run, row):
            return False
    payload = safe_payload(row.payload)
    if not isinstance(payload, dict):
        raise CollectionError("invalid_response_shape")
    digest = content_hash(payload)
    day = observed_at.replace(hour=0, minute=0, second=0, microsecond=0)
    collector = "musicae-rapidapi" if row.endpoint.startswith("spotify-audio-features") else "spotify-web-api" if row.endpoint == "spotify-track" else "omkar"
    scope = {}
    fingerprint = run.counts_json.get("profile_fingerprint")
    if fingerprint:
        scope["sync_run__counts_json__profile_fingerprint"] = fingerprint
    # Same-day retries reuse evidence only within the same backend/profile identity.
    key = (collector, row.endpoint, row.external_id)
    latest = getattr(run, "_latest_sources", None)
    if latest is None:
        previous = same_day_snapshots(run.sync_job, observed_at, fingerprint=fingerprint).filter(
            collector=collector, object_type=row.endpoint, external_id=row.external_id,
        ).values_list("payload_hash", "pk").first()
    else:
        previous = latest.get((day, *key))
    new_snapshot = previous is None or previous[0] != digest
    page = getattr(run, "_page", None)
    if not new_snapshot and row.kind not in {"track", "music"}:
        if page:
            page.page_committed(digest, previous[1])
        return False
    source = SourceRecord.objects.get(pk=previous[1], sync_run__sync_job=run.sync_job,
        payload_hash=digest, **scope) if not new_snapshot else None
    source = source or SourceRecord.objects.create(
        organization=conn.organization, sync_run=run, service=conn.service,
        collector=collector, collection_method="api" if collector in {"spotify-web-api", "musicae-rapidapi"} else "scraper",
        parser_version="spotify-audio-features-v1" if row.endpoint.startswith("spotify-audio-features") else "omkar-public-v1", object_type=row.endpoint, external_id=row.external_id,
        payload_hash=digest, payload_json=payload, observed_at=observed_at,
    )
    if page:
        page.page_committed(digest, source.pk)
    if row.kind != "collection" and row.endpoint != "spotify-audio-features":
        body = payload.get("channel", payload) if row.kind == "channel" else payload.get("video", payload) if row.endpoint == "video-details" else payload
        if conn.service.slug == "musixmatch":
            body = payload.get("track") if isinstance(payload.get("track"), dict) else payload
        obj, created = PlatformObject.objects.get_or_create(service=conn.service, object_type=row.kind,
            external_id=row.external_id, defaults={"url": (body.get("link") or body.get("external_urls", {}).get("spotify") or "")[:2048],
                "title": (body.get("name") or body.get("title") or "")[:300],
                "first_seen_at": observed_at, "last_seen_at": observed_at})
        if not created:
            PlatformObject.objects.filter(pk=obj.pk).update(last_seen_at=observed_at)
        if catalog_discovery.ensure_catalog_recording(conn, obj, source, row):
            run._catalog_created = getattr(run, "_catalog_created", 0) + 1
        if row.endpoint == "tiktok-music":
            from .tiktok_catalog import attach_music_matches
            attach_music_matches(conn, obj, source, row)
        if conn.service.slug == 'youtube' and row.endpoint == 'video-details':
            from .youtube_catalog import attach_youtube_match
            if attach_youtube_match(conn, obj, source, row):
                run._youtube_matched = getattr(run, '_youtube_matched', 0) + 1
        if conn.service.slug == "musixmatch":
            from .catalog_services import attach_catalog_match
            attach_catalog_match(conn, obj, source, row)
            if conn.service.slug == "musixmatch":
                from .lyrics import import_lyrics
                if import_lyrics(conn, obj, source, row):
                    run._lyrics_created = getattr(run, "_lyrics_created", 0) + 1
        if new_snapshot:
            record_metrics(source, obj, row.endpoint, payload, day, writer=getattr(run, "_metric_writer", None),
                           new_object=created)
        endpoint_types = {"track": ["track-details", "song-details", "spotify-track"], "video": ["video-details"], "post": ["post-details", "post-list-item"], "music": ["tiktok-music"]}.get(row.kind)
        # Social posts/videos are observations, not candidate song identities.
        # Preserve their evidence and metrics without requiring catalog review.
        if conn.service.slug in {"tiktok", "instagram"} and row.kind in {"video", "post"}:
            endpoint_types = None
        matched = RecordingPlatformMatch.objects.filter(platform_object=obj,
            recording__organization=conn.organization, recording__artist_grants__artist=conn.artist,
            recording__archived_at__isnull=True, review_status="accepted").exists() if endpoint_types else False
        reviewed = ReviewCandidate.objects.filter(target__artist=conn.artist,
            review_item__issue_type="platform_object_discovered", review_item__source_record__service=conn.service,
            review_item__source_record__external_id=row.external_id,
            review_item__source_record__object_type__in=endpoint_types).exists() if endpoint_types else False
        if endpoint_types and not matched and not reviewed:
            target, _ = EntityTarget.objects.get_or_create(organization=conn.organization, artist=conn.artist)
            review = ReviewItem.objects.create(source_record=source, issue_type="platform_object_discovered")
            ReviewCandidate.objects.create(review_item=review, target=target)
    if latest is not None:
        latest[(day, *key)] = (digest, source.pk)
    return new_snapshot


def job_profile(job):
    conn = job.connection
    if enrichment_platform(job) in {"spotify-audio-features", "musixmatch"}:
        from .catalog_services import seed_profile
        return seed_profile(job)
    if conn.status != "active" or not conn.artist_id or conn.organization_id != conn.artist.organization_id or conn.service.slug not in PLATFORMS:
        return None
    try:
        link = eligible_profiles().filter(pk=job.cursor_json.get("profile_link_id"), artist=conn.artist, platform=conn.service).first()
    except (ValidationError, ValueError, TypeError):
        return None
    if link:
        profile_locator(conn.service.slug, link.url)
    return link


def same_day_snapshots(job, now, *, fingerprint=None):
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    scope = {"sync_run__counts_json__profile_fingerprint":fingerprint} if fingerprint else {}
    return SourceRecord.objects.filter(
        profile_scope(job), sync_run__sync_job=job, organization=job.connection.organization, **scope,
        service=job.connection.service, observed_at__gte=day,
        observed_at__lt=day + timedelta(days=1), parser_version__in={"omkar-public-v1", "spotify-audio-features-v1"},
    ).order_by("collector", "object_type", "external_id", "-observed_at", "-created_at", "-id").distinct("collector", "object_type", "external_id")


def profile_fingerprint(platform, url, *, backend=None):
    locator = profile_locator({"spotify-audio-features":"spotify", "musixmatch":"spotify"}.get(platform,platform), url)
    if platform == "apple-music":
        # Song details vary by storefront even when the artist ID is unchanged.
        country = urlsplit(url).path.strip("/").split("/")[0].lower()
        locator = f"{country}:{locator}"
    backend = backend or scraper_backend(platform)
    suffix = "" if backend.mode == "hosted" else f"\0{backend.identity}"
    return hashlib.sha256(f"{platform}\0{locator}{suffix}".encode()).hexdigest()


def retry_snapshots(job, now, force, *, fingerprint=None):
    cache = SnapshotCache()
    cache.day = now.date()
    if fingerprint is None:
        link = job_profile(job)
        if not link:
            return cache
        fingerprint = profile_fingerprint(enrichment_platform(job), link.url)
    previous = SyncRun.objects.filter(sync_job=job).exclude(
        error_summary__in=["invalid_scraper_backend", "invalid_scraper_url", "missing_scraper_url", "unsafe_backend_switch"]
    ).order_by("-started_at", "-created_at", "-id").first()
    if force or not previous or previous.status != "failed" or previous.counts_json.get("profile_fingerprint") != fingerprint:
        return cache
    for endpoint, external_id, payload in same_day_snapshots(job, now).filter(
        object_type__in=REUSABLE_ENDPOINTS, sync_run__counts_json__profile_fingerprint=fingerprint,
    ).values_list("object_type", "external_id", "payload_json"):
        if isinstance(payload, dict) and not payload.get("error") and not payload.get("error_code"):
            if endpoint == "tiktok-video":
                metadata = payload.get("_collection")
                if not isinstance(metadata, dict) or metadata.get("endpoint") != "tiktok-videos-details":
                    continue  # List evidence must never satisfy a failed detail fetch.
            if endpoint == "post-details":
                # Requests use the shortcode; SourceRecord keeps the numeric ID.
                external_id = payload.get("code")
                if not isinstance(external_id, str):
                    continue
            cache[(endpoint, external_id)] = payload
    return cache


def eligible_job(pk, *, force=False, inventory=False, review_blocked=False):
    from portal.querysets import active_rows
    from provenance.models import Connection
    jobs = active_rows(SyncJob.objects.filter(pk=pk, enabled=True, job_type=JOB_TYPE,
        connection__in=active_rows(Connection.objects.all()),
        connection__artist__in=active_rows(collection_artists()), connection__status="active"))
    if not force and not inventory:
        jobs = jobs.filter(Q(next_run_at__isnull=True) | Q(next_run_at__lte=timezone.now()))
    job = jobs.select_related("connection__artist", "connection__service", "connection__organization").first()
    if (not job or not isinstance(job.cursor_json, dict) or job.cursor_json.get("provider_paused")
            or (job.cursor_json.get("blocked") and not (force or (inventory and review_blocked)))
            or enrichment_platform(job) not in STREAMING_SERVICES + SOCIAL_SERVICES
            or job.connection.artist.organization_id != job.connection.organization_id):
        return None
    return job


def write_guard(job, link):
    """Re-evaluated under the job row lock, including in the unleased cron."""
    conn = job.connection
    key = "seed_profile_link_id" if "seed_profile_link_id" in job.cursor_json else "profile_link_id"
    profile = eligible_profiles().filter(pk=link.pk, artist_id=conn.artist_id,
        platform_id=link.platform_id, url=link.url, artist__organization_id=conn.organization_id)
    from portal.querysets import active_rows
    from provenance.models import Connection
    guard = active_rows(SyncJob.objects.filter(Exists(profile), pk=job.pk, enabled=True, job_type=JOB_TYPE,
        connection__in=active_rows(Connection.objects.all()), connection__artist__in=active_rows(collection_artists()),
        updated_at=job.updated_at, lease_token=job.lease_token, connection_id=conn.pk,
        connection__organization_id=conn.organization_id, connection__artist_id=conn.artist_id,
        connection__service_id=conn.service_id, connection__status="active",
        connection__service__slug=conn.service.slug, **{"cursor_json__"+key:str(link.pk)}))
    if job.lease_token or "expired_instagram_review" in job.cursor_json:
        # QuerySet.update and provider-wide controls may bypass auto_now.
        for flag in ("blocked","provider_paused","resume_bundled_instagram","expired_instagram_review","enrichment"):
            if flag in job.cursor_json:
                guard = guard.filter(**{"cursor_json__"+flag:job.cursor_json[flag]})
            else:
                guard = guard.exclude(cursor_json__has_key=flag)
    return guard


def execute_job(job, *, summary, total_budget, job_request_limit=1000, job_time_limit=300,
                force=False, progress=None, feature_access=None, queued=False):
    """Return the durable receipt, or None when no attempt could start."""
    try:
        total_budget.check_time()
    except CollectionError:
        summary["time_limit_reached"] = True
        return None
    budget = Budget(job_request_limit, parent=total_budget, seconds=job_time_limit)
    from .policy import is_throttled, reserve_attempt
    lease = job.lease_token
    job_id, original_platform = str(job.pk), enrichment_platform(job)
    was_blocked = isinstance(job.cursor_json, dict) and job.cursor_json.get("blocked")

    def skip(reason):
        summary["skipped"] += 1
        if progress:
            progress(dict(event="job_skipped", job_id=job_id, platform=original_platform,
                          status="skipped", reason=reason))

    job = eligible_job(job.pk, force=force)
    if job and (job.lease_token != lease or queued != bool(lease)):
        if queued:
            raise Continuation("lease_lost")
        return skip("lease_mismatch")
    if not job:
        return skip("blocked" if was_blocked and not force else "ineligible")
    if is_throttled(enrichment_platform(job)):
        return skip("provider_throttled")
    platform = enrichment_platform(job)
    if queued:
        budget.reserve = lambda: reserve_attempt(platform)
    try:
        link = job_profile(job)
    except (CollectionError, ValueError, TypeError, AttributeError):
        link = None
    if not link:
        return skip("invalid_profile")
    if queued:
        from provenance.leases import binding
        if job.queue_binding != binding(job, link, timezone.now()):
            raise Continuation("lease_lost")
    job._cron_lock = getattr(total_budget,"cron_lock",False)
    job._write_guard = write_guard(job, link)
    # Keep the public profile URL fingerprint compatible. A newly verified
    # link with the same locator must not inherit another link's detail cache.
    if platform in SOCIAL_SERVICES:
        job._profile_binding = content_hash([str(value) for value in
            (link.pk, job.connection.organization_id, job.connection.artist_id, job.connection.service_id)])
    if not queued:
        # The exclusive cron lock proves no earlier unleased writer is alive.
        SyncRun.objects.filter(sync_job=job, lease_token=None, status="running").update(
            status="failed", finished_at=timezone.now(), error_summary="interrupted")
    started = timezone.now()
    from provenance.leases import fence
    budget.task_id = getattr(total_budget, "task_id", None)
    telemetry = {}
    if queued:
        from .policy import due_at
        from provenance.leases import route
        telemetry = {"task_id":budget.task_id, "queue":route(job), "dispatch":"queue",
            "queue_wait_seconds":round(max(0, (started-job.offered_at).total_seconds()), 3),
            "dispatch_lag_seconds":round(max(0, (job.offered_at-due_at(job, started)).total_seconds()), 3)}
    remote, fallback = topology()
    review = review_expired(job, started, link=link) if platform == "instagram" else None
    reviewed_checksum = None
    if review:
        if queued or force or review.status != "approved" or platform in fallback:
            return skip("expired_instagram")
        reviewed_checksum = job.cursor_json["continuation"]["checksum"]
        telemetry["expired_review_id"] = job.cursor_json["expired_instagram_review"]
    elif "expired_instagram_review" in job.cursor_json:
        return skip("invalid_review")
    layout = "remote" if platform in remote else "bundled"
    resume = "resume_bundled_instagram" in job.cursor_json
    try:
        if resume:
            if (queued or force or platform != "instagram" or
                    os.environ.get("ARTIST_SCRAPER_CONTRACT") != VERSION):
                raise CollectionError("unsafe_backend_switch")
            configured = scraper_backend(platform)
            if review and platform in remote:
                credential(platform)
            backend = bundled_instagram() if review else instagram_resume_target(job, started, link=link)
            if (configured.mode != "self_hosted" or configured.revision != backend.revision or
                    (platform not in remote and configured != backend)):
                raise CollectionError("unsafe_backend_switch")
            layout, may_fallback = "bundled", False
        else:
            backend, may_fallback = select_backend(job, platform, started)
    except CollectionError as exc:
        if review:
            return skip(safe_error_code(exc))
        # Configuration failures are isolated. Never seal or mutate the cursor
        # under the wrong backend, even for a forced or queued attempt.
        code = safe_error_code(exc)
        with transaction.atomic():
            fence(job)
            counts = {**telemetry, "topology":layout,"outcome":"configuration","requests":0,"advanced":False,
                      "incomplete":True,"endpoint_errors":{"ready":{code:1}}}
            run = SyncRun.objects.create(sync_job=job,lease_token=lease,status="failed",started_at=started,
                finished_at=timezone.now(),error_summary=code,counts_json=counts)
            if queued:
                job.next_run_at = started + timedelta(hours=1)
                job.queue_binding = job.lease_token = job.claimed_at = job.lease_until = None
                job.save(update_fields=["queue_binding","lease_token","claimed_at","lease_until","next_run_at","updated_at"])
        summary["failed"] += 1
        if progress:
            progress(dict(event="job_finished",job_id=str(job.pk),run_id=str(run.pk),platform=platform,
                          status="failed",error_code=code,category=category(code),**counts))
        return run
    if queued:
        job._backend_identity = backend.identity
    expected_revision = scraper_backend(platform).revision
    budget.hosted_fallback = platform in remote and backend.mode == "hosted"
    fingerprint = profile_fingerprint(platform, link.url, backend=backend)
    checkpoint = Progress(job, fingerprint, started, force=force, queued=queued,
                          reviewed_checksum=reviewed_checksum) if platform in SOCIAL_SERVICES else None
    if review:
        telemetry.update(window=review.window, bundled_resume=True)
    if checkpoint:
        checkpoint.self_hosted = backend.mode == "self_hosted"
        job._legacy_window = checkpoint.legacy_window
    reuse = retry_snapshots(job, started, force, fingerprint=fingerprint)
    day = started.replace(hour=0, minute=0, second=0, microsecond=0)
    latest_sources = {(day, collector, endpoint, external_id): (digest, pk)
        for collector, endpoint, external_id, digest, pk in same_day_snapshots(
            job, started, fingerprint=fingerprint).values_list("collector", "object_type", "external_id", "payload_hash", "pk")}
    try:
        with transaction.atomic():
            fence(job)
            run = SyncRun.objects.create(sync_job=job, lease_token=lease, status="running", started_at=started,
                counts_json={**telemetry, "profile_fingerprint": fingerprint, "profile_binding":getattr(job,"_profile_binding",None),
                             "scraper_backend":backend.mode, "backend_identity":backend.identity, "scraper_revision":backend.revision})
    except Continuation:
        if queued:
            raise
        return skip("write_guard")
    budget.job_id, budget.run_id = str(job.pk), str(run.pk)
    budget.attempt = job.cursor_json.get("retry_count", 0) + 1
    run._metric_writer = MetricWriter()
    run._latest_sources = latest_sources
    outcome = "running"
    count, incomplete, error, rows_seen = 0, False, "", 0
    seed_count = None
    seed_cursor = ""
    seeds_processed = 0
    endpoint_errors = {}
    provider_limits = checkpoint.state.setdefault("provider_limits", {}) if checkpoint else {}
    before = budget.used
    job_started_at = time.monotonic()
    persist_seconds = 0.0
    checkpoint_at = time.monotonic()

    def counts():
        return {**telemetry, "outcome":outcome, "http_retries":budget.retries,
                "bundled_resume":resume,
                "topology":layout if backend.mode=="self_hosted" or budget.hosted_fallback else backend.mode,
                "dispatch":"queue" if queued else "cron", "service_stats":budget.service_stats,
                "hosted_fallback":budget.hosted_fallback, "expected_revision":expected_revision,
                "retry_count":job.cursor_json.get("retry_count", 0),
                "processed":checkpoint.state["processed"] if checkpoint else None,
                "advanced":bool(checkpoint and checkpoint.advanced),
                "profile_binding":getattr(job,"_profile_binding",None),
                **(checkpoint.remaining() if checkpoint else {}),
                "fetch_seconds":round(budget.fetch_seconds, 3), "retry_seconds":round(budget.retry_seconds, 3),
                "window":checkpoint.state["window"] if checkpoint else None,
                "profile_fingerprint": fingerprint, "scraper_backend":backend.mode, "backend_identity":backend.identity, "scraper_revision":backend.revision, "catalog_seed_count":seed_count, "catalog_seed_cursor":seed_cursor, "catalog_seeds_processed":seeds_processed, "snapshots_created": count, "snapshots_reused": reuse.hits,
                "rows_seen": rows_seen, "requests": budget.used - before,
                "incomplete": incomplete, "provider_limits": provider_limits.copy(),
                "catalog_recordings_created": getattr(run, "_catalog_created", 0),
                "youtube_recordings_matched": getattr(run, "_youtube_matched", 0),
                "lyrics_candidates_created": getattr(run, "_lyrics_created", 0),
                "elapsed_seconds": round(time.monotonic() - job_started_at, 3),
                "persist_seconds": round(persist_seconds, 3),
                "endpoint_errors": {endpoint: errors.copy() for endpoint, errors in endpoint_errors.items()}}

    def emit(event, endpoint=""):
        if progress:
            progress_counts = counts()
            progress_counts.pop("profile_fingerprint")
            progress_counts.pop("profile_binding")
            progress({"event": event, "category":category(error), "job_id": str(job.pk), "run_id": str(run.pk),
                      "platform": enrichment_platform(job), "status": run.status,
                      "phase": "streaming" if enrichment_platform(job) in STREAMING_SERVICES else "social",
                      "endpoint": endpoint, "error_code": error, **progress_counts})

    @transaction.atomic
    def save_progress():
        fence(job)
        # A recovered lease can close this receipt while a request is in flight.
        run.counts_json = counts()
        if not SyncRun.objects.filter(pk=run.pk, status="running", lease_token=lease).update(
                counts_json=run.counts_json, updated_at=timezone.now()):
            raise Continuation("lease_lost")

    def rows():
        nonlocal backend, fingerprint, checkpoint, provider_limits
        if resume and platform in remote:
            from scripts.self_hosted_sync import RuntimeFailure, instagram_recovery_provider
            try:
                with instagram_recovery_provider(budget) as token:
                    yield from collect(platform, link.url, budget, recovery_token=token, **options)
            except RuntimeFailure:
                raise CollectionError("provider_startup_unavailable") from None
            return
        try:
            yield from collect(platform, link.url, budget, **options)
            return
        except CollectionError as exc:
            if (not may_fallback or rows_seen or budget.retry_after or not os.environ.get("OMKAR_API_KEY")
                    or str(exc) not in UNAVAILABLE | {"provider_upstream_error"}):
                raise
        # The primary failed before producing any evidence. Keep its failed
        # request and correlation in the receipt and spend the same budgets.
        budget.hosted_fallback = True
        backend = scraper_backend(platform, hosted=True)
        fingerprint = profile_fingerprint(platform, link.url, backend=backend)
        if checkpoint:
            checkpoint = Progress(job, fingerprint, started, queued=queued)
            checkpoint.self_hosted = False
            options["progress"] = checkpoint
            provider_limits = checkpoint.state.setdefault("provider_limits", {})
        run._latest_sources = {}
        reuse.clear()
        save_progress()
        emit("hosted_fallback")
        yield from collect(platform, link.url, budget, **options)

    emit("job_started")
    if budget.hosted_fallback:
        emit("hosted_fallback")
    stream = rows()
    try:
        if checkpoint and checkpoint.invalid:
            raise CollectionError("invalid_checkpoint")
        unavailable = set(os.environ.get('ARTIST_SCRAPER_UNAVAILABLE', '').split(','))
        if enrichment_platform(job).replace('-', '_') in unavailable:
            raise CollectionError('provider_startup_unavailable')
        options = {"reuse": reuse}
        if checkpoint:
            options["progress"] = checkpoint
        if enrichment_platform(job) == "spotify-audio-features":
            options["feature_access"] = feature_access
            options["reserve_request"] = lambda: reserve_audio_request(job.connection.organization_id)
        if job.connection.service.slug == "tiktok":
            from .tiktok_catalog import music_context
            options["music_ids"], options["is_artist_music"] = music_context(job)
            checkpoint.music_ids.update(options["music_ids"])
        if enrichment_platform(job) in {"spotify-audio-features", "musixmatch"}:
            from .catalog_services import catalog_seeds
            options["catalog_seeds"] = catalog_seeds(job)
            seed_count = len(options["catalog_seeds"])
            prior = SyncRun.objects.filter(sync_job=job,
                counts_json__profile_fingerprint=fingerprint, counts_json__has_key="catalog_seed_cursor").exclude(
                    counts_json__catalog_seed_cursor="").exclude(pk=run.pk).order_by("-started_at","-created_at","-pk").first()
            def marker(seed):
                return seed["recording_id"] + ":" + seed["external_id"]
            previous_cursor = prior.counts_json.get("catalog_seed_cursor", "") if prior else ""
            markers = [marker(seed) for seed in options["catalog_seeds"]]
            if previous_cursor in markers:
                offset = markers.index(previous_cursor) + 1
                options["catalog_seeds"] = options["catalog_seeds"][offset:] + options["catalog_seeds"][:offset]
                seed_cursor = previous_cursor
            def seed_finished(seed):
                nonlocal seed_cursor, seeds_processed
                seed_cursor = marker(seed)
                seeds_processed += 1
                save_progress()
            options["seed_finished"] = seed_finished
        for row in stream:
            budget.check_time()
            if review and row.endpoint == "user-profile" and row.external_id != review.locator:
                raise CollectionError("profile_identity_mismatch")
            run._page = checkpoint if checkpoint and checkpoint.page_key == (row.endpoint, row.external_id) else None
            if run._page and checkpoint.replaying:
                continue  # The verified page was already published, possibly on a prior UTC day.
            if (row.endpoint == "tiktok-video" and ("tiktok-video", row.external_id) in reuse
                    and row.payload.get("_collection", {}).get("endpoint") != "tiktok-videos-details"):
                # Replaying an unsaved tail must not regress a committed detail
                # to its earlier list counters, then create two fake revisions.
                continue
            observed_at = timezone.now()
            row_day = observed_at.replace(hour=0, minute=0, second=0, microsecond=0)
            if row_day != day:
                # A long invocation may cross midnight: old hashes cannot
                # suppress the next day's evidence or metric observations.
                run._latest_sources = None
            persist_started = time.monotonic()
            try:
                count += persist(run, row, observed_at)
            except DatabaseError:
                emit("persistence_error", row.endpoint)
                raise
            finally:
                persist_seconds += time.monotonic() - persist_started
            if checkpoint:
                checkpoint.errors += int(row.incomplete)
            rows_seen += 1
            incomplete |= row.incomplete
            if row.limited:
                provider_limits[row.endpoint] = {"returned": len(row.payload.get("results", [])),
                                                 "reported_total": row.payload.get("total_count")}
            if row.incomplete:
                endpoint = row.endpoint.removesuffix("-unavailable")
                code = safe_error_code(CollectionError(row.payload.get("error_code", "provider_collection_truncated")))
                errors = endpoint_errors.setdefault(endpoint, {})
                errors[code] = errors.get(code, 0) + 1
                if code in {"http_429","http_401","http_403"} or budget.retry_after:
                    raise CollectionError(code)
            elapsed = time.monotonic() - checkpoint_at
            if rows_seen == 1 or row.incomplete or rows_seen % 25 == 0 or elapsed >= 15:
                save_progress()
                emit("job_progress", row.endpoint)
                checkpoint_at = time.monotonic()
        budget.check_time()
        if checkpoint and not incomplete and any(checkpoint.remaining().values()):
            raise CollectionError("invalid_checkpoint")
        if incomplete:
            audio_errors = endpoint_errors.get("spotify-audio-features", {})
            for code in ('rapid_audio_provider_blocked', 'http_401', 'http_403', 'http_429', 'spotify_audio_features_access_unavailable'):
                if code in audio_errors:
                    raise CollectionError(code)
            causes = [code for errors in endpoint_errors.values() for code in errors]
            raise CollectionError(next((code for code in causes if code in CHECKPOINT_ERRORS),
                                       causes[0] if causes else "provider_collection_truncated"))
    except CollectionError as exc:
        incomplete = True
        error = safe_error_code(exc)
        endpoint = getattr(exc, "endpoint", "")
        if endpoint in ENDPOINT_NAMES:
            errors = endpoint_errors.setdefault(endpoint, {})
            errors[error] = errors.get(error, 0) + 1
    except DatabaseError:
        # A database outage is global. Stop the coordinator instead of
        # treating subsequent jobs as independent provider failures.
        raise
    except Exception:
        incomplete = True
        error = "unexpected_collection_error"
    finally:
        stream.close()
    if incomplete:
        for code in ("http_429","http_401","http_403","provider_login_required","provider_blocked"):
            if any(code in errors for errors in endpoint_errors.values()):
                error = code
                break
    from .policy import schedule
    if error in {"time_limit", "request_limit", "job_request_limit", "job_time_limit"}:
        summary[error+"_reached"] = True
    run.status = "failed" if error else "succeeded"
    run.finished_at = timezone.now()
    run.error_summary = error
    try:
        with transaction.atomic():
            fence(job)
            outcome = schedule(job, platform, error, checkpoint, budget, queued, count)
            run.counts_json = counts()
            run.save(update_fields=["status", "finished_at", "counts_json", "error_summary", "updated_at"])
            if queued:
                job.queue_binding = job.lease_token = job.claimed_at = job.lease_until = None
            job.save(update_fields=["cursor_json", "next_run_at", "updated_at"]+
                     (["queue_binding","lease_token","claimed_at","lease_until"] if queued else []))
    except Continuation as exc:
        if queued:
            raise
        error, outcome = safe_error_code(exc), "interrupted"
        incomplete = True
        run.status, run.error_summary = "failed", error
        run.counts_json = counts()
        SyncRun.objects.filter(pk=run.pk, status="running", lease_token=lease).update(
            status="failed", error_summary=error, counts_json=run.counts_json, finished_at=run.finished_at)
    emit("job_finished")
    summary["failed" if error else "succeeded"] += 1
    summary["snapshots"] += count
    return run

def run_due(*, request_limit=18000, job_request_limit=1000, job_limit=250, artist=None, force=False,
            progress=None, time_limit=7200, job_time_limit=300, social_rounds=1, retry_job=None):
    remote, _ = topology()
    if not 1 <= social_rounds <= 6:
        raise CollectionError("invalid_social_rounds")
    if not 1 <= job_limit <= 10000:
        raise CollectionError("invalid_job_limit")
    total_budget = Budget(request_limit, seconds=time_limit)
    Budget(job_request_limit, seconds=job_time_limit)  # Validate before creating any run receipts.
    summary = {"succeeded": 0, "failed": 0, "skipped": 0, "snapshots": 0, "requests": 0, "locked": False, "social_blocked": False}
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [LOCK_ID])
        acquired = cursor.fetchone()[0]
    if not acquired:
        summary["locked"] = True
        return summary
    try:
        now = timezone.now()
        if os.getenv("ARTIST_SYNC_MODE", "cron") != "cron" or SyncJob.objects.filter(lease_until__gt=now).exists():
            summary["locked"] = True
            return summary
        from provenance.leases import check_cron_lock, recover
        total_budget.cron_lock = True
        with transaction.atomic():
            for expired in SyncJob.objects.select_for_update().filter(lease_until__lte=now):
                recover(expired, now)
        feature_access = {}  # One app-level 403 is shared across this invocation's artist jobs.
        jobs = SyncJob.objects.filter(job_type=JOB_TYPE, enabled=True).select_related("connection__artist", "connection__service", "connection__organization")
        if not force:
            jobs = jobs.filter(Q(next_run_at__isnull=True) | Q(next_run_at__lte=now))
        if artist:
            jobs = jobs.filter(connection__artist_id=artist)
        if retry_job:
            jobs = jobs.filter(pk=retry_job)
            latest = SyncRun.objects.filter(sync_job_id=retry_job).order_by("-created_at","-pk").values_list("status",flat=True).first()
            if force or latest != "failed":
                summary["skipped"] = 1
                return summary
        jobs = [job for job in jobs if not (isinstance(job.cursor_json, dict) and job.cursor_json.get("provider_paused"))]
        streaming = streaming_service_jobs(jobs)
        social = social_media_jobs(jobs)
        ordered = streaming + social
        if retry_job and not ordered:
            summary["skipped"] = 1
            return summary
        if len(ordered) > job_limit:
            summary["job_limit_reached"] = True
            if len(streaming) > job_limit:
                summary["social_blocked"] = True
        results = {}
        def run_job(job, remaining=job_request_limit, *, resume=False):
            check_cron_lock()
            attempt = dict(failed=0, succeeded=0, skipped=0, snapshots=0)
            run = execute_job(job, summary=attempt, total_budget=total_budget,
                job_request_limit=remaining, job_time_limit=job_time_limit,
                force=force and not resume, progress=progress, feature_access=feature_access)
            summary["snapshots"] += attempt["snapshots"]
            summary.update({k:v for k,v in attempt.items() if k.endswith("_limit_reached")})
            if run is not None:
                results[job.pk] = run.status
            elif attempt["skipped"]:
                results.setdefault(job.pk, "skipped")
            return run

        def run_streaming(job):
            if total_budget.used >= total_budget.limit:
                summary["request_limit_reached"] = True
                return False
            run_job(job)
            return not summary.get("time_limit_reached")

        streaming_complete = run_streaming_services(streaming[:job_limit], run_streaming)
        if not streaming_complete or len(streaming) > job_limit or (not remote and any(v != "succeeded" for v in results.values())):
            summary["social_blocked"] = bool(social)
        else:
            remaining = max(0, job_limit - len(streaming))
            run_social_media(social[:remaining], run_job, rounds=social_rounds, slots=remaining,
                             request_limit=job_request_limit, total_budget=total_budget, summary=summary)
        check_cron_lock()
        for status in results.values():
            summary[status] += 1
        summary["requests"] = total_budget.used
        return summary
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [LOCK_ID])
