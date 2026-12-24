from config.celery import app, broker_url
from .leases import dispatch_due, deliver


@app.task
def dispatch():
    broker_url()
    return dispatch_due(lambda pk, token, queue: collect.apply_async(
        args=[pk,token], queue=queue, expires=175, argsrepr="(job, claim)"))


@app.task
def collect(pk, token):
    return deliver(pk, token)


@app.task
def refresh():
    from analytics.snapshots import refresh_pending
    if refresh_pending():
        raise RuntimeError("Dashboard refresh incomplete")


@app.task
def reporting():
    from datetime import timedelta
    from django.utils import timezone
    from artists.customer_workspaces import collection_artists
    from analytics.reporting import rebuild_days
    today = timezone.localdate()
    for artist in collection_artists():
        rebuild_days(artist, today-timedelta(days=7), today)


@app.task
def marketing(account_id=None):
    import os
    from datetime import timedelta
    from django.db.models import Q
    from django.utils import timezone
    from analytics.marketing import pull
    from analytics.models import ReportAccount
    from provenance.models import SyncRun, SyncJob
    from uuid import uuid4

    if (os.getenv("REPORT_INGEST_ENABLED")!="1" or os.getenv("ARTIST_DISPATCH_PAUSED")=="1"
            or os.getenv("ARTIST_SYNC_MODE")!="queue"):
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
        SyncRun.objects.create(sync_job=account.job,status="failed",started_at=now,
            finished_at=timezone.now(),error_summary=cause,lease_token=token)
        owner.update(next_run_at=now+timedelta(hours=6))
    finally:
        owner.update(lease_token=None,lease_until=None,claimed_at=None)
