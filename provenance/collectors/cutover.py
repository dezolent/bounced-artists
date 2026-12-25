"""Read-only topology checks shared by preflight and the fenced job runner."""
from datetime import timedelta

from django.utils import timezone

from provenance.models import SyncRun
from .backends import SCRAPER_PLATFORMS, scraper_backend, topology
from .http import CollectionError


def inspect_switch(job, backend, now=None):
    now = now or timezone.now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    cursor = job.cursor_json if isinstance(job.cursor_json, dict) else {}
    pending = cursor.get("continuation")
    receipts = SyncRun.objects.filter(sync_job=job)
    # Never let a more recent startup failure hide the original binding.
    earlier = receipts.filter(sourcerecord__observed_at__gte=midnight,
                              sourcerecord__observed_at__lt=midnight + timedelta(days=1))
    different = earlier.exclude(counts_json__backend_identity=backend.identity).exists()
    incompatible = False
    if isinstance(pending, dict) and isinstance(pending.get("identity"), str):
        fingerprint = pending["identity"].rsplit(":", 1)[-1]
        binding = receipts.filter(counts_json__profile_fingerprint=fingerprint).exclude(
            counts_json__backend_identity__isnull=True).values_list("counts_json__backend_identity",flat=True).first()
        incompatible = binding != backend.identity
    return {"job_id":str(job.pk), "open_checkpoint":"continuation" in cursor,
            "checkpoint_conflict":incompatible, "same_day_conflict":different,
            "safe":not (incompatible or different)}


def select_backend(job, platform, now):
    backend = scraper_backend(platform)
    if platform not in SCRAPER_PLATFORMS:
        return backend, False
    remote, fallback = topology()
    report = inspect_switch(job, backend, now)
    if not report["safe"]:
        if platform in fallback:
            hosted = scraper_backend(platform, hosted=True)
            if inspect_switch(job, hosted, now)["safe"]:
                return hosted, False
        raise CollectionError("unsafe_backend_switch")
    return backend, (platform in remote and platform in fallback and not report["open_checkpoint"]
                     and inspect_switch(job, scraper_backend(platform, hosted=True), now)["safe"])
