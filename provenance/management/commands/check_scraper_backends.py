"""Read-only deployment checks. Never request platform data."""
import json
import os
from django.core.management.base import BaseCommand, CommandError
from django.db.models import F
from django.utils import timezone
from artists.customer_workspaces import collection_artists
from provenance.collectors.instagram_recovery import review_expired
from provenance.collectors.backends import SCRAPER_PLATFORMS, bundled_instagram, credential, scraper_backend, topology
from provenance.collectors.cutover import inspect_switch, instagram_resume_target
from provenance.collectors.http import Budget, CollectionError, safe_error_code
from provenance.collectors.private import PrivateClient
from provenance.collectors.policy import is_throttled
from provenance.collectors.runner import JOB_TYPE, eligible_job, enrichment_platform, job_profile
from provenance.models import SyncJob


def job_report(job, backend, platform, now, throttled):
    report = inspect_switch(job, backend, now)
    cursor = job.cursor_json if isinstance(job.cursor_json, dict) else {}
    eligible = eligible_job(job.pk)
    try:
        valid = eligible and job_profile(eligible)
    except (CollectionError, ValueError, TypeError, AttributeError):
        valid = False
    report.update(blocked=bool(cursor.get("blocked")), provider_paused=bool(cursor.get("provider_paused")),
                  enabled=job.enabled, cooldown=throttled, claimed=bool(job.lease_token))
    compatible = report["safe"]
    if platform == "instagram" and report["open_checkpoint"]:
        report["bundled_resume_requested"] = "resume_bundled_instagram" in cursor
        review = review_expired(job, now)
        if review:
            report.update(review.report())
            compatible = False
        try:
            if review:
                if review.status != "approved":
                    raise CollectionError("unsafe_backend_switch")
                if platform in topology()[0]:
                    credential(platform)
            original = bundled_instagram() if review else instagram_resume_target(job, now)
        except (CollectionError, ValueError, TypeError, AttributeError):
            report["bundled_resume_compatible"] = False
        else:
            report["bundled_resume_compatible"] = (
                backend.mode == "self_hosted" and backend.revision == original.revision
                and (platform in topology()[0] or backend == original))
        if report["bundled_resume_requested"]:
            compatible = report["bundled_resume_compatible"]
    report["eligible_for_cron"] = bool(valid and not throttled and not job.lease_token and compatible
                                       and os.getenv("ARTIST_SYNC_MODE", "cron") == "cron")
    return report


class Command(BaseCommand):
    help = "Offline validation by default. --probe only requests authenticated internal readiness."

    def add_arguments(self, parser):
        parser.add_argument("--probe", action="store_true")
        parser.add_argument("--preflight", action="store_true", help="Read-only inspection of job bindings and open checkpoints.")
        parser.add_argument("--streaming-only", action="store_true")
        parser.add_argument("--provider", choices=sorted(SCRAPER_PLATFORMS))
        parser.add_argument("--json", action="store_true", help="JSON is the default.")

    def handle(self, *args, **options):
        result = []
        failed = False
        platforms = set(SCRAPER_PLATFORMS)
        if options["streaming_only"]:
            platforms &= {"spotify", "apple-music", "soundcloud"}
        if options["provider"]:
            platforms &= {options["provider"]}
        if not platforms:
            raise CommandError("No matching provider")
        for platform in sorted(platforms):
            row = {"platform":platform}
            try:
                remote, fallback = topology()
                backend = scraper_backend(platform)
                row.update(backend=backend.mode, backend_identity=backend.identity, revision=backend.revision,
                           topology="remote" if platform in remote else "bundled" if backend.mode=="self_hosted" else backend.mode,
                           fallback_enabled=platform in fallback, status="configured")
                if options["preflight"]:
                    jobs = SyncJob.objects.filter(job_type=JOB_TYPE, connection__artist__in=collection_artists(),
                        connection__organization_id=F("connection__artist__organization_id"),
                        connection__service__slug=platform).select_related("connection__service")
                    now, throttled = timezone.now(), is_throttled(platform)
                    row["jobs"] = [job_report(job, backend, platform, now, throttled)
                                   for job in jobs if enrichment_platform(job)==platform]
                    if any(not item["safe"] for item in row["jobs"]):
                        row["status"] = "unsafe_switch"
                        failed = True
                if platform in remote:
                    credential(platform)
                if options["probe"]:
                    budget = Budget(1, seconds=4)
                    try:
                        PrivateClient(platform,budget,log=False).get("/ready")
                    finally:
                        row["probe"] = budget.service_stats
                    if row["status"] == "configured":
                        row["status"] = "ready"
            except CollectionError as exc:
                row.update(status="failed", error_code=safe_error_code(exc))
                failed = True
            result.append(row)
        self.stdout.write(json.dumps({"at":timezone.now().isoformat(),"probe":options["probe"],"backends":result},sort_keys=True))
        if failed:
            raise CommandError("Scraper checks failed. Review the safe report.")
