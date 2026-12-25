"""Fixed operational fields only. Never serialize receipt JSON or credentials."""
import re
from datetime import timedelta

from django.db.models import Max
from django.utils import timezone

from provenance.collectors.catalog_services import enrichment_platform
from provenance.collectors.http import safe_error_code, ENDPOINT_NAMES
from provenance.models import SyncJob, SyncRun


OUTCOMES = {"complete","continuation","partial","provider_limit","authentication","unexpected",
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
            data["revision"] = job.updated_at.isoformat()
            data["active"] = bool(job.lease_until and job.lease_until>timezone.now())
            data["can_manage"] = job.job_type=="daily_public_platform"
        yield data
