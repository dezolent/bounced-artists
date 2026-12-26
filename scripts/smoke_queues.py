"""Opt-in integration with a separately started local broker and test PostgreSQL."""
import os
import time
from unittest.mock import patch

from celery.contrib.testing.worker import start_worker
from django.utils import timezone
from django.test import TransactionTestCase

from artists.models import Organization
from config.celery import app, broker_url, QUEUES
from provenance.collectors.providers import Collected
from provenance.models import SyncJob, SyncRun
from provenance.tasks import dispatch
from provenance.tests import test_collectors


class Smoke(TransactionTestCase):
    @patch.dict(os.environ, ARTIST_SYNC_MODE="queue", ARTIST_DISPATCH_PAUSED="0")
    def test_real_broker(self):
        from redis import Redis
        port = int(os.getenv("SMOKE_BROKER_PORT","56379"))
        self.assertTrue(1024 <= port <= 65535)
        self.assertEqual(broker_url(), f"redis://127.0.0.1:{port}/14")
        self.assertEqual(Redis.from_url(broker_url()).dbsize(), 0, "Use an empty disposable broker")
        Organization.objects.get_or_create(slug="bounced-studio", defaults={"name":"Bounced Studio"})
        test_collectors.DailySyncTests.setUp(self)
        test_collectors.DailySyncTests.configure(self)
        SyncJob.objects.update(next_run_at=timezone.now())
        row = Collected("artist-details", "artist", "a", {"id":"a"})
        with patch("provenance.collectors.runner.collect", return_value=iter([row])), start_worker(
                app, queues=QUEUES, pool="solo", perform_ping_check=False, loglevel="ERROR"):
            sent = timezone.now()
            dispatch.delay()
            for _ in range(100):
                if SyncRun.objects.filter(status="succeeded", started_at__gte=sent).exists():
                    break
                time.sleep(.1)
            self.assertEqual(SyncRun.objects.get().status, "succeeded")
