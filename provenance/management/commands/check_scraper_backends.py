"""Read-only deployment checks. Never request platform data."""
import json
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from artists.customer_workspaces import collection_artists
from provenance.collectors.backends import SCRAPER_PLATFORMS, credential, scraper_backend, topology
from provenance.collectors.cutover import inspect_switch
from provenance.collectors.http import Budget, CollectionError, JsonClient, safe_error_code
from provenance.collectors.private import PrivateClient
from provenance.collectors.runner import JOB_TYPE, enrichment_platform
from provenance.models import SyncJob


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
                        connection__service__slug=platform).select_related("connection__service")
                    row["jobs"] = [inspect_switch(job,backend) for job in jobs if enrichment_platform(job)==platform]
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
