"""Beat dispatches PostgreSQL jobs. Never derive a broker from the cache."""
import os
from urllib.parse import urlsplit

from celery import Celery
from kombu import Queue

COLLECTION = ("streaming", "social", "enrichment")
ANALYTICS = ("analytics", "marketing", "reporting")
QUEUES = COLLECTION + ANALYTICS


def broker_url():
    url = os.environ.get("CELERY_BROKER_URL")
    cache = os.environ.get("DASHBOARD_CACHE_URL")
    def host(raw):
        parsed = urlsplit(raw)
        return parsed.hostname, parsed.port or 6379
    if not url or urlsplit(url).scheme not in {"redis", "rediss"} or (cache and host(cache) == host(url)):
        raise RuntimeError("A dedicated Redis broker is required")
    return url


app = Celery("bounced", include=["provenance.tasks"])
app.conf.update(
    broker_url=os.environ.get("CELERY_BROKER_URL"), task_default_queue="analytics",
    task_queues=tuple(Queue(name) for name in QUEUES), task_create_missing_queues=False,
    task_serializer="json", accept_content=["json"], task_ignore_result=True,
    task_acks_late=True, task_reject_on_worker_lost=True, worker_prefetch_multiplier=1,
    task_soft_time_limit=420, task_time_limit=480, worker_max_tasks_per_child=100,
    broker_transport_options={"visibility_timeout":900, "socket_connect_timeout":2,
                              "socket_timeout":5, "max_retries":1},
    broker_connection_retry_on_startup=True, task_publish_retry=False,
    task_routes={"provenance.tasks.dispatch":{"queue":"analytics"},
                 "provenance.tasks.refresh":{"queue":"analytics"},
                 "provenance.tasks.marketing":{"queue":"marketing"},
                 "provenance.tasks.reporting":{"queue":"reporting"}},
    beat_schedule={
        "reporting":{"task":"provenance.tasks.reporting", "schedule":3600, "options":{"expires":1800}},
        "marketing":{"task":"provenance.tasks.marketing", "schedule":900, "options":{"expires":300}},
        "dispatch":{"task":"provenance.tasks.dispatch", "schedule":30, "options":{"expires":30}},
        "refresh":{"task":"provenance.tasks.refresh", "schedule":60, "options":{"expires":60}},
    })
