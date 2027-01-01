"""Only scheduling metadata lives in the job cursor. Receipts retain the outcome."""
from datetime import timedelta
import os
import random
import re

from django.db import transaction
from django.utils import timezone

from provenance.models import CollectionBudget
from .checkpoints import CHECKPOINT_ERRORS, Continuation

PERMANENT = {"http_401", "http_403", "provider_login_required", "provider_blocked",
             "missing_omkar_credentials", "missing_spotify_credentials", "missing_rapid_audio_credentials",
             "invalid_profile_url", "profile_identity_mismatch", "private_profile",
             "rapid_audio_provider_blocked", "spotify_audio_features_access_unavailable"}
SCHEMA_ERRORS = {"invalid_collection_shape", "invalid_response_shape"}
CONTINUE = {"batch_limit", "time_limit", "job_time_limit", "request_limit", "job_request_limit"}


def is_throttled(platform):
    return CollectionBudget.objects.filter(provider=platform, resume_at__gt=timezone.now()).exists()


@transaction.atomic
def reserve_attempt(platform):
    if is_throttled(platform):
        raise Continuation("provider_throttled")
    day = timezone.now().date()
    window, _ = CollectionBudget.objects.select_for_update().get_or_create(provider="all")
    if window.window != day:
        window.window, window.requests = day, 0
    if window.requests >= int(os.environ.get("ARTIST_SYNC_REQUEST_LIMIT", "18000")):
        raise Continuation("shared_request_limit")
    window.requests += 1
    window.save()


@transaction.atomic
def throttle(platform, until):
    window, _ = CollectionBudget.objects.select_for_update().get_or_create(provider=platform)
    if not window.resume_at or window.resume_at < until:
        window.resume_at = until
        window.save()


def daily_window(job, date_time):
    """Existing daily Cron strings are UTC. Never infer a cadence from a retry."""
    match = re.fullmatch(r"([0-5]?\d) ([01]?\d|2[0-3]) \* \* \*", (job.schedule or "0 9 * * *").strip())
    if not match:
        return None
    minute, hour = map(int, match.groups())
    return date_time.replace(hour=hour, minute=minute, second=0, microsecond=0)


def due_at(job, now):
    """Treat only old midnight success markers as legacy daily due times."""
    from provenance.models import SyncRun
    due = job.next_run_at
    if due is None:
        return daily_window(job, job.created_at or now) or job.created_at
    if not (due.hour or due.minute or due.second or due.microsecond):
        last = SyncRun.objects.filter(sync_job=job).order_by("-created_at", "-id").first()
        if last and last.status == "succeeded" and last.finished_at and last.finished_at.date() < due.date():
            return daily_window(job, due) or due
    return due


def schedule(job, platform, error, checkpoint, budget, queued, count):
    now = timezone.now()
    tomorrow = now.replace(hour=0, minute=0, second=0, microsecond=0)+timedelta(days=1)
    cursor = job.cursor_json
    if not error:
        for key in ("continuation", "blocked", "retry_count", "backfill", "resume_bundled_instagram", "expired_instagram_review"):
            cursor.pop(key, None)
        job.next_run_at = (daily_window(job, tomorrow) or tomorrow) if queued else tomorrow
        return "complete"
    advanced = checkpoint and checkpoint.advanced
    if checkpoint and (count or advanced or "continuation" in cursor or checkpoint.state["branches"]):
        checkpoint.seal()
    retries = 0 if advanced else cursor.get("retry_count", 0)+1
    cursor["retry_count"] = retries
    delay = max(min(3600, 30*2**min(retries, 6)) + random.uniform(0, 10), min(604800, budget.retry_after))
    if error == "http_429" or budget.retry_after:
        throttle(platform, now+timedelta(seconds=delay))
    if error == "shared_request_limit":
        job.next_run_at = tomorrow
        return "quota"
    if error in PERMANENT or error in CHECKPOINT_ERRORS or error in SCHEMA_ERRORS or retries >= 3:
        cursor["blocked"] = True
        if error in SCHEMA_ERRORS:
            return "invalid_schema"
        if error in CHECKPOINT_ERRORS:
            return "provider_limit" if error == "pagination_limit" else "invalid_checkpoint"
        return "authentication" if error in PERMANENT else "blocked"
    if queued:
        job.next_run_at = now+timedelta(seconds=5 if error == "batch_limit" and advanced else delay)
    if error in CONTINUE:
        return "continuation"
    if error == "unexpected_collection_error":
        return "unexpected"
    return "partial" if count or advanced else "transient"
