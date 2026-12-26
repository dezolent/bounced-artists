"""Static Celery schedule with a PostgreSQL session leader, including rolling overlap."""
import time

from celery.beat import Scheduler
from django.db import connection

from .leases import BEAT_LOCK, CRON_LOCK, QUEUE_LOCK, LOCK_ID, owns_lock
from .queue_monitor import record


class SingletonScheduler(Scheduler):
    owner = None
    last_heartbeat = None

    def setup_schedule(self):
        # A dedicated session prevents a Django request/connection cleanup releasing this lock.
        self.owner = connection.copy()
        with self.owner.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [BEAT_LOCK])
            if not cursor.fetchone()[0]:
                self.owner.close()
                raise RuntimeError("scheduler_already_running")
            cursor.execute("SELECT pg_try_advisory_lock_shared(%s)", [LOCK_ID])
            if not cursor.fetchone()[0]:
                self.owner.close()
                raise RuntimeError("finite_cron_active")
        super().setup_schedule()

    def check_owner(self):
        if (not self.owner or not owns_lock(CRON_LOCK, BEAT_LOCK, self.owner)
                or not owns_lock(QUEUE_LOCK, db=self.owner)):
            raise RuntimeError("scheduler_ownership_lost")

    def tick(self, *args, **kwargs):
        self.check_owner()
        now = time.monotonic()
        if self.last_heartbeat is None or now-self.last_heartbeat >= 10:
            record("scheduler", running=True)
            self.last_heartbeat = now
        return min(10, super().tick(*args, **kwargs))

    def apply_async(self, entry, *args, **kwargs):
        self.check_owner()
        return super().apply_async(entry, *args, **kwargs)

    def close(self):
        try:
            super().close()
        finally:
            if self.owner:
                self.owner.close()
