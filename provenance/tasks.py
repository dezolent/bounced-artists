import json
import os
from datetime import timedelta

from celery.worker import state as worker_state
from celery.worker.control import inspect_command
from django.utils import timezone

from config.celery import app, broker_url
from deploy.scrapers.contract import trace_id, utc
from .leases import dispatch_due, deliver, paused
from .queue_monitor import jobs_report, record, sample


@inspect_command()
def queue_counts(state):
    """Return aggregate counts directly. Never transfer task arguments to observers."""
    from .collectors.cutover import queue_topology
    consumer = state.consumer
    queues = consumer.task_consumer.queues if consumer.task_consumer else ()
    return dict(queues=[q.name for q in queues], role=os.getenv("ARTIST_QUEUE_ROLE"),
        topology=queue_topology(), degraded=bool(os.getenv("ARTIST_SCRAPER_UNAVAILABLE")),
        slots=consumer.pool.num_processes, paused=os.getenv("ARTIST_DISPATCH_PAUSED")=="1",
        active=len(worker_state.active_requests), scheduled=len(worker_state.scheduled_requests),
        reserved=len(set(worker_state.reserved_requests)-set(worker_state.active_requests)))


def log_progress(event):
    # Do not forward arbitrary provider content or any task arguments.
    keys = ("event","task_id","run_id","job_id","platform","status","queue","error_code",
            "queue_wait_seconds","dispatch_lag_seconds","requests","http_retries","pending_items",
            "pending_music","fetch_seconds","persist_seconds","retry_seconds","elapsed_seconds")
    print(json.dumps(dict(time=utc(), service="collection", level="error" if event.get("error_code") else "info",
                          **{key:event[key] for key in keys if key in event}))+"\n", end="", flush=True)


@app.task(bind=True, soft_time_limit=20, time_limit=25)
def dispatch(self):
    broker_url()
    try:
        sent = dispatch_due(lambda pk, token, queue: collect.apply_async(
            args=[pk,token], queue=queue, expires=175, argsrepr="(job, claim)"))
    except Exception:
        record("dispatcher", success=False, paused=paused())
        raise RuntimeError("dispatch_failed") from None
    record("dispatcher", success=True, sent=sent, paused=paused())
    # A synchronous canary and the isolated solo smoke worker do not inspect themselves.
    if not self.request.called_directly and os.getenv("ARTIST_QUEUE_ROLE") == "analytics":
        inventory = jobs_report()
        gauges = {key:inventory[key] for key in ("runnable","oldest_due_seconds","blocked","throttled",
                   "paused_jobs","stale","dirty_scopes","requests_today","truncated")}
        record("transport", **sample(), **gauges)
    return sent


@app.task(bind=True)
def collect(self, pk, token):
    task_id = trace_id(self.request.id)
    try:
        result = deliver(pk,token,task_id=task_id,progress=log_progress)
    except Exception:
        log_progress(dict(event="delivery_failed", job_id=trace_id(pk), task_id=task_id,
                          error_code="unexpected_collection_error"))
        raise RuntimeError("collection_interrupted") from None
    log_progress(dict(event="delivery_finished",job_id=trace_id(pk),task_id=task_id,status=result))
    return result


@app.task(soft_time_limit=20, time_limit=25)
def refresh():
    from analytics.snapshots import refresh_pending
    stats = {}
    try:
        failed = refresh_pending(stats=stats)
    except Exception:
        record("refresh", success=False)
        raise RuntimeError("snapshot_refresh_failed") from None
    record("refresh", success=not failed, failed=failed, **stats)
    if failed:
        raise RuntimeError("Dashboard refresh incomplete")


@app.task(soft_time_limit=15, time_limit=20)
def reporting(artist_id=None, day=None, through=None):
    """Yield the single analytics slot between artist-days, including during backlogs."""
    from datetime import date
    from artists.customer_workspaces import collection_artists
    from analytics.reporting import rebuild_days
    today = timezone.localdate()
    if not artist_id:
        for pk in collection_artists().values_list("pk",flat=True):
            reporting.apply_async(args=[str(pk),str(today-timedelta(days=7)),str(today)], expires=900)
        return
    start, end = date.fromisoformat(day), date.fromisoformat(through)
    if not today-timedelta(days=8) <= start <= end <= today:
        return
    artist = collection_artists().filter(pk=artist_id).first()
    if artist:
        rebuild_days(artist, start, start)
        if start < end:
            reporting.apply_async(args=[artist_id,str(start+timedelta(days=1)),through], expires=900)


@app.task
def marketing(account_id=None):
    from django.db.models import Q
    from analytics.marketing import pull
    from analytics.models import ReportAccount
    from provenance.models import SyncRun, SyncJob
    from uuid import uuid4

    if (os.getenv("REPORT_INGEST_ENABLED")!="1" or paused()):
        return
    now = timezone.now()
    due = ReportAccount.objects.filter(job__enabled=True,job__connection__status="active").filter(
        Q(job__next_run_at=None)|Q(job__next_run_at__lte=now))
    if not account_id:
        for pk in due.values_list("pk",flat=True):
            marketing.apply_async(args=[str(pk)], expires=240)
        return
    account = due.filter(pk=account_id).first()
    if not account:
        return
    token = uuid4()
    claimed = SyncJob.objects.filter(pk=account.job_id,enabled=True).filter(
        Q(lease_until=None)|Q(lease_until__lte=now)).filter(Q(next_run_at=None)|Q(next_run_at__lte=now))
    if not claimed.update(lease_token=token,lease_until=now+timedelta(seconds=510),claimed_at=now):
        return
    owner = SyncJob.objects.filter(pk=account.job_id,lease_token=token)
    try:
        pull(account, token)
    except Exception as exc:
        from provenance.collectors.http import safe_error_code
        cause = safe_error_code(exc)
        from django.db import transaction
        with transaction.atomic():
            if owner.select_for_update().filter(lease_until__gt=timezone.now(),enabled=True).exists():
                SyncRun.objects.create(sync_job=account.job,status="failed",started_at=now,
                    finished_at=timezone.now(),error_summary=cause,lease_token=token)
                owner.update(next_run_at=now+timedelta(hours=6))
    finally:
        owner.update(lease_token=None,lease_until=None,claimed_at=None)
