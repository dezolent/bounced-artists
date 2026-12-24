"""Only scheduling metadata lives in the job cursor. Receipts retain the outcome."""
from datetime import timedelta
import os
import random

from django.db import transaction
from django.utils import timezone

from provenance.models import CollectionBudget
from .checkpoints import Continuation

PERMANENT = {"http_401", "http_403", "provider_login_required", "provider_blocked",
             "missing_omkar_credentials", "missing_spotify_credentials", "missing_rapid_audio_credentials",
             "invalid_profile_url", "profile_identity_mismatch", "private_profile",
             "rapid_audio_provider_blocked", "spotify_audio_features_access_unavailable"}
LIMITS = {"repeated_pagination_cursor", "missing_pagination_cursor", "expired_pagination_cursor",
          "non_advancing_page", "pagination_limit", "missing_page_evidence"}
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


def schedule(job, platform, error, checkpoint, budget, queued, count):
    now = timezone.now()
    tomorrow = now.replace(hour=0, minute=0, second=0, microsecond=0)+timedelta(days=1)
    cursor = job.cursor_json
    if not error:
        for key in ("continuation", "blocked", "retry_count", "backfill"):
            cursor.pop(key, None)
        job.next_run_at = tomorrow
        return "complete"
    advanced = checkpoint and checkpoint.state["processed"] > checkpoint.start
    if checkpoint:
        cursor["continuation"] = checkpoint.state
    retries = 0 if advanced else cursor.get("retry_count", 0)+1
    cursor["retry_count"] = retries
    delay = max(min(3600, 30*2**min(retries, 6)) + random.uniform(0, 10), min(604800, budget.retry_after))
    if error == "http_429" or budget.retry_after:
        throttle(platform, now+timedelta(seconds=delay))
    if error == "shared_request_limit":
        job.next_run_at = tomorrow
        return "quota"
    if error in PERMANENT or error in LIMITS or retries >= 3:
        cursor["blocked"] = True
        return "provider_limit" if error in LIMITS else "authentication" if error in PERMANENT else "blocked"
    if queued:
        job.next_run_at = now+timedelta(seconds=5 if error == "batch_limit" and advanced else delay)
    if error in CONTINUE:
        return "continuation"
    if error == "unexpected_collection_error":
        return "unexpected"
    return "partial" if count else "transient"
