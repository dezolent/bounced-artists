import json
import os
from deploy.scrapers.contract import revision, utc
import uuid

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from provenance.leases import CoordinatorLockLost

from provenance.collectors.http import CollectionError
from provenance.collectors.backends import scraper_mode
from provenance.collectors.runner import JOB_TYPE, run_due
from provenance.models import SyncJob


class Command(BaseCommand):
    help = "Collect due artist platform jobs once, then exit. Default is a no-network, no-write preview."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--force", action="store_true", help="Refresh all endpoints, including reusable same-day details; preserve snapshot deduplication.")
        parser.add_argument("--artist", type=uuid.UUID)
        parser.add_argument("--retry-job", type=uuid.UUID, help="Restrict to one eligible failed job, preserving its checkpoint.")
        parser.add_argument("--request-limit", type=int, default=18000, help="Total HTTP attempts, including retries and OAuth, per invocation.")
        parser.add_argument("--job-request-limit", type=int, default=1000, help="Maximum HTTP attempts per profile; keeps large accounts from exhausting the invocation budget.")
        parser.add_argument("--time-limit", type=int, default=7200, help="Elapsed seconds allowed for the whole invocation.")
        parser.add_argument("--job-time-limit", type=int, default=300, help="Elapsed seconds per batch, checked between requests and saved rows.")
        parser.add_argument("--social-rounds", type=int, choices=range(1, 7), default=1,
                            help="Maximum passes over progressing social jobs within the invocation and profile request budgets.")
        parser.add_argument("--job-limit", type=int, default=250)

    def handle(self, *args, **options):
        if options["retry_job"] and (options["force"] or options["artist"]):
            raise CommandError("A targeted retry cannot be forced or combined with an artist filter.")
        if not options["apply"]:
            jobs = SyncJob.objects.filter(job_type=JOB_TYPE, enabled=True)
            if options["retry_job"]:
                jobs = jobs.filter(pk=options["retry_job"])
            if options["artist"]:
                jobs = jobs.filter(connection__artist_id=options["artist"])
            self.stdout.write(json.dumps({"apply": False, "scraper_backend":scraper_mode(), "enabled_jobs": jobs.count(), "request_limit": options["request_limit"], "job_request_limit": options["job_request_limit"]}))
            return
        def record(event):
            return {"time":utc(), "service":"coordinator", "build":revision(os.environ.get("RAILWAY_GIT_COMMIT_SHA")), **event}

        def progress(event):
            level = "error" if event["event"] == "job_finished" and event.get("error_code") else "warn" if event.get("incomplete") else "info"
            if event["event"] == "persistence_error":
                event.update(category="persistence_error", error_code="persistence_error")
                level = "error"
            if event.get("category") == "continuation" or event["event"] == "hosted_fallback":
                level = "warn"
            platform = event.get("platform", "unknown")
            description = {"job_started": "started", "job_progress": "progress", "job_finished": event.get("status", "finished")}.get(event["event"], event["event"])
            message = f"{platform} collection {description}"
            if event["event"] == "job_skipped":
                level = "warn"
                message = f"{platform} collection skipped ({event['reason']})"
            if event.get("error_code"):
                message += f": {event['error_code']}"
            self.stdout.write(json.dumps({**record(event), "level": level, "message": message}, sort_keys=True))
            self.stdout.flush()

        try:
            summary = run_due(request_limit=options["request_limit"], job_request_limit=options["job_request_limit"], job_limit=options["job_limit"],
                              artist=options["artist"], force=options["force"], progress=progress,
                              time_limit=options["time_limit"], job_time_limit=options["job_time_limit"],
                              social_rounds=options["social_rounds"], retry_job=options["retry_job"])
        except (CollectionError, DatabaseError) as exc:
            code = ("coordinator_lock_lost" if isinstance(exc, CoordinatorLockLost) else
                    "persistence_error" if isinstance(exc, DatabaseError) else str(exc))
            self.stdout.write(json.dumps(record({"event":"sync_finished","level":"error","error_code":code,
                "category":code, "aborted":True, "message":"Daily collection aborted"})))
            raise CommandError(code) from None
        from analytics.snapshots import refresh_pending
        summary["snapshot_failures"] = refresh_pending(stats=summary)
        incomplete = any(summary.get(key) for key in ("snapshot_failures", "failed", "skipped", "locked", "social_blocked", "time_limit_reached", "request_limit_reached", "job_limit_reached"))
        self.stdout.write(json.dumps({**record(summary), "event": "sync_finished", "message": "Daily collection incomplete" if incomplete else "Daily collection completed successfully", "level": "error" if incomplete else "info"}, sort_keys=True))
        if incomplete:
            raise CommandError("Platform collection incomplete; inspect the structured job logs and private SyncRun receipts.")
