"""Read-only topology checks shared by preflight and the fenced job runner."""
from datetime import timedelta
import os

from django.utils import timezone

from provenance.models import SyncRun
from .backends import SCRAPER_PLATFORMS, bundled_instagram, scraper_backend, topology
from .checkpoints import CHECKPOINT_ERRORS, validate_state
from .http import CollectionError
from .policy import is_throttled


def inspect_switch(job, backend, now=None):
    now = now or timezone.now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    cursor = job.cursor_json if isinstance(job.cursor_json, dict) else {}
    pending = cursor.get("continuation")
    receipts = SyncRun.objects.filter(sync_job=job)
    # Never let a more recent startup failure hide the original binding.
    earlier = receipts.filter(sourcerecord__observed_at__gte=midnight,
                              sourcerecord__observed_at__lt=midnight + timedelta(days=1))
    different = earlier.exclude(counts_json__backend_identity=backend.identity).exists()
    incompatible = False
    if isinstance(pending, dict) and isinstance(pending.get("identity"), str):
        fingerprint = pending["identity"].rsplit(":", 1)[-1]
        bindings = receipts.filter(counts_json__profile_fingerprint=fingerprint).exclude(
            counts_json__backend_identity__isnull=True).order_by().values_list(
                "counts_json__backend_identity", flat=True).distinct()[:2]
        incompatible = list(bindings) != [backend.identity]
    return {"job_id":str(job.pk), "open_checkpoint":"continuation" in cursor,
            "checkpoint_conflict":incompatible, "same_day_conflict":different,
            "safe":not (incompatible or different)}


def instagram_resume_target(job, now, *, link=None):
    target, window = original_instagram(job, now, link=link)
    if not now.date() - timedelta(days=6) <= window <= now.date():
        raise CollectionError("unsafe_backend_switch")
    return target


def original_instagram(job, now, *, link=None):
    """Validate the original receipt, sealed cursor and current ownership before resuming."""
    from .runner import job_profile, profile_fingerprint

    conn = job.connection
    if conn.service.slug != "instagram" or not isinstance(job.cursor_json, dict):
        raise CollectionError("unsafe_backend_switch")
    pending = job.cursor_json.get("continuation")
    window = validate_state(pending)
    link = link or job_profile(job)
    if (not link
            or pending.get("owner") != f"{conn.organization_id}:{conn.artist_id}:{conn.service_id}"):
        raise CollectionError("unsafe_backend_switch")
    target = bundled_instagram()
    fingerprint = profile_fingerprint("instagram", link.url, backend=target)
    identity = f"{job.pk}:{link.pk}:{conn.pk}:{fingerprint}"
    if (pending["identity"] != identity or
            job.cursor_json.get("resume_bundled_instagram", identity) != identity or
            not inspect_switch(job, target, now)["safe"]):
        raise CollectionError("unsafe_backend_switch")
    return target, window


def requires_instagram_review(job, run):
    """A plain retry must not lose the block while a recovery check is failing."""
    cursor = job.cursor_json
    if not isinstance(cursor, dict) or job.connection.service.slug != "instagram":
        return False
    if "resume_bundled_instagram" in cursor:
        return True
    return bool(cursor.get("blocked") and "continuation" in cursor and run
                and run.error_summary == "provider_upstream_error" and isinstance(run.counts_json, dict)
                and run.counts_json.get("backend_identity") == bundled_instagram().identity)


def can_resume_instagram(job, run, now):
    """Operator action eligibility, checked again under the job lock on POST."""
    if (os.getenv("ARTIST_SYNC_MODE", "cron") != "cron" or not job.enabled or job.lease_token
            or job.connection.service.slug != "instagram" or not isinstance(job.cursor_json, dict)
            or not job.cursor_json.get("blocked") or job.cursor_json.get("provider_paused")
            or not run or run.sync_job_id != job.pk or run.status != "failed"
            or not isinstance(run.counts_json, dict) or is_throttled("instagram")):
        return False
    # After an approved recovery stalls, permit another reviewed attempt on the
    # same binding. Never clear a checkpoint error through this action.
    if "resume_bundled_instagram" in job.cursor_json:
        if run.error_summary in CHECKPOINT_ERRORS:
            return False
    elif run.error_summary != "provider_upstream_error":
        return False
    try:
        target = instagram_resume_target(job, now)
    except (CollectionError, ValueError, AttributeError, TypeError):
        return False
    return run.counts_json.get("backend_identity") == target.identity


def select_backend(job, platform, now):
    backend = scraper_backend(platform)
    if platform not in SCRAPER_PLATFORMS:
        return backend, False
    remote, fallback = topology()
    report = inspect_switch(job, backend, now)
    if not report["safe"]:
        if platform in fallback:
            hosted = scraper_backend(platform, hosted=True)
            if inspect_switch(job, hosted, now)["safe"]:
                return hosted, False
        raise CollectionError("unsafe_backend_switch")
    return backend, (platform in remote and platform in fallback and not report["open_checkpoint"]
                     and inspect_switch(job, scraper_backend(platform, hosted=True), now)["safe"])


def queue_backend(platform):
    """Resolve the supervisor's exact loopback binding without provider credentials."""
    from .backends import bundled_provider, scraper_mode, variable
    remote, fallback = topology()
    if fallback:
        raise CollectionError("invalid_provider_selection")
    if platform in SCRAPER_PLATFORMS and platform not in remote and scraper_mode() == "self_hosted":
        expected = bundled_provider(platform)
        if os.getenv(variable(platform, "URL")) and scraper_backend(platform) != expected:
            raise CollectionError("invalid_scraper_backend")
        return expected
    return scraper_backend(platform)


def queue_topology():
    """Public backend identities only. Both supervisor and dispatcher must agree."""
    from .checkpoints import content_hash
    return content_hash({key:queue_backend(key).identity for key in sorted(SCRAPER_PLATFORMS)})


def queue_review(job, now, link, *, details=None):
    """Same policy at preflight, claim and delivery. Never repair a checkpoint here."""
    from .catalog_services import enrichment_platform
    from .runner import profile_fingerprint
    platform = enrichment_platform(job)
    cursor = job.cursor_json
    if not isinstance(cursor, dict):
        return "invalid_checkpoint", None
    try:
        backend = queue_backend(platform)
        result = inspect_switch(job, backend, now) if platform in SCRAPER_PLATFORMS else None
        if result and details is not None:
            for key in ("open_checkpoint", "checkpoint_conflict", "same_day_conflict"):
                details[key] = result[key]
        if platform == "instagram":
            from .instagram_recovery import expired_window
            window = expired_window(job, now)
            if window:
                if details is not None:
                    details["checkpoint_window"] = window
                return "expired_instagram", None
        if "expired_instagram_review" in cursor:
            return "invalid_checkpoint", None
        if "resume_bundled_instagram" in cursor:
            return "finish_reviewed_cron", None
        if cursor.get("blocked"):
            return "blocked", None
        if result:
            if result["checkpoint_conflict"]:
                return "checkpoint_conflict", None
            if result["same_day_conflict"]:
                return "same_day_conflict", None
        if not link:
            return "invalid_profile", None
        if "continuation" in cursor:
            state = cursor["continuation"]
            window = validate_state(state)
            conn = job.connection
            fingerprint = profile_fingerprint(platform, link.url, backend=backend)
            owner = f"{conn.organization_id}:{conn.artist_id}:{conn.service_id}"
            if (state["identity"] != f"{job.pk}:{link.pk}:{conn.pk}:{fingerprint}"
                    or state.get("owner", owner) != owner or not now.date()-timedelta(days=6) <= window <= now.date()):
                return "checkpoint_conflict", None
            from django.db.models import Q
            from .checkpoints import content_hash
            from provenance.models import SourceRecord
            bound = content_hash([str(value) for value in
                (link.pk,conn.organization_id,conn.artist_id,conn.service_id)])
            scope = Q(sync_run__counts_json__profile_binding=bound)
            if "owner" not in state or state.get("legacy_receipts") is True:
                scope |= Q(sync_run__counts_json__profile_binding__isnull=True,
                           sync_run__counts_json__window=state["window"])
            for key, branch in state["branches"].items():
                if "pending" not in branch:
                    continue
                endpoint, _, locator = key.partition(":")
                evidence = SourceRecord.objects.filter(scope, sync_run__sync_job=job, service_id=conn.service_id,
                    organization_id=conn.organization_id, sync_run__counts_json__profile_fingerprint=fingerprint,
                    object_type=endpoint, external_id=f"{locator}:{branch['page']}", payload_hash=branch["hash"],
                    parser_version="omkar-public-v1", collector="omkar")
                if "source_id" in branch:
                    evidence = evidence.filter(pk=branch["source_id"])
                else:
                    evidence = evidence.filter(sync_run__counts_json__window=state["window"])
                body = evidence.values_list("payload_json", flat=True).first()
                if not body or content_hash(body) != branch["hash"]:
                    return "missing_page_evidence", None
        return "", backend
    except CollectionError as exc:
        from .http import safe_error_code
        return safe_error_code(exc), None
