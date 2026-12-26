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
    """Validate the original receipt, sealed cursor and current ownership before resuming."""
    from .runner import job_profile, profile_fingerprint

    conn = job.connection
    if conn.service.slug != "instagram" or not isinstance(job.cursor_json, dict):
        raise CollectionError("unsafe_backend_switch")
    pending = job.cursor_json.get("continuation")
    window = validate_state(pending)
    link = link or job_profile(job)
    if (not link or not now.date() - timedelta(days=6) <= window <= now.date()
            or pending.get("owner") != f"{conn.organization_id}:{conn.artist_id}:{conn.service_id}"):
        raise CollectionError("unsafe_backend_switch")
    target = bundled_instagram()
    fingerprint = profile_fingerprint("instagram", link.url, backend=target)
    identity = f"{job.pk}:{link.pk}:{conn.pk}:{fingerprint}"
    if (pending["identity"] != identity or
            job.cursor_json.get("resume_bundled_instagram", identity) != identity or
            not inspect_switch(job, target, now)["safe"]):
        raise CollectionError("unsafe_backend_switch")
    return target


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
