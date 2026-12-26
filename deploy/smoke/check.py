import sys
import time
import django

django.setup()
from django.conf import settings
from django.core.management import call_command
from provenance.models import SyncJob, SyncRun
from provenance.tasks import dispatch
from analytics.models import DashboardSnapshot, MetricObservation

assert settings.DATABASES["default"]["NAME"] == "bounced_smoke"
job = SyncJob.objects.filter(connection__service__slug="youtube").first()
assert job
if sys.argv[1] == "setup":
    from django.utils import timezone
    SyncJob.objects.exclude(pk=job.pk).update(enabled=False)
    SyncJob.objects.filter(pk=job.pk).update(next_run_at=timezone.now())
elif sys.argv[1] == "check":
    dispatch.delay()
    for _ in range(60):
        if SyncRun.objects.filter(sync_job=job, status="succeeded").exists():
            break
        time.sleep(1)
    assert MetricObservation.objects.filter(series__platform_object__external_id="offline", value=10).exists()
    from provenance.queue_monitor import sample
    reading = sample()
    assert reading["coverage"] and reading["durable"], reading
    # Ensure the subsequent cron pass actually rebuilds the dashboards.
    DashboardSnapshot.objects.update(dirty=True)
    SyncJob.objects.filter(pk=job.pk).update(next_run_at=None)
    print("Offline worker collected the fixture")
else:
    assert SyncRun.objects.filter(sync_job=job, status="succeeded").count() == 2
    assert MetricObservation.objects.count() == 1
    assert DashboardSnapshot.objects.filter(dirty=False, revoked=False, published_at__isnull=False).count() == 4
    print("Cron reused the same evidence")
