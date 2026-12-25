from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from analytics.models import DashboardSnapshot
from analytics.snapshots import refresh_pending
from provenance.models import CollectionBudget, SyncJob, SyncRun, AuditEvent
from provenance.tests import test_collectors


class CollectionTests(TestCase):
    def setUp(self):
        test_collectors.DailySyncTests.setUp(self)
        test_collectors.DailySyncTests.configure(self)
        self.job = SyncJob.objects.get()
        self.staff = get_user_model().objects.create_user(username="health-staff",is_staff=True)
        self.user = get_user_model().objects.create_user(username="health-viewer")
        self.index = reverse("portal:collection-operations")
        self.action = reverse("portal:collection-action",args=[self.job.pk])
        self.client.force_login(self.staff)

    def version(self):
        return self.client.get(self.index).context["page_obj"][0]["version"]

    def test_operator_controls_and_replay(self):
        version = self.version()
        for action in ("pause","resume","rebuild","backfill"):
            data = dict(action=action,version=self.version(),days=3)
            self.assertRedirects(self.client.post(self.action,data),self.index)
            self.assertEqual(self.client.post(self.action,data).status_code,409)
        self.assertEqual(AuditEvent.objects.filter(action__startswith="collection.").count(),4)
        self.assertEqual(DashboardSnapshot.objects.get(scope__contains=str(self.artist.pk)).history_days,3)
        refresh_pending()
        self.assertFalse(DashboardSnapshot.objects.filter(dirty=True).exists())
        self.assertEqual(self.client.post(self.action,dict(version=self.version(),days=32,action="backfill")).status_code,400)
        self.assertEqual(self.client.post(self.action,dict(version=version,action="retry")).status_code,409)

    def test_failure_and_redaction(self):
        SyncRun.objects.create(sync_job=self.job,status="failed",error_summary="SECRET_BODY",
            counts_json={"endpoint_errors":{"track-details":{"http_503":3,"SECRET_BODY":1}}})
        SyncJob.objects.filter(pk=self.job.pk).update(cursor_json={**self.job.cursor_json, "blocked":True})
        page = self.client.get(self.index)
        self.assertContains(page,"http_503")
        self.assertContains(page,"Stale")
        self.assertNotContains(page,"SECRET_BODY")
        self.assertRedirects(self.client.post(self.action,dict(version=self.version(),action="retry")),self.index)
        self.job.refresh_from_db()
        self.assertNotIn("blocked",self.job.cursor_json)
        self.assertTrue(self.job.enabled)

    def test_staff_csrf_post_only(self):
        data = dict(version=self.version(), action="pause")
        self.assertEqual(self.client.get(self.action).status_code,405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.staff)
        self.assertEqual(csrf.post(self.action,data).status_code,403)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.index).status_code,403)
        self.assertEqual(self.client.post(self.action,data).status_code,403)
        self.job.refresh_from_db()
        self.assertTrue(self.job.enabled)

    def test_safe_progress_and_bad_checkpoint_recovery(self):
        now = timezone.now()
        SyncRun.objects.create(sync_job=self.job, status="succeeded", started_at=now, finished_at=now)
        SyncRun.objects.create(sync_job=self.job, status="failed", started_at=now,
            error_summary="invalid_checkpoint", counts_json={"pending_items":6,"pending_branches":1,
                "fetch_seconds":4.5, "retry_seconds":1.1, "persist_seconds":0.3,
                "http_retries":2,"retry_count":1,"pending_ids":["private-id"]})
        SyncJob.objects.filter(pk=self.job.pk).update(cursor_json={**self.job.cursor_json,
            "continuation":["broken"], "blocked":True, "retry_count":1})
        page = self.client.get(self.index)
        self.assertContains(page,"Fetch 4.5 s")
        self.assertContains(page,"2 HTTP retries")
        self.assertContains(page,"6 pending items")
        self.assertNotContains(page,"private-id")
        insights = self.client.get(reverse("portal:insights", args=[self.artist.pk]))
        self.assertContains(insights, "Last success")
        self.assertContains(insights, "6 pending items")
        self.assertNotContains(insights,"private-id")
        self.assertRedirects(self.client.post(self.action,dict(version=self.version(),action="retry")),self.index)
        self.job.refresh_from_db()
        self.assertEqual(self.job.cursor_json, {"profile_link_id":str(self.link.pk)})

    def test_interrupted_receipt_and_shared_cooldown_override_stale_labels(self):
        now = timezone.now()
        SyncRun.objects.create(sync_job=self.job, status="failed", started_at=now, finished_at=now,
            error_summary="interrupted", counts_json={"outcome":"running", "pending_items":2, "pending_branches":1})
        CollectionBudget.objects.create(provider="spotify", resume_at=now + timedelta(hours=1))
        page = self.client.get(self.index)
        self.assertEqual(page.context["page_obj"][0]["state"], "interrupted")
        self.assertContains(page, "Provider cooldown until")
        self.assertNotContains(page, "Next eligible now")
        insights = self.client.get(reverse("portal:insights", args=[self.artist.pk]))
        self.assertContains(insights, "interrupted")
        self.assertContains(insights, "2 pending items")
        self.assertNotContains(insights, "· running")

    def test_provider_pause_is_signed_audited_and_preserves_individual_pauses(self):
        other = SyncJob.objects.create(connection=self.job.connection, job_type=self.job.job_type,
            enabled=False, cursor_json={"profile_link_id":str(self.link.pk), "blocked":True})
        enrichment = SyncJob.objects.create(connection=self.job.connection, job_type=self.job.job_type,
            enabled=True, cursor_json={"enrichment":"spotify-audio-features"})
        url = reverse("portal:collection-provider-action",args=["spotify"])
        def form(action):
            services = self.client.get(self.index).context["services"]
            self.assertEqual(len(services),6)
            return {"action":action, "version":next(s["version"] for s in services if s["platform"]=="spotify")}
        data = form("pause")
        self.assertEqual(self.client.get(url).status_code,405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.staff)
        self.assertEqual(csrf.post(url,data).status_code,403)
        self.assertRedirects(self.client.post(url,data),self.index)
        self.assertEqual(self.client.post(url,data).status_code,409)
        self.job.refresh_from_db()
        self.assertTrue(self.job.cursor_json["provider_paused"])
        enrichment.refresh_from_db()
        self.assertNotIn("provider_paused",enrichment.cursor_json)
        self.assertRedirects(self.client.post(url,form("resume")),self.index)
        other.refresh_from_db()
        self.assertFalse(other.enabled)
        self.assertEqual(other.cursor_json,{"profile_link_id":str(self.link.pk),"blocked":True})
        self.assertEqual(AuditEvent.objects.filter(action__startswith="collection.provider_").count(),4)
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(url,data).status_code,403)

    def test_bounded_history_redaction_stale_and_upstream_health(self):
        from uuid import uuid4
        from unittest.mock import patch
        now = timezone.now()
        request_id = str(uuid4())
        counts = {"topology":"remote","scraper_revision":"a"*40,"service_stats":{
            "probe_at":now.isoformat(),"probe_error":"","observed_revision":"a"*40,
            "elapsed_ms":20,"calls":2,"failures":[{"endpoint":"artists-details","request_id":request_id,
            "error_code":"provider_upstream_error","body":"SECRET_BODY","status":502,"elapsed_ms":15}]}}
        SyncRun.objects.bulk_create([SyncRun(sync_job=self.job,started_at=now,status="failed",
                                                counts_json=counts) for _ in range(22)])
        with patch("provenance.collectors.private.exchange", side_effect=AssertionError("web I/O")):
            response=self.client.get(self.index)
        self.assertContains(response,request_id)
        self.assertContains(response,"Service ready")
        self.assertContains(response,"Upstream rejected or unavailable")
        self.assertContains(response,"20 failed attempts of 20")
        self.assertNotContains(response,"SECRET_BODY")
        counts["service_stats"]["probe_at"] = (now-timedelta(hours=27)).isoformat()
        SyncRun.objects.filter(sync_job=self.job).update(counts_json=counts)
        self.assertContains(self.client.get(self.index),"Service stale")
