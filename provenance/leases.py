"""Short claim transactions and fencing. No transaction spans a provider call."""
from contextlib import contextmanager
from datetime import timedelta
import os
from uuid import uuid4

from django.db import DatabaseError, connection, transaction
from django.db.models import BooleanField, Q
from django.db.models.expressions import RawSQL
from django.utils import timezone

from provenance.models import SyncJob, SyncRun
from .collectors.checkpoints import Continuation
from .collectors.policy import is_throttled
from .collectors.runner import (JOB_TYPE, LOCK_ID, SOCIAL_SERVICES, eligible_job,
                                enrichment_platform, job_profile)


@contextmanager
def queued_lock():
    # Compatible with already-deployed exclusive cron advisory lock.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock_shared(%s)", [LOCK_ID])
        acquired = cursor.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock_shared(%s)", [LOCK_ID])


def route(job):
    platform = enrichment_platform(job)
    if platform == "spotify-audio-features":
        return "enrichment"
    return "social" if platform in SOCIAL_SERVICES else "streaming"


def release(pk, token):
    SyncJob.objects.filter(pk=pk, lease_token=token).update(lease_token=None, lease_until=None, claimed_at=None)


class CoordinatorLockLost(DatabaseError):
    pass


CRON_LOCK = """EXISTS (SELECT 1 FROM pg_locks WHERE pid=pg_backend_pid()
    AND locktype='advisory' AND mode='ExclusiveLock' AND granted
    AND classid=0 AND objid=%s AND objsubid=1)"""


def check_cron_lock():
    with connection.cursor() as cursor:
        cursor.execute("SELECT " + CRON_LOCK, [LOCK_ID])
        if not cursor.fetchone()[0]:
            raise CoordinatorLockLost("coordinator_lock_lost")


def fence(job):
    guard = getattr(job, "_write_guard", None)
    if guard is None and not job.lease_token:
        return
    if guard is None:
        guard = SyncJob.objects.filter(pk=job.pk, enabled=True, lease_token=job.lease_token)
    if job.lease_token:
        guard = guard.filter(lease_until__gt=timezone.now())
    elif getattr(job, "_cron_lock", False):
        # Check the current connection in the same statement as the row
        # fence. A replacement connection does not own the session lock.
        guard = guard.filter(RawSQL(CRON_LOCK, [LOCK_ID], output_field=BooleanField()))
    if not guard.select_for_update(of=("self",)).exists():
        if getattr(job, "_cron_lock", False):
            check_cron_lock()
        raise Continuation("lease_lost" if job.lease_token else "job_paused")


def recover(job, now):
    if job.lease_token:
        SyncRun.objects.filter(sync_job=job, lease_token=job.lease_token, status="running").update(
            status="failed", finished_at=now, error_summary="interrupted")
        release(job.pk, job.lease_token)


@transaction.atomic
def claim(pk):
    now = timezone.now()
    row = SyncJob.objects.select_for_update(skip_locked=True).filter(pk=pk).first()
    if not row or (row.lease_until and row.lease_until > now):
        return None
    recover(row, now)
    job = eligible_job(pk)
    if not job or is_throttled(enrichment_platform(job)):
        return None
    try:
        if not job_profile(job):
            return None
    except (ValueError, TypeError, AttributeError):
        return None
    token = uuid4()
    SyncJob.objects.filter(pk=pk).update(lease_token=token, lease_until=now+timedelta(minutes=3), claimed_at=None)
    return token, route(job)


def dispatch_due(publish):
    if os.getenv("ARTIST_SYNC_MODE", "cron") != "queue" or os.getenv("ARTIST_DISPATCH_PAUSED") == "1":
        return 0
    now = timezone.now()
    with queued_lock() as acquired:
        if not acquired:
            return 0
        jobs = SyncJob.objects.filter(job_type=JOB_TYPE).filter(
            Q(enabled=True, next_run_at__lte=now) | Q(enabled=True, next_run_at=None) | Q(lease_until__lte=now)
        ).filter(Q(lease_until=None) | Q(lease_until__lte=now))
        canary = os.getenv("ARTIST_CANARY_JOB")
        if canary:
            jobs = jobs.filter(pk=canary)
        sent = 0
        for pk in jobs.order_by("next_run_at", "id").values_list("pk",flat=True):
            from .collectors.http import CollectionError
            try:
                claimed = claim(pk)
            except CollectionError:
                continue
            if claimed:
                token, queue = claimed
                try:
                    publish(str(pk), str(token), queue)
                except Exception:
                    release(pk, token)
                    raise RuntimeError("Broker dispatch failed") from None
                sent += 1
                if sent >= int(os.getenv("ARTIST_SYNC_JOB_LIMIT", "250")):
                    break
        return sent


def deliver(pk, token):
    from .collectors.http import Budget
    from .collectors.runner import execute_job
    if os.getenv("ARTIST_SYNC_MODE", "cron") != "queue":
        return "disabled"
    with queued_lock() as acquired:
        if not acquired:
            return "cron"
        now = timezone.now()
        claimed = SyncJob.objects.filter(pk=pk, lease_token=token, claimed_at=None, enabled=True,
            lease_until__gt=now).update(claimed_at=now, lease_until=now+timedelta(seconds=510))
        if not claimed:
            return "duplicate"
        try:
            job = SyncJob.objects.get(pk=pk)
            summary = dict(failed=0, succeeded=0, skipped=0, snapshots=0)
            execute_job(job, queued=True, summary=summary, total_budget=Budget(
                int(os.getenv("ARTIST_SYNC_REQUEST_LIMIT", "18000")), seconds=405),
                job_request_limit=int(os.getenv("ARTIST_SYNC_JOB_REQUEST_LIMIT", "1000")),
                job_time_limit=min(400, int(os.getenv("ARTIST_SYNC_JOB_TIME_LIMIT", "300"))))
            return "failed" if summary["failed"] else "skipped" if summary["skipped"] else "complete"
        except Continuation:
            return "lost"
        except Exception:
            with transaction.atomic():
                job = SyncJob.objects.select_for_update().filter(pk=pk, lease_token=token).first()
                if job:
                    failed = SyncRun.objects.filter(sync_job=job, lease_token=token, status="running").update(
                        status="failed", error_summary="unexpected_collection_error", finished_at=timezone.now())
                    if not failed:
                        SyncRun.objects.create(sync_job=job, lease_token=token, status="failed", started_at=now,
                            finished_at=timezone.now(), error_summary="unexpected_collection_error")
                    job.cursor_json["blocked"] = True
                    job.save(update_fields=["cursor_json"])
            return "failed"
        finally:
            with transaction.atomic():
                SyncRun.objects.filter(sync_job_id=pk, lease_token=token, status="running").update(
                    status="failed", error_summary="interrupted", finished_at=timezone.now())
                release(pk, token)
