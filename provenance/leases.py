"""Short claim transactions and fencing. No transaction spans a provider call."""
from contextlib import contextmanager
from datetime import timedelta
import os
from uuid import uuid4

from django.db import DatabaseError, connection, transaction
from django.db.models import BooleanField, Exists, F, Q
from django.db.models.expressions import RawSQL
from django.utils import timezone

from provenance.models import CollectionBudget, QueueSignal, SyncJob, SyncRun
from .collectors.checkpoints import Continuation
from .collectors.cutover import queue_review
from .collectors.http import Budget, CollectionError
from .collectors.policy import due_at, is_throttled
from .collectors.runner import (JOB_TYPE, LOCK_ID, SOCIAL_SERVICES, eligible_job,
                                enrichment_platform, job_profile)

OFFER_SECONDS = 180
RUN_SECONDS = 510
BEAT_LOCK = 1837012031
SLOT_LOCK = 1837012032
CRON_LOCK = """EXISTS (SELECT 1 FROM pg_locks WHERE pid=pg_backend_pid()
    AND locktype='advisory' AND mode='ExclusiveLock' AND granted
    AND classid=0 AND objid=%s AND objsubid=1)"""
QUEUE_LOCK = CRON_LOCK.replace("ExclusiveLock", "ShareLock")


class CoordinatorLockLost(DatabaseError):
    pass


def owns_lock(sql, key=LOCK_ID, db=connection):
    with db.cursor() as cursor:
        cursor.execute("SELECT " + sql, [key])
        return cursor.fetchone()[0]


def check_cron_lock():
    if not owns_lock(CRON_LOCK):
        raise CoordinatorLockLost("coordinator_lock_lost")


@contextmanager
def queued_lock():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock_shared(%s)", [LOCK_ID])
        acquired = cursor.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired and owns_lock(QUEUE_LOCK):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock_shared(%s)", [LOCK_ID])


def route(job):
    platform = enrichment_platform(job)
    if platform == "spotify-audio-features":
        return "enrichment"
    return "social" if platform in SOCIAL_SERVICES else "streaming"


def release(pk, token, *, pending_only=False):
    rows = SyncJob.objects.filter(pk=pk, lease_token=token)
    if pending_only:
        rows = rows.filter(claimed_at=None)
    return rows.update(lease_token=None, lease_until=None, claimed_at=None, queue_binding=None)


def fence(job):
    guard = getattr(job, "_write_guard", None)
    if guard is None and not job.lease_token:
        return
    if guard is None:
        guard = SyncJob.objects.filter(pk=job.pk, enabled=True, lease_token=job.lease_token)
    if job.lease_token:
        if hasattr(job, "_backend_identity"):
            from .collectors.backends import scraper_backend
            try:
                if scraper_backend(enrichment_platform(job)).identity != job._backend_identity:
                    raise Continuation("lease_lost")
            except CollectionError:
                raise Continuation("lease_lost") from None
        guard = guard.filter(RawSQL(QUEUE_LOCK, [LOCK_ID], output_field=BooleanField()),
            lease_until__gt=timezone.now(), claimed_at__isnull=False, queue_binding=job.queue_binding)
    elif getattr(job, "_cron_lock", False):
        guard = guard.filter(RawSQL(CRON_LOCK, [LOCK_ID], output_field=BooleanField()))
    if hasattr(job, "_write_guard"):
        guard = guard.filter(~Exists(CollectionBudget.objects.filter(
            provider=enrichment_platform(job), resume_at__gt=timezone.now())))
    if not guard.select_for_update(of=("self",)).exists():
        if getattr(job, "_cron_lock", False):
            check_cron_lock()
        raise Continuation("lease_lost" if job.lease_token else "job_paused")


def recover(job, now):
    """Caller holds the expired job's row lock. Only this reconciler retires abandoned runs."""
    if job.lease_token and job.lease_until and job.lease_until <= now:
        SyncRun.objects.filter(sync_job=job, lease_token=job.lease_token, status="running").update(
            status="failed", finished_at=now, error_summary="interrupted")
        release(job.pk, job.lease_token)


@transaction.atomic
def reconcile_expired():
    now = timezone.now()
    count = 0
    for row in SyncJob.objects.select_for_update(skip_locked=True).filter(
            lease_token__isnull=False, lease_until__lte=now).order_by("lease_until")[:250]:
        recover(row, now)
        count += 1
    return count


def capacity():
    return max(1, min(32, int(os.getenv("COLLECTION_CONCURRENCY", "2"))))


def paused():
    return (os.getenv("ARTIST_SYNC_MODE", "cron") != "queue" or os.getenv("ARTIST_DISPATCH_PAUSED") == "1"
            or QueueSignal.objects.filter(name="control", payload__paused=True).exists())


def quota_used(now):
    return CollectionBudget.objects.filter(provider="all", window=now.date(),
        requests__gte=int(os.getenv("ARTIST_SYNC_REQUEST_LIMIT", "18000"))).exists()


def binding(job, link, now):
    from .collectors.checkpoints import content_hash
    reason, backend = queue_review(job, now, link)
    if reason:
        return None
    conn = job.connection
    return content_hash([backend.identity, str(conn.pk), str(conn.organization_id), str(conn.artist_id),
        str(conn.service_id), str(link.pk), link.url, job.updated_at.isoformat()])


@transaction.atomic
def claim(pk, *, dispatching=False):
    # Serialize the count and reservation across simultaneous ticks, never the network publish.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [SLOT_LOCK])
    if dispatching and (not owns_lock(QUEUE_LOCK) or paused()):
        return None
    now = timezone.now()
    row = SyncJob.objects.select_for_update(skip_locked=True).filter(pk=pk).first()
    if not row or (row.lease_until and row.lease_until > now):
        return None
    recover(row, now)
    job = eligible_job(pk)
    if not job or due_at(job, now) > now:
        return None
    platform = enrichment_platform(job)
    live = SyncJob.objects.filter(job_type=JOB_TYPE, lease_until__gt=now).select_related("connection__service")
    # One slow or throttled platform cannot occupy both slots.
    if live.count() >= capacity() or any(enrichment_platform(active) == platform for active in live):
        return None
    if is_throttled(platform) or quota_used(now):
        return None
    try:
        identity = binding(job, job_profile(job), now)
    except (ValueError, TypeError, AttributeError, CollectionError):
        return None
    if not identity:
        return None
    token = uuid4()
    SyncJob.objects.filter(pk=pk).update(lease_token=token, lease_until=now+timedelta(seconds=OFFER_SECONDS),
        claimed_at=None, offered_at=now, queue_binding=identity)
    return token, route(job)


def dispatch_due(publish):
    if os.getenv("ARTIST_SYNC_MODE", "cron") != "queue":
        return 0
    with queued_lock() as acquired:
        if not acquired:
            return 0
        reconcile_expired()
        now = timezone.now()
        if paused() or quota_used(now):
            return 0
        active = SyncJob.objects.filter(job_type=JOB_TYPE, lease_until__gt=now).count()
        limit = min(capacity()-active, int(os.getenv("ARTIST_SYNC_JOB_LIMIT", "250")))
        if limit <= 0:
            return 0
        jobs = SyncJob.objects.filter(job_type=JOB_TYPE, enabled=True, lease_token=None).filter(
            Q(next_run_at__lte=now) | Q(next_run_at=None))
        canary = os.getenv("ARTIST_CANARY_JOB")
        if canary:
            jobs = jobs.filter(pk=canary)
        sent = 0
        for pk in jobs.order_by(F("offered_at").asc(nulls_first=True), "next_run_at", "pk").values_list("pk",flat=True):
            claimed = claim(pk, dispatching=True)
            if not claimed:
                continue
            token, queue = claimed
            try:
                publish(str(pk), str(token), queue)
            except Exception:
                # An ambiguous Redis reply can arrive after a worker takes ownership.
                # Invalidate only an unstarted offer. Accepted stale deliveries no-op.
                release(pk, token, pending_only=True)
                raise RuntimeError("Broker dispatch failed") from None
            sent += 1
            if sent >= limit:
                break
        return sent


@transaction.atomic
def take(pk, token):
    now = timezone.now()
    row = SyncJob.objects.select_for_update().filter(pk=pk, lease_token=token, claimed_at=None,
        lease_until__gt=now).first()
    if not row or not owns_lock(QUEUE_LOCK):
        return None
    job = eligible_job(pk)
    try:
        valid = (job and job.queue_binding and job.queue_binding == binding(job, job_profile(job), now)
                 and not is_throttled(enrichment_platform(job)) and not quota_used(now)
                 and due_at(job, now) <= now)
    except (ValueError, TypeError, AttributeError, CollectionError):
        valid = False
    if not valid:
        release(pk, token, pending_only=True)
        return None
    job.claimed_at = now
    job.lease_until = now+timedelta(seconds=RUN_SECONDS)
    SyncJob.objects.filter(pk=pk).update(claimed_at=now, lease_until=job.lease_until)
    return job


def deliver(pk, token, *, task_id=None, progress=None):
    from .collectors.runner import execute_job
    if os.getenv("ARTIST_SYNC_MODE", "cron") != "queue":
        return "disabled"
    with queued_lock() as acquired:
        if not acquired:
            return "cron"
        job = take(pk, token)
        if not job:
            return "duplicate"
        try:
            summary = dict(failed=0, succeeded=0, skipped=0, snapshots=0)
            budget = Budget(int(os.getenv("ARTIST_SYNC_REQUEST_LIMIT", "18000")), seconds=405)
            budget.task_id = task_id
            run = execute_job(job, queued=True, summary=summary, total_budget=budget, progress=progress,
                job_request_limit=int(os.getenv("ARTIST_SYNC_JOB_REQUEST_LIMIT", "1000")),
                job_time_limit=min(400, int(os.getenv("ARTIST_SYNC_JOB_TIME_LIMIT", "300"))))
            if run is None and owns_lock(QUEUE_LOCK):
                release(pk, token)
            return "failed" if summary["failed"] else "skipped" if summary["skipped"] else "complete"
        except Continuation:
            # Never modify the receipt or cursor after losing ownership. The next
            # reconciliation retires the exact expired token under its row lock.
            return "lost"
