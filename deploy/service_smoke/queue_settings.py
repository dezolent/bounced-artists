"""Isolated harness only. Keep production timing constants out of the test clock."""
import os
from settings_smoke import *  # noqa: F403
from config.celery import app

assert os.environ.get("QUEUE_REHEARSAL") == "offline"
# Accelerate Kombu's real restore_visible loop without editing any Redis keys.
app.conf.broker_transport_options["visibility_timeout"] = 12

if os.getenv("SLOW_REPORT"):
    from django.db.backends.signals import connection_created

    def delay_report(sender, connection, **kwargs):
        # Install only in the disposable analytics process, once Django is ready.
        from analytics import reporting
        if getattr(reporting.rebuild_days, "delayed", False):
            return
        real = reporting.rebuild_days

        def slow(*args, **kwargs):
            from celery import current_task
            if current_task and current_task.name == "provenance.tasks.reporting":
                import time
                time.sleep(3)
                print("REHEARSAL slow report",flush=True)
            return real(*args, **kwargs)

        slow.delayed = True
        reporting.rebuild_days = slow

    connection_created.connect(delay_report)
