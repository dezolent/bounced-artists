"""Small bounded operational readings. Portal code uses only PostgreSQL."""
from datetime import timedelta
import os

from django.db import connection
from django.db.models import Max
from django.utils import timezone
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from artists.customer_workspaces import collection_artists
from config.celery import ANALYTICS, COLLECTION, QUEUES, app, broker_url
from deploy.scrapers.contract import trace_id
from .collectors.cutover import queue_review, queue_topology
from .collectors.http import CollectionError, safe_error_code
from .collectors.policy import due_at
from .collectors.runner import JOB_TYPE, LOCK_ID, eligible_job, enrichment_platform, job_profile
from .leases import BEAT_LOCK, capacity, quota_used, route
from .models import CollectionBudget, QueueSignal, SyncJob, SyncRun


def record(name, **fields):
    QueueSignal.objects.update_or_create(name=name, defaults={"payload": fields})


def read_signals():
    now = timezone.now()
    signals = dict(scheduler=None, dispatcher=None, transport=None, refresh=None, control=None)
    for row in QueueSignal.objects.filter(name__in=signals):
        cutoff = 150 if row.name == "refresh" else 95
        if row.name == "control" or now-timedelta(seconds=cutoff) <= row.updated_at <= now:
            signals[row.name] = dict(row.payload, at=row.updated_at)
    return signals


def locks():
    with connection.cursor() as cursor:
        cursor.execute("""SELECT objid, mode, count(*) FROM pg_locks WHERE locktype='advisory'
            AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
            AND classid=0 AND objid IN (%s,%s) AND objsubid=1 AND granted GROUP BY objid,mode""",
            [LOCK_ID, BEAT_LOCK])
        counts = {(key,mode): n for key, mode, n in cursor.fetchall()}
    return {"cron":counts.get((LOCK_ID,"ExclusiveLock"),0), "queue":counts.get((LOCK_ID,"ShareLock"),0),
            "beat":counts.get((BEAT_LOCK,"ExclusiveLock"),0)}


def broker_sample():
    with Redis.from_url(broker_url(), socket_timeout=2, socket_connect_timeout=2,
                        retry=Retry(NoBackoff(), 0)) as client:
        persistence = client.info("persistence")
        durable = (persistence.get("aof_enabled") == 1 and persistence.get("aof_last_write_status") == "ok"
                   and client.info("memory").get("maxmemory_policy") == "noeviction")
        pipe = client.pipeline(transaction=False)
        for name in QUEUES:
            for suffix in ("", "\x06\x163", "\x06\x166", "\x06\x169"):
                pipe.llen(name+suffix)
        counts = pipe.hlen("unacked").zcard("unacked_index").execute()
    return dict(broker=True, durable=durable, unacked=max(counts[-2:]),
                depths={q:sum(counts[i*4:i*4+4]) for i,q in enumerate(QUEUES)})


def sample():
    """The private inspect command returns only counts, never request.info() or task bodies."""
    data = dict(broker=False, coverage=False, workers=0, depths=None, unacked=None)
    try:
        data.update(broker_sample())
        replies = app.control.broadcast("queue_counts", reply=True, timeout=1.5)
        workers = [info for reply in replies for info in reply.values()]
        data["workers"] = len(workers)
        if len(workers)!=2:
            return data
        identity = queue_topology()
        data["matching_topology"] = all(info.get("topology")==identity for info in workers)
        if not data["matching_topology"]:
            return data
        for queues, role in ((COLLECTION,"collection"), (ANALYTICS,"analytics")):
            worker, = [worker for worker in workers if worker["role"] == role]
            if set(worker["queues"]) != set(queues):
                return data
            if role == "analytics":
                data["dispatch_disabled"] = worker["paused"] is True
            data[role+"_slots"] = int(worker["slots"])
            if role == "collection" and (data["collection_slots"] != capacity() or worker["degraded"]):
                return data
        for key in ("active","reserved","scheduled"):
            data[key] = sum(int(worker[key]) for worker in workers)
        data["coverage"] = True
    except Exception:
        # Unknown is never equivalent to idle, and broker exceptions may contain URLs.
        pass
    return data


ACTIONS = {
    "expired_instagram":"Review the expired checkpoint in Collection health and finish recovery under cron.",
    "finish_reviewed_cron":"Finish the approved original Instagram recovery under finite cron.",
    "blocked":"Review the failed receipt in Collection health before retrying on the original backend.",
    "checkpoint_conflict":"Finish on the original authorized origin and revision before switching.",
    "same_day_conflict":"Keep the original origin until the next UTC day, then recheck.",
    "invalid_checkpoint":"Review the original sealed checkpoint and evidence. Do not reset it.",
    "missing_page_evidence":"Investigate the missing original page receipt before resuming.",
    "invalid_profile":"Review customer ownership, grants and verified profile.",
}


def jobs_report():
    from analytics.health import number
    from analytics.models import DashboardSnapshot
    now = timezone.now()
    report = dict(pending=0, running=0, expired=0, blocked=0, throttled=0, paused_jobs=0, runnable=0,
                  oldest_due_seconds=0, jobs=[], unsafe=[], stale=0, truncated=False)
    jobs = SyncJob.objects.filter(job_type=JOB_TYPE, connection__artist__in=collection_artists()).select_related(
        "connection__artist","connection__service").order_by("pk")
    runs = SyncRun.objects.filter(sync_job__in=jobs)
    latest = {r.sync_job_id:r for r in runs.order_by("sync_job_id","-created_at","-pk").distinct("sync_job_id")[:250]}
    successes = dict(runs.filter(status="succeeded").values("sync_job_id").annotate(
        last=Max("finished_at")).values_list("sync_job_id","last")[:250])
    cooldown = set(CollectionBudget.objects.filter(resume_at__gt=now).values_list("provider",flat=True))
    exhausted = quota_used(now)
    for job in jobs[:251]:
        if len(report["jobs"]) >= 250:
            report["truncated"] = True
            break
        provider = enrichment_platform(job)
        cursor = job.cursor_json if isinstance(job.cursor_json,dict) else {}
        disabled = not job.enabled or job.connection.status!="active" or cursor.get("provider_paused")
        due = due_at(job, now)
        try:
            link = job_profile(job) if eligible_job(job.pk, inventory=True) else None
        except (ValueError, AttributeError, TypeError, CollectionError):
            link = None
        details = {"open_checkpoint":"continuation" in cursor,
                   "reviewed_resume":"resume_bundled_instagram" in cursor}
        reason, _ = queue_review(job, now, link, details=details)
        if disabled and reason == "invalid_profile" and "continuation" not in cursor:
            reason = ""
        if reason:
            report["unsafe"].append(dict(job=str(job.pk), provider=provider, reason=reason, **details,
                action=ACTIONS.get(reason, "Check the configured worker origin and revision before dispatch.")))
        if job.lease_token:
            state = ("expired" if not job.lease_until or job.lease_until<=now else
                     "running" if job.claimed_at else "pending")
        elif disabled:
            state = "paused_jobs"
        elif reason:
            state = "blocked"
        elif exhausted or provider in cooldown:
            state = "throttled"
        elif due <= now:
            state = "runnable"
            report["oldest_due_seconds"] = max(report["oldest_due_seconds"], int((now-due).total_seconds()))
        else:
            state = "scheduled_jobs"
        report[state] = report.get(state,0)+1
        last = successes.get(job.pk)
        if not disabled and (not last or last < now-timedelta(hours=48)):
            report["stale"] += 1
        run = latest.get(job.pk)
        counts = run.counts_json if run and isinstance(run.counts_json,dict) else {}
        stats = counts.get("service_stats")
        report["jobs"].append(dict(job=str(job.pk), artist=job.connection.artist.bootstrap_key, provider=provider,
            queue=route(job), state=state.removesuffix("_jobs"), due=due, offered=job.offered_at, claimed=job.claimed_at,
            reason=reason or None, **details,
            last_success=last, last_attempt=run.started_at if run else None, run=str(run.pk) if run else None,
            error=safe_error_code(run.error_summary) if run and run.error_summary else None,
            task=trace_id(counts.get("task_id")), request=trace_id(stats.get("last_request_id") or stats.get("probe_request_id")) if isinstance(stats,dict) else None,
            **{field:number(counts.get(field)) for field in ("queue_wait_seconds","dispatch_lag_seconds",
                "fetch_seconds","retry_seconds","persist_seconds","pending_items","pending_music",
                "pending_branches","http_retries","retry_count")}))
    report["leases"] = SyncJob.objects.filter(lease_token__isnull=False).count()
    report["open_runs"] = SyncRun.objects.filter(status="running",
        sync_job__job_type__in=[JOB_TYPE, "private_report"]).count()
    report["requests_today"] = CollectionBudget.objects.filter(provider="all",window=now.date()).values_list(
        "requests",flat=True).first() or 0
    report["dirty_scopes"] = DashboardSnapshot.objects.filter(dirty=True).count()
    report["last_snapshot"] = DashboardSnapshot.objects.aggregate(last=Max("published_at"))["last"]
    return report


def drain_errors(data):
    errors = []
    if not data.get("broker") or not data.get("coverage"):
        errors.append("unknown_consumers")
    if not data.get("paused"):
        errors.append("dispatch_enabled")
    if data.get("locks") != dict(beat=0,cron=0,queue=0):
        errors.append("writer_or_beat_present")
    if set(data.get("depths") or {}) != set(QUEUES) or any((data.get("depths") or {}).values()):
        errors.append("queued_or_unknown")
    for key in ("active","reserved","scheduled","unacked","leases","open_runs"):
        if data.get(key) != 0:
            errors.append(key+"_or_unknown")
    return errors
