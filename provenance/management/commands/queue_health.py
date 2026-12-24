from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from redis import Redis
from config.celery import app, broker_url, QUEUES
from provenance.models import SyncJob


class Command(BaseCommand):
    help = "Inspect queue consumers and backlog without retrieving task bodies."

    def handle(self, **options):
        broker = Redis.from_url(broker_url(), socket_timeout=2, socket_connect_timeout=2)
        active = app.control.inspect(timeout=3).active_queues() or {}
        consumers = {q["name"] for queues in active.values() for q in queues}
        due = SyncJob.objects.filter(enabled=True, job_type="daily_public_platform")
        oldest = retry = 0
        for row in due:
            age = (timezone.now()-(row.next_run_at or row.created_at)).total_seconds()
            oldest = max(oldest, int(age))
            retry += row.cursor_json.get("retry_count",0)
        self.stdout.write(f"workers={len(active)} oldest_due_seconds={oldest} retries={retry}")
        for name in QUEUES:
            self.stdout.write(f"{name} depth={broker.llen(name)} active={name in consumers}")
        if set(QUEUES)-consumers:
            raise CommandError("Missing queue consumer")
