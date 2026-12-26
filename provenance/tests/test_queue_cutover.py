"""Regression tests for ownership, backpressure and the 09:00 UTC handoff."""
from datetime import datetime, timedelta, timezone as utc
import os
from unittest.mock import patch
from uuid import uuid4

from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone

from artists.models import Organization, ArtistProfileLink, Service
from provenance.collectors.policy import schedule
from provenance.collectors.providers import Collected
from provenance.leases import claim, deliver, dispatch_due
from provenance.models import SyncJob, SyncRun, SourceRecord
from . import test_collectors


@patch.dict(os.environ, ARTIST_SYNC_MODE="queue", ARTIST_DISPATCH_PAUSED="0", COLLECTION_CONCURRENCY="2")
class QueueCutoverTests(TransactionTestCase):
    def setUp(self):
        Organization.objects.get_or_create(slug="bounced-studio", defaults={"name":"Synthetic"})
        test_collectors.DailySyncTests.setUp(self)
        test_collectors.DailySyncTests.configure(self)
        self.job = SyncJob.objects.get()
        self.pk = self.job.pk
        self.due = timezone.now()-timedelta(days=1)
        SyncJob.objects.update(next_run_at=self.due)

    def test_success_respects_utc_schedule_and_legacy_midnight(self):
        now = datetime(2026,12,25,20,tzinfo=utc.utc)
        for schedule_text, hour in [("0 9 * * *",9),("15 17 * * *",17),("",9)]:
            self.job.schedule = schedule_text
            with patch("django.utils.timezone.now",return_value=now):
                schedule(self.job,"spotify","",None,None,True,1)
            self.assertEqual(self.job.next_run_at, now.replace(day=26,hour=hour,minute=15 if hour==17 else 0))
        midnight = now.replace(day=26,hour=0)
        SyncRun.objects.create(sync_job=self.job,status="succeeded",started_at=now,finished_at=now)
        SyncJob.objects.update(next_run_at=midnight)
        with patch("django.utils.timezone.now",return_value=midnight+timedelta(hours=8)):
            self.assertIsNone(claim(self.pk))
        with patch("django.utils.timezone.now",return_value=midnight+timedelta(hours=9)):
            self.assertIsNotNone(claim(self.pk))

    def test_capacity_and_rotation_after_abandoned_envelopes(self):
        for slug,url in [("youtube","www.youtube.com/@collector"),("instagram","www.instagram.com/collector/"),
                         ("soundcloud","soundcloud.com/collector")]:
            service = Service.objects.create(name=slug,slug=slug)
            ArtistProfileLink.objects.create(artist=self.artist, platform=service,
                url="https://"+url, verification_status="verified")
        test_collectors.DailySyncTests.configure(self)
        SyncJob.objects.update(next_run_at=self.due)
        sent = []
        self.assertEqual(dispatch_due(lambda *args:sent.append(args)),2)
        self.assertEqual(dispatch_due(lambda *_:self.fail()),0)
        with patch("django.utils.timezone.now",return_value=timezone.now()+timedelta(seconds=190)):
            self.assertEqual(dispatch_due(lambda *args:sent.append(args)),2)
        self.assertEqual(len({pk for pk,_,_ in sent}),4)
        self.assertEqual(deliver(*sent[0][:2]),"duplicate")

    def test_publish_accepted_then_raises_does_not_cancel_running_task(self):
        def publish(pk, token, queue):
            SyncJob.objects.filter(pk=pk).update(claimed_at=timezone.now())
            raise OSError
        with self.assertRaises(RuntimeError):
            dispatch_due(publish)
        self.job.refresh_from_db()
        self.assertIsNotNone(self.job.lease_token)

    def test_loss_of_shared_lock_during_fetch_fences_all_writes(self):
        token,_ = claim(self.pk)
        def lose(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock_all()")
            yield Collected("artist-details","artist","a",{"id":"a"})
        with patch("provenance.collectors.runner.collect",side_effect=lose):
            self.assertNotEqual(deliver(self.pk, token),"complete")
        self.assertFalse(SourceRecord.objects.exists())
        self.assertEqual(SyncRun.objects.get().status,"running")

    def test_cannot_dispatch_a_reviewed_cron_only_resume(self):
        SyncJob.objects.update(cursor_json={**self.job.cursor_json,"resume_bundled_instagram":"held"})
        self.assertIsNone(claim(self.pk))

    def test_no_progress_receipt_after_replacement(self):
        token,_ = claim(self.pk)
        replacement = uuid4()
        def lose(*args, **kwargs):
            SyncJob.objects.update(lease_token=replacement)
            yield Collected("artist-details","artist","a",{"id":"a"})
        with patch("provenance.collectors.runner.collect",side_effect=lose):
            self.assertEqual(deliver(self.pk,token),"lost")
        self.assertEqual(SyncRun.objects.get().status,"running")
        self.assertEqual(SyncJob.objects.get().lease_token,replacement)

    def test_beat_requires_a_single_live_session(self):
        from config.celery import app
        from provenance.scheduler import SingletonScheduler
        first = SingletonScheduler(app=app)
        try:
            with self.assertRaises(RuntimeError):
                SingletonScheduler(app=app)
            first.owner.close()
            with self.assertRaises(RuntimeError):
                first.tick()
        finally:
            first.close()
        replacement = SingletonScheduler(app=app)
        replacement.close()

    def test_queue_counts_exclude_pauses_and_refuse_incomplete_drain(self):
        from provenance.queue_monitor import jobs_report, drain_errors, read_signals
        from provenance.models import CollectionBudget
        self.assertEqual(jobs_report()["runnable"],1)
        CollectionBudget.objects.create(provider="spotify",resume_at=timezone.now()+timedelta(minutes=2))
        self.assertEqual(jobs_report()["throttled"],1)
        self.assertEqual(jobs_report()["oldest_due_seconds"],0)
        SyncJob.objects.update(cursor_json={**self.job.cursor_json,"blocked":True})
        self.assertEqual(jobs_report()["blocked"],1)
        self.assertEqual(jobs_report()["runnable"],0)
        self.assertIsNone(read_signals()["dispatcher"])
        self.assertTrue(drain_errors({}))

    def test_staff_pause_is_durable_and_only_stops_new_dispatch(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse
        from provenance.models import AuditEvent
        staff = get_user_model().objects.create_user(username="staff",is_staff=True)
        self.client.force_login(staff)
        token,_ = claim(self.pk)
        response = self.client.get(reverse("portal:collection-operations"))
        self.assertContains(response, "Pause dispatch")
        endpoint = reverse("portal:queue-control")
        form = dict(version=response.context["queue_version"], action="pause")
        self.assertEqual(self.client.post(endpoint,form).status_code,302)
        self.assertEqual(self.client.post(endpoint,form).status_code,409)
        self.assertEqual(dispatch_due(lambda *_:self.fail()),0)
        with patch("provenance.collectors.runner.collect",return_value=iter([])):
            self.assertEqual(deliver(self.pk,token),"complete")
        self.assertTrue(AuditEvent.objects.filter(action="collection.dispatch_pause").exists())
        staff.is_staff = False
        staff.save()
        self.assertEqual(self.client.post(endpoint,form).status_code,403)

    def test_pause_flag_changed_mid_request_fences_receipt_and_evidence(self):
        token,_ = claim(self.pk)
        def pause(*args, **kwargs):
            SyncJob.objects.update(cursor_json={**self.job.cursor_json,"provider_paused":True})
            yield Collected("artist-details","artist","a",{"id":"a"})
        with patch("provenance.collectors.runner.collect",side_effect=pause):
            self.assertEqual(deliver(self.pk,token),"lost")
        self.assertFalse(SourceRecord.objects.exists())
        self.assertEqual(SyncRun.objects.get().status,"running")
        self.assertTrue(SyncJob.objects.get().cursor_json["provider_paused"])

    def test_quota_consumed_between_offer_and_delivery(self):
        from provenance.models import CollectionBudget
        token,_ = claim(self.pk)
        CollectionBudget.objects.create(provider="all",window=timezone.now().date(),requests=24000)
        with patch("provenance.collectors.runner.collect") as fetch:
            self.assertEqual(deliver(self.pk,token),"duplicate")
            fetch.assert_not_called()
        self.assertFalse(SyncRun.objects.exists())
        self.assertFalse(SyncJob.objects.get().lease_token)
        with patch("django.utils.timezone.now",return_value=timezone.now()+timedelta(days=1)):
            self.assertIsNotNone(claim(self.pk))

    def test_old_telemetry_and_missing_beat_are_unknown(self):
        from provenance.models import QueueSignal
        from provenance.queue_monitor import read_signals, record
        from provenance.management.commands.queue_health import diagnose
        for key in ("scheduler","dispatcher","refresh","transport"):
            record(key,success=True)
        QueueSignal.objects.update(updated_at=timezone.now()-timedelta(minutes=3))
        self.assertFalse(any(read_signals().values()))
        with patch("provenance.management.commands.queue_health.sample",return_value=dict(broker=True,coverage=True,durable=True)):
            self.assertIn("scheduler_unknown",diagnose("running")["errors"])

    def test_each_inflight_dimension_prevents_drain(self):
        from provenance.queue_monitor import drain_errors
        from config.celery import QUEUES
        gauges = ("active","reserved","scheduled","unacked","leases","open_runs")
        data = dict(broker=True,coverage=True,paused=True,locks=dict(beat=0,queue=0,cron=0),
            depths=dict.fromkeys(QUEUES,0),**dict.fromkeys(gauges,0))
        self.assertFalse(drain_errors(data))
        for key in gauges:
            self.assertTrue(drain_errors({**data,key:1}))
            self.assertTrue(drain_errors({**data,key:None}))
        self.assertTrue(drain_errors(dict(data,depths={**data["depths"],"enrichment":1})))

    def test_real_timing_contract_and_disabled_marketing(self):
        from config.celery import app
        from provenance.leases import OFFER_SECONDS, RUN_SECONDS
        from provenance.tasks import collect, dispatch, marketing, reporting, refresh
        self.assertEqual(app.conf.beat_schedule["dispatch"]["schedule"],30)
        self.assertEqual((app.conf.task_soft_time_limit,app.conf.task_time_limit),(420,480))
        self.assertEqual((OFFER_SECONDS,RUN_SECONDS,app.conf.broker_transport_options["visibility_timeout"]),(180,510,900))
        self.assertLess(reporting.time_limit,30)
        self.assertLess(refresh.time_limit,30)
        with patch("provenance.tasks.broker_url"), patch.object(collect,"apply_async") as publish:
            self.assertEqual(dispatch.run(),1)
            self.assertEqual(publish.call_args.kwargs["expires"],175)
        with patch.dict(os.environ,REPORT_INGEST_ENABLED="0"), patch("analytics.marketing.pull") as fetch:
            marketing.run()
            fetch.assert_not_called()

    def test_ambiguous_delivery_invalidates_only_unstarted_envelope(self):
        accepted=[]
        def publish(*args):
            accepted.append(args)
            raise TimeoutError
        with self.assertRaises(RuntimeError):
            dispatch_due(publish)
        self.assertEqual(deliver(*accepted[0][:2]),"duplicate")
        self.assertFalse(SyncRun.objects.exists())
        self.assertIsNotNone(claim(self.pk))

    def test_beat_and_finite_scheduler_exclude_each_other_while_idle(self):
        from config.celery import app
        from provenance.collectors.runner import run_due, LOCK_ID
        from provenance.scheduler import SingletonScheduler
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(%s)",[LOCK_ID])
            try:
                with self.assertRaises(RuntimeError):
                    contender = SingletonScheduler(app=app)
                    contender.close()
            finally:
                cursor.execute("SELECT pg_advisory_unlock(%s)",[LOCK_ID])
        owner = SingletonScheduler(app=app)
        try:
            with patch.dict(os.environ,ARTIST_SYNC_MODE="cron"):
                self.assertTrue(run_due()["locked"])
        finally:
            owner.close()

    def test_preflight_refuses_unknown_backend_even_if_no_matching_job(self):
        from provenance.management.commands.queue_health import diagnose
        with patch.dict(os.environ,ARTIST_SCRAPER_MODE="self_hosted",ARTIST_REMOTE_SCRAPERS="instagram",
                        ARTIST_SCRAPER_INSTAGRAM_REVISION="",ARTIST_SCRAPER_INSTAGRAM_URL=""):
            self.assertIn("invalid_queue_topology",diagnose("preflight")["errors"])


class QueueRollbackTests(TransactionTestCase):
    from .test_batches import BatchTests
    social = BatchTests.social
    fetch = BatchTests.fetch

    def setUp(self):
        Organization.objects.get_or_create(slug="bounced-studio", defaults={"name":"Synthetic"})
        self.BatchTests.setUp(self)

    def test_pending_page_survives_queue_to_cron_and_late_delivery(self):
        from analytics.models import MetricObservation
        from provenance.collectors.runner import run_due
        SyncJob.objects.update(next_run_at=timezone.now()-timedelta(minutes=2))
        job = SyncJob.objects.get()
        with patch("provenance.collectors.providers.omkar_client",return_value=self.fetch):
            with patch.dict(os.environ,ARTIST_SYNC_MODE="queue",ARTIST_SYNC_BATCH_ITEMS="1"):
                token, _ = claim(job.pk)
                self.assertEqual(deliver(job.pk,token),"failed")
                job.refresh_from_db()
                self.assertEqual(job.cursor_json["continuation"]["branches"]["channels-videos:channel"]["pending"],{"1":"b"})
            with patch.dict(os.environ,ARTIST_SYNC_MODE="cron"), patch("django.utils.timezone.now",return_value=job.next_run_at):
                self.assertEqual(run_due()["succeeded"],1)
                self.assertEqual(run_due()["requests"],0)
            with patch.dict(os.environ,ARTIST_SYNC_MODE="queue"):
                self.assertEqual(deliver(job.pk,token),"duplicate")
            self.assertEqual(MetricObservation.objects.count(),3)
            self.assertEqual([opts["video"] for path,opts in self.calls if path=="/videos/details"],list("abc"))


class QueueIdentityTests(TransactionTestCase):
    def setUp(self):
        Organization.objects.get_or_create(slug="bounced-studio", defaults={"name":"Synthetic"})
        test_collectors.DailySyncTests.setUp(self)
        test_collectors.DailySyncTests.configure(self)
        SyncJob.objects.update(next_run_at=timezone.now()-timedelta(seconds=10))
        self.job = SyncJob.objects.get()

    @patch.dict(os.environ, ARTIST_SYNC_MODE="queue", ARTIST_SCRAPER_MODE="self_hosted",
                ARTIST_REMOTE_SCRAPERS="spotify",ARTIST_SCRAPER_SPOTIFY_REVISION="1"*40,
                ARTIST_SCRAPER_SPOTIFY_URL="http://scraper-spotify.railway.internal:8080")
    def test_changed_provider_identity_fences_every_write(self):
        token, _ = claim(self.job.pk)
        def change(*args,**kwargs):
            os.environ["ARTIST_SCRAPER_SPOTIFY_REVISION"]="2"*40
            yield Collected("artist-details","artist","a",{"id":"a"})
        with patch("provenance.collectors.runner.collect",side_effect=change):
            self.assertEqual(deliver(self.job.pk,token),"lost")
        self.assertFalse(SourceRecord.objects.exists())
        self.assertEqual(SyncRun.objects.get().status,"running")

    def test_drain_does_not_accept_scheduled_jobs_as_scheduled_messages(self):
        from provenance.queue_monitor import jobs_report
        SyncJob.objects.update(next_run_at=timezone.now()+timedelta(seconds=30))
        self.assertEqual(jobs_report()["scheduled_jobs"],1)
        self.assertNotIn("scheduled",jobs_report())
