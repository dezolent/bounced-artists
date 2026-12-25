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
