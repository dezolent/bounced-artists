"""Only synthetic customers and offline service replies. No production identifiers."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import timedelta
from io import StringIO
import json
import os
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.test import TestCase
from django.urls import reverse

from analytics.models import MetricObservation
from provenance.collectors import runner
from provenance.collectors.checkpoints import content_hash
from provenance.leases import dispatch_due
from provenance.models import AuditEvent, CollectionBudget, SourceRecord, SyncJob, SyncRun
from provenance.queue_monitor import jobs_report
from .test_instagram_recovery import InstagramFixture


class ExpiredInstagramTests(InstagramFixture, TestCase):
    def fetch(self, path, **params):
        reply = super().fetch(path, **params)
        if path == "/users/profile":
            reply["follower_count"] = 17
        return reply

    def setUp(self):
        super().setUp()
        # The middle profile was approved before expiry, then hit a malformed
        # service revision. Its most recent receipts contain no provider data.
        self.middle = self.jobs[1]
        self.approve(self.middle)
        with patch.dict(os.environ,ARTIST_SCRAPER_INSTAGRAM_REVISION="invalid"):
            for _ in range(2):
                self.assertEqual(runner.run_due()["failed"],1)
                self.now += timedelta(minutes=1)
        self.window = self.now.date().isoformat()
        self.now += timedelta(days=7)
        self.start = self.enterContext(patch("scripts.self_hosted_sync.instagram_recovery_provider",
                                            side_effect=lambda b:nullcontext("b"*48)))
        self.enterContext(patch("provenance.collectors.private.exchange",side_effect=self.exchange))
        self.enterContext(patch("sys.stdout",StringIO()))

    def form(self, job):
        page = self.client.get(self.index)
        row = next(row for row in page.context["page_obj"] if row["job"]==job.pk)
        self.assertContains(page,"Approve expired Instagram recovery")
        self.assertContains(page,self.window)
        self.assertContains(page,row["recovery_run_id"])
        self.assertContains(page,row["recovery_error"])
        self.assertNotContains(page,job.cursor_json["continuation"]["checksum"])
        return dict(action="recover_expired_instagram",version=row["version"],review=row["review_version"])

    def post(self,job,data):
        return self.client.post(reverse("portal:collection-action",args=[job.pk]),data)

    def review(self,job):
        job.refresh_from_db()
        before = deepcopy(job.cursor_json["continuation"])
        data = self.form(job)
        self.assertEqual(self.post(job,data).status_code,302)
        self.assertEqual(self.post(job,data).status_code,409)
        job.refresh_from_db()
        self.assertEqual(job.cursor_json["continuation"],before)

    def preflight(self):
        out = StringIO()
        with self.assertRaises(CommandError):
            call_command("check_scraper_backends", provider="instagram",preflight=True,stdout=out)
        return json.loads(out.getvalue())["backends"][0]["jobs"]

    def test_two_blocked_and_one_already_pending_are_recovered_independently(self):
        rows = self.preflight()
        self.assertEqual(len(rows),3)
        for row in rows:
            self.assertEqual(row["recovery_error"],"provider_upstream_error")
            self.assertEqual((row["saved_pending_items"],row["saved_pending_branches"]),(0,1))
            self.assertTrue(SyncRun.objects.filter(sync_job_id=row["job_id"],pk=row["recovery_run_id"],
                counts_json__backend_identity=self.original.identity).exists())
            self.assertEqual(row["checkpoint_window"],self.window)
            self.assertEqual(row["expired_recovery"],"review_required")
            self.assertFalse(row["eligible_for_cron"] or row["safe"])
        before = set(SourceRecord.objects.values_list("pk","payload_hash"))
        # Preserve a previous operator pause/resume and the initial approval.
        for task in ("pause","resume"):
            self.now += timedelta(minutes=1)
            page = self.client.get(self.index)
            row = next(r for r in page.context["page_obj"] if r["job"]==self.middle.pk)
            self.assertEqual(self.post(self.middle,{"version":row["version"],"action":task}).status_code,302)
        observations = MetricObservation.objects.values_list("pk","observed_at","value","revision","source_record_id")
        metrics = set(observations)
        self.assertTrue(metrics)
        audit = set(AuditEvent.objects.values_list("pk",flat=True))
        self.assertTrue({"collection.pause","collection.resume","collection.resume_instagram"} <=
                        set(AuditEvent.objects.values_list("action",flat=True)))
        self.assertEqual({row["reason"] for row in jobs_report()["unsafe"]},{"expired_instagram"})
        self.assertEqual(runner.run_due()["skipped"],3)
        self.start.assert_not_called()
        for job in (self.middle,self.jobs[0],self.jobs[2]):
            self.review(job)
            matching = next(r for r in self.preflight() if r["job_id"]==str(job.pk))
            self.assertEqual(matching["expired_recovery"],"approved")
            self.assertTrue(matching["eligible_for_cron"])
            self.assertFalse(matching["safe"])
            with patch.dict(os.environ, ARTIST_SYNC_MODE="queue"):
                self.assertEqual(dispatch_due(lambda *_:self.fail()),0)
            self.assertTrue(jobs_report()["unsafe"])
            self.now += timedelta(minutes=1)
            self.assertEqual(runner.run_due(retry_job=job.pk)["succeeded"],1)
            job.refresh_from_db()
            self.assertFalse(set(job.cursor_json) & {"continuation","resume_bundled_instagram","expired_instagram_review"})
            run = SyncRun.objects.get(sync_job=job,status="succeeded")
            self.assertTrue(run.counts_json["bundled_resume"])
            self.assertEqual(run.counts_json["window"],self.window)
            self.assertEqual(run.counts_json["backend_identity"],self.original.identity)
            self.assertTrue(AuditEvent.objects.filter(target_label=str(job.pk),user=self.staff,
                action="collection.recover_expired_instagram",pk=run.counts_json["expired_review_id"]).exists())
        self.assertTrue(before <= set(SourceRecord.objects.values_list("pk","payload_hash")))
        self.assertTrue(metrics <= set(observations))
        self.assertTrue(audit <= set(AuditEvent.objects.values_list("pk",flat=True)))
        self.assertEqual(self.requests.count("/users/posts"),3)
        self.assertNotIn("/users/reels",self.requests)
        self.assertEqual(runner.run_due()["requests"],0)
        self.assertEqual(self.start.call_count,3)
        self.assertEqual({row["reason"] for row in jobs_report()["unsafe"]},{"same_day_conflict"})
        self.now += timedelta(days=1)
        self.assertFalse(jobs_report()["unsafe"])
        with patch("provenance.collectors.providers.omkar_client",return_value=self.fetch):
            self.assertEqual(runner.run_due()["succeeded"],3)
        self.assertEqual(SyncRun.objects.filter(status="succeeded",counts_json__topology="remote").count(),3)

    def test_approval_requires_exact_seal_and_receipt_even_if_updated_at_is_unchanged(self):
        data = self.form(self.job)
        original = self.job.cursor_json
        changed = deepcopy(original)
        state = changed["continuation"]
        state["processed"] += 1
        state.pop("checksum")
        state["checksum"]=content_hash(state)
        SyncJob.objects.filter(pk=self.job.pk).update(cursor_json=changed)
        self.assertEqual(self.post(self.job,data).status_code,409)
        SyncJob.objects.filter(pk=self.job.pk).update(cursor_json=original)
        self.assertEqual(self.post(self.job,{**data,"review":"bad"}).status_code,409)
        self.now += timedelta(minutes=1)
        SyncRun.objects.create(sync_job=self.job,status="failed",started_at=self.now,error_summary="invalid_scraper_backend",
            counts_json={"outcome":"configuration","requests":0})
        self.assertEqual(self.post(self.job,data).status_code,409)
        self.assertFalse(AuditEvent.objects.filter(action="collection.recover_expired_instagram").exists())

    def test_no_force_ordinary_retry_queue_or_unprivileged_approval(self):
        data = self.form(self.job)
        for action in ("resume_instagram","retry"):
            self.assertEqual(self.post(self.job,{**data,"action":action}).status_code,409)
        with patch.dict(os.environ,ARTIST_SYNC_MODE="queue"):
            self.assertEqual(self.post(self.job,data).status_code,409)
        self.client.force_login(get_user_model().objects.create_user(username="viewer"))
        self.assertEqual(self.post(self.job,data).status_code,403)
        self.assertEqual(runner.run_due(force=True)["requests"],0)
        self.start.assert_not_called()

    def test_no_expired_approval_after_cooldown_pause_lease_or_corruption(self):
        data = self.form(self.job)
        jobs = SyncJob.objects.filter(pk=self.job.pk)
        for values in ({"enabled":False},{"lease_token":uuid4()},
                       {"cursor_json":{**self.job.cursor_json,"provider_paused":True}},
                       {"cursor_json":{**self.job.cursor_json,"continuation":{}}}):
            jobs.update(**values)
            self.assertEqual(self.post(self.job,data).status_code,409)
            jobs.update(enabled=True,lease_token=None,cursor_json=self.job.cursor_json)
        CollectionBudget.objects.create(provider="instagram",resume_at=self.now+timedelta(hours=2))
        self.assertEqual(self.post(self.job,data).status_code,409)

    def test_review_expires_and_rechecks_pin_and_saved_evidence_before_network(self):
        self.review(self.job)
        prior=deepcopy(self.job.cursor_json)
        for change in ({"ARTIST_SCRAPER_INSTAGRAM_REVISION":"a"*40}, {"ARTIST_HOSTED_FALLBACK":"instagram"},
                       {"ARTIST_SCRAPER_INSTAGRAM_TOKEN":""}, {"ARTIST_SCRAPER_CONTRACT":"0"}):
            with patch.dict(os.environ,change):
                self.assertEqual(runner.run_due()["requests"],0)
        self.assertEqual(runner.run_due(force=True)["requests"],0)
        self.now += timedelta(hours=49)
        self.assertEqual(runner.run_due()["requests"],0)
        self.job.refresh_from_db()
        self.assertEqual(self.job.cursor_json,prior)
        self.review(self.job)
        SourceRecord.objects.filter(sync_run__sync_job=self.job,object_type="user-profile").update(payload_hash="a"*64)
        self.assertEqual(runner.run_due()["requests"],0)
        self.start.assert_not_called()
        self.assertTrue(SyncJob.objects.get(pk=self.job.pk).cursor_json["continuation"])

    def test_approved_failure_preserves_window_and_requires_new_review(self):
        self.review(self.middle)
        self.outage=True
        old = self.middle.cursor_json["continuation"]
        self.now += timedelta(minutes=1)
        self.assertEqual(runner.run_due()["failed"],1)
        self.middle.refresh_from_db()
        self.assertEqual(self.middle.cursor_json["continuation"],old)
        self.assertEqual(runner.run_due()["requests"],0)
        self.outage=False
        self.review(self.middle)
        self.now += timedelta(minutes=1)
        self.assertEqual(runner.run_due()["succeeded"],1)
        self.assertNotIn("/users/reels",self.requests)

    def test_partial_attempt_replays_only_verified_unfinished_items(self):
        self.review(self.job)
        self.now += timedelta(minutes=1)
        fetch = self.fetch

        def two_items(path, **params):
            if path == "/users/posts":
                return {"posts":[{"id":"9","code":"p9"},{"id":"10","code":"p10"}]}
            return fetch(path, **params)

        with patch.object(self,"fetch",side_effect=two_items), patch.dict(os.environ,ARTIST_SYNC_BATCH_ITEMS="1"):
            self.assertEqual(runner.run_due(social_rounds=3)["failed"],1)
        self.assertEqual(self.start.call_count,1)
        self.job.refresh_from_db()
        branch = self.job.cursor_json["continuation"]["branches"]["users-posts:42"]
        self.assertEqual(branch["pending"],{"1":"10"})
        self.assertEqual(runner.run_due()["requests"],0)
        self.review(self.job)
        page = SourceRecord.objects.filter(pk=branch["source_id"])
        page.update(payload_hash="0"*64)
        self.assertEqual(runner.run_due()["requests"],0)
        self.assertEqual(self.start.call_count,1)
        page.update(payload_hash=branch["hash"])
        self.now += timedelta(minutes=1)
        self.requests.clear()
        with patch.object(self,"fetch",wraps=fetch) as calls:
            self.assertEqual(runner.run_due()["succeeded"],1)
        self.assertNotIn("/users/posts",self.requests)
        self.assertNotIn("/users/reels",self.requests)
        self.assertEqual([call.kwargs["post"] for call in calls.call_args_list if
                          call.args[0]=="/posts/details"],["p10"])

    def test_reject_mixed_receipts_and_fake_zero_request_failures(self):
        data = self.form(self.middle)
        latest = SyncRun.objects.filter(sync_job=self.middle).latest("created_at")
        original = latest.counts_json
        for change in ({"requests":1},{"backend_identity":self.remote.identity},{"advanced":True}):
            SyncRun.objects.filter(pk=latest.pk).update(counts_json={**original,**change})
            self.assertEqual(self.post(self.middle,data).status_code,409)
        SyncRun.objects.filter(pk=latest.pk).update(counts_json=original)
        receipt = SyncRun.objects.filter(sync_job=self.middle,counts_json__backend_identity=self.original.identity).first()
        receipt.counts_json["backend_identity"] = self.remote.identity
        receipt.save()
        self.assertEqual(self.post(self.middle,data).status_code,409)
        self.assertEqual(runner.run_due()["requests"],0)

    def test_same_day_conflict_and_removed_staff_prevent_use(self):
        self.review(self.job)
        source = SourceRecord.objects.filter(sync_run__sync_job=self.job).first()
        prior = source.sync_run
        conflict = SyncRun.objects.create(sync_job=self.job,status="failed",
            counts_json={"backend_identity":self.remote.identity})
        SyncRun.objects.filter(pk=conflict.pk).update(created_at=self.now-timedelta(days=12))
        SourceRecord.objects.filter(pk=source.pk).update(sync_run=conflict,observed_at=self.now)
        self.assertEqual(runner.run_due()["requests"],0)
        SourceRecord.objects.filter(pk=source.pk).update(sync_run=prior,observed_at=source.observed_at)
        self.staff.is_staff=False
        self.staff.save()
        self.assertEqual(runner.run_due()["requests"],0)
        self.start.assert_not_called()

    def test_fresh_utc_boundary_and_changed_upstream_identity(self):
        self.now -= timedelta(days=1)
        page = self.client.get(self.index)
        self.assertNotContains(page,"Approve expired Instagram recovery")
        self.assertContains(page,"Resume on original Instagram scraper")
        self.now += timedelta(days=1)
        self.review(self.job)
        before = self.job.cursor_json["continuation"]
        count = SourceRecord.objects.count()
        self.now += timedelta(minutes=1)
        with patch.object(self,"fetch",return_value={"id":"43","is_private":False}):
            self.assertEqual(runner.run_due()["failed"],1)
        self.job.refresh_from_db()
        self.assertEqual(before,self.job.cursor_json["continuation"])
        self.assertEqual(SourceRecord.objects.count(),count)
        row = next(row for row in self.preflight() if row["job_id"]==str(self.job.pk))
        self.assertEqual(row["expired_recovery"],"hold")
