from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from provenance.leases import queued_lock, reconcile_expired
from provenance.models import SyncJob


class Command(BaseCommand):
    help = "Retire expired leases only. Preserve evidence and pending work."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")

    def handle(self, **options):
        if not options["apply"]:
            count = SyncJob.objects.filter(lease_until__lte=timezone.now(),lease_token__isnull=False).count()
            self.stdout.write(f"Expired leases: {count}")
            return
        with queued_lock() as acquired:
            if not acquired:
                raise CommandError("Cron is running.")
            self.stdout.write(f"Retired expired leases: {reconcile_expired()}")
