from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from unittest.mock import patch
from uuid import uuid4

from django.db import connections, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from artists.models import Organization
from provenance.collectors.checkpoints import Continuation
from provenance.collectors.providers import Collected
from provenance.collectors.runner import run_due
from provenance.leases import claim, deliver, dispatch_due, fence
from provenance.models import SyncRun, SyncJob
from . import test_collectors


@patch.dict(os.environ, ARTIST_SYNC_MODE="queue", ARTIST_DISPATCH_PAUSED="0")
class LeaseTests(TransactionTestCase):
    def setUp(self):
        Organization.objects.get_or_create(slug="bounced-studio", defaults={"name":"Bounced Studio"})
        test_collectors.DailySyncTests.setUp(self)
        test_collectors.DailySyncTests.configure(self)
        SyncJob.objects.update(next_run_at=timezone.now())
        self.pk = SyncJob.objects.get().pk

    def test_claims_are_exclusive_and_delivery_rechecks_pause(self):
        def parallel(_):
            try:
                return claim(self.pk)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(2) as pool:
            wins = list(filter(None,pool.map(parallel, range(2))))
        self.assertEqual(len(wins), 1)
        token, queue = wins[0]
        self.assertEqual(queue, "streaming")
        self.assertTrue(run_due()["locked"])
        SyncJob.objects.update(enabled=False)
        self.assertEqual(deliver(self.pk, token), "duplicate")
        self.assertFalse(SyncRun.objects.exists())

    def test_reconcile_publish_failure_worker_death_and_fence(self):
        with self.assertRaises(RuntimeError):
            dispatch_due(lambda *_: 1/0)
        self.assertIsNone(SyncJob.objects.get().lease_token)
        token, _ = claim(self.pk)
        job = SyncJob.objects.get()
        old = SyncRun.objects.create(sync_job=job, status="running", lease_token=token)
        SyncJob.objects.update(lease_until=timezone.now()-timedelta(seconds=2))
        new, _ = claim(self.pk)
        self.assertNotEqual(token, new)
        old.refresh_from_db()
        self.assertEqual(old.error_summary, "interrupted")
        with self.assertRaises(Continuation), transaction.atomic():
            fence(job)
        self.assertEqual(deliver(self.pk, token), "duplicate")
        def fixture(*args, **kwargs):
            if connections["default"].in_atomic_block:
                raise AssertionError("network inside transaction")
            yield Collected("artist-details", "artist", "a", {"id":"a"})
        with patch("provenance.collectors.runner.collect", side_effect=fixture):
            self.assertEqual(deliver(self.pk, new), "complete")
            self.assertEqual(deliver(self.pk, new), "duplicate")
        self.assertEqual(SyncRun.objects.filter(status="succeeded").count(), 1)

    def test_revoked_target_not_dispatched(self):
        self.link.verification_status = "unverified"
        self.link.save()
        self.assertEqual(dispatch_due(lambda *_: self.fail()), 0)
        self.assertFalse(SyncRun.objects.exists())

    def test_stale_worker_cannot_overwrite_replacement_during_fetch(self):
        token, _ = claim(self.pk)
        replacement = uuid4()
        def lose(*args, **kwargs):
            SyncJob.objects.filter(pk=self.pk).update(lease_token=replacement,cursor_json={"new":True})
            SyncRun.objects.filter(lease_token=token).update(status="failed", error_summary="interrupted",
                                                            counts_json={"saved":True})
            yield Collected("artist-details", "artist", "a", {"id":"a"})
        with patch("provenance.collectors.runner.collect",side_effect=lose):
            self.assertEqual(deliver(self.pk,token),"lost")
        job = SyncJob.objects.get(pk=self.pk)
        self.assertEqual((job.cursor_json,job.lease_token),({"new":True},replacement))
        self.assertEqual(SyncRun.objects.get().counts_json,{"saved":True})
        self.assertFalse(SyncRun.objects.get().sourcerecord_set.exists())
