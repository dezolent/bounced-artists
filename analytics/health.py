"""Fixed operational fields only. Never serialize receipt JSON or credentials."""
import re
from datetime import timedelta

from django.db.models import Max
from django.utils import timezone

from provenance.collectors.catalog_services import enrichment_platform
from provenance.collectors.http import safe_error_code, ENDPOINT_NAMES
from provenance.models import SyncJob, SyncRun


OUTCOMES = {"configuration","complete","continuation","partial","provider_limit","authentication","unexpected",
            "transient","blocked","running","quota","interrupted","invalid_checkpoint","invalid_schema"}
ENDPOINTS = set(ENDPOINT_NAMES) | {"tiktok-video","tiktok-music","tiktok-usage-video","post-details",
    "tiktok-users-videos","tiktok-users-playlists","tiktok-playlists-details","tiktok-music-videos",
    "tiktok-playlists-videos","track-details","video-details","song-details","album-details",
    "artist-discovered-on","artist-appears-on","user-profile","artist-details","channel-details"}


def number(value):
    return value if type(value) in (float,int) else None


def receipt_outcome(run):
    # Recovery closes an abandoned attempt without replacing its last progress report.
    if run.status == "failed" and run.error_summary == "interrupted":
        return "interrupted"
    outcome = run.counts_json.get("outcome") if isinstance(run.counts_json, dict) else None
    if outcome == "running" and run.status != "running":
        return None
    return outcome if isinstance(outcome, str) and outcome in OUTCOMES else None


def status(artist, *, staff=False):
    jobs = list(SyncJob.objects.filter(connection__artist=artist, connection__organization_id=artist.organization_id,
        job_type__in=["daily_public_platform","private_report"]).select_related("connection__service").order_by("id"))
    runs = SyncRun.objects.filter(sync_job__in=jobs)
    latest = {r.sync_job_id:r for r in runs.order_by("sync_job_id","-created_at","-id").distinct("sync_job_id")}
    success = dict(runs.filter(status="succeeded").values("sync_job_id").annotate(
        last=Max("finished_at")).values_list("sync_job_id","last"))
    for job in jobs:
        run = latest.get(job.pk)
        counts = run.counts_json if run and isinstance(run.counts_json,dict) else {}
        last = success.get(job.pk)
        errors = []
        causes = counts.get("endpoint_errors",{})
        for key, codes in (causes.items() if isinstance(causes,dict) else []):
            if key in ENDPOINTS and isinstance(codes,dict):
                errors.extend(f"{key} {safe_error_code(code)} × {n}" for code,n in codes.items() if type(n) is int)
        state = (receipt_outcome(run) or run.status) if run else "waiting"
        through = str(counts.get("through",""))
        coverage = []
        limits = counts.get("provider_limits")
        if isinstance(limits,dict):
            for key,values in limits.items():
                if key in ENDPOINTS and isinstance(values,dict):
                    returned, total = number(values.get("returned")), number(values.get("reported_total"))
                    if returned is not None and total is not None:
                        coverage.append(f"{key} {returned} of {total}")
                    elif returned is not None:
                        coverage.append(f"{key} {returned} returned, total unknown")
        paused = not job.enabled or job.connection.status!="active"
        data = dict(job=job.pk, provider=enrichment_platform(job), last_attempt=run.started_at if run else None,
            success=last, stale=not last or last<timezone.now()-timedelta(hours=48),
            state="paused" if paused else state, errors=errors[:20],
            cause=safe_error_code(run.error_summary) if run and run.error_summary else "",
            elapsed=number(counts.get("elapsed_seconds")), persistence=number(counts.get("persist_seconds")),
            fetch=number(counts.get("fetch_seconds")), wait=number(counts.get("retry_seconds")),
            http_retries=number(counts.get("http_retries")), pending=number(counts.get("pending_items")),
            branches=number(counts.get("pending_branches")), music=number(counts.get("pending_music")),
            retry_count=number(counts.get("retry_count",0)), attempts=number(counts.get("requests")),
            next_run=job.next_run_at, blocked=bool(job.cursor_json.get("blocked")),
            through=through if re.fullmatch(r"\d{4}-\d{2}-\d{2}", through) else None,
            coverage=coverage, items=number(counts.get("processed")),
            limited=bool(counts.get("provider_limits")), paused=paused, failed=bool(run and run.status=="failed"))
        if staff:
            from deploy.scrapers.contract import trace_id
            from provenance.leases import route
            data["queue"] = route(job) if job.job_type=="daily_public_platform" else "marketing"
            data["queue_wait"] = number(counts.get("queue_wait_seconds"))
            data["dispatch_lag"] = number(counts.get("dispatch_lag_seconds"))
            data["task_id"] = trace_id(counts.get("task_id"))
            data["claim"] = ("expired" if not job.lease_until or job.lease_until<=timezone.now()
                             else "running" if job.claimed_at else "pending") if job.lease_token else None
            data["bundled_resume"] = "resume_bundled_instagram" in job.cursor_json
            if data["provider"] == "instagram" and job.job_type == "daily_public_platform":
                from provenance.collectors.instagram_recovery import review_expired
                review = review_expired(job, timezone.now())
                if review:
                    data.update(review.report())
                    if review.status == "review_required":
                        data["review_key"] = review.key
                elif data["blocked"]:
                    from provenance.collectors.cutover import can_resume_instagram, requires_instagram_review
                    data["can_resume_instagram"] = can_resume_instagram(job, run, timezone.now())
                    data["needs_instagram_review"] = requires_instagram_review(job, run)
            data["provider_paused"] = job.cursor_json.get("provider_paused") is True
            data["dispatch"] = "queue dispatch" if counts.get("dispatch") == "queue" else "scheduled cron"
            data["revision"] = job.updated_at.isoformat()
            data["active"] = bool(job.lease_until and job.lease_until>timezone.now())
            data["can_manage"] = job.job_type=="daily_public_platform"
        yield data


def service_history(rows, now):
    """At most 20 attempts per scoped base job over seven days, no service I/O."""
    from django.db.models import F, Window
    from django.db.models.functions import RowNumber
    from django.utils.dateparse import parse_datetime
    from deploy.scrapers.contract import PLATFORMS, revision, trace_id

    services = {key:dict(platform=key, jobs=[], runs=[], last=None, success=None, probe=None,
                         calls=0, latency=0, failed=0, failures=[], topology="unknown",
                         expected="unknown", observed="unknown", paused=False, upstream="unknown",
                         health="unknown", coverage=[], pending=0, branches=0, music=0, missing=0)
                for key in sorted(PLATFORMS)}
    by_job = {}
    for row in rows:
        service = services.get(row["provider"])
        if not service or not row["can_manage"]:
            continue
        row["history"] = []
        by_job[row["job"]] = row
        service["jobs"].append(row)
        service["paused"] |= row["provider_paused"]
        service["cooldown"] = row["cooldown"]
        for key, field in (("last","last_attempt"),("success","success")):
            if row[field] and (not service[key] or row[field]>service[key]):
                service[key] = row[field]
        service["coverage"].extend(row["coverage"])
        for key in ("pending","branches","music"):
            service[key] += row[key] or 0
        if row["stale"]:
            service["missing"] += 1
    history = SyncRun.objects.filter(sync_job_id__in=by_job, created_at__gte=now-timedelta(days=7)).annotate(
        position=Window(RowNumber(),partition_by=[F("sync_job_id")],
                        order_by=[F("created_at").desc(),F("id").desc()])).filter(position__lte=20).order_by("-created_at","-id")
    for run in history:
        row = by_job[run.sync_job_id]
        service = services[row["provider"]]
        counts = run.counts_json if isinstance(run.counts_json,dict) else {}
        stats = counts.get("service_stats")
        stats = stats if isinstance(stats,dict) else {}
        if not service["runs"]:
            mode = counts.get("topology")
            service["topology"] = mode if mode in ("bundled","remote","hosted") else "unknown"
            service["expected"] = revision(counts.get("expected_revision", counts.get("scraper_revision")))
        if not service["probe"] and isinstance(stats.get("probe_at"), str):
            try:
                stamp = parse_datetime(stats["probe_at"])
            except (ValueError, OverflowError):
                stamp = None
            if stamp and timezone.is_aware(stamp) and stamp <= now:
                service.update(probe=stamp, observed=revision(stats.get("observed_revision")),
                               build=revision(stats.get("service_build")),
                               health="stale" if stamp < now-timedelta(hours=26) else
                               safe_error_code(stats["probe_error"]) if stats.get("probe_error") else "ready")
        calls = number(stats.get("calls")) or 0
        service["calls"] += calls
        service["latency"] += number(stats.get("elapsed_ms")) or 0
        if run.status == "failed":
            service["failed"] += 1
        failures = []
        samples = stats.get("failures", [])
        for sample in samples[-5:] if isinstance(samples,list) else ():
            if not isinstance(sample,dict) or not trace_id(sample.get("request_id")):
                continue
            endpoint = sample.get("endpoint")
            failures.append(dict(endpoint=endpoint if isinstance(endpoint,str) and endpoint in ENDPOINTS else "request",
                request_id=trace_id(sample["request_id"]), code=safe_error_code(sample.get("error_code")),
                elapsed=number(sample.get("elapsed_ms")), status=number(sample.get("status"))))
        if not service["runs"] and failures and failures[-1]["code"].startswith("service_"):
            service["health"] = failures[-1]["code"] if run.created_at >= now-timedelta(hours=26) else "stale"
        if not service["runs"] and calls and run.created_at >= now-timedelta(hours=26):
            if run.status == "succeeded" and not counts.get("hosted_fallback"):
                service["upstream"] = "data received"
            elif any(f["code"].startswith(("provider_", "http_")) for f in failures):
                service["upstream"] = "rejected or unavailable"
        entry = dict(id=run.pk, task_id=trace_id(counts.get("task_id")), started=run.started_at, result=receipt_outcome(run) or run.status,
                     error=safe_error_code(run.error_summary) if run.error_summary else "",
                     fallback=counts.get("hosted_fallback") is True, failures=failures,
                     requests=number(counts.get("requests")), elapsed=number(counts.get("elapsed_seconds")))
        row["history"].append(entry)
        service["runs"].append(entry)
        service["failures"].extend(failures)
    for service in services.values():
        service["failures"] = service["failures"][:5]
        service["latency"] = round(service["latency"]/service["calls"]) if service["calls"] else None
    return services.values()
