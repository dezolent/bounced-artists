"""Offline regression for blocked bundled jobs after Instagram moved to private DNS."""
from contextlib import nullcontext
from datetime import timedelta
from io import StringIO
import json
import os
from unittest.mock import patch
from urllib.parse import parse_qsl

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from artists.customer_workspaces import collection_artists
from artists.models import ArtistProfileLink, Service
from provenance.collectors import runner
from provenance.collectors.backends import bundled_instagram, scraper_backend
from provenance.collectors.checkpoints import content_hash
from provenance.collectors.cutover import inspect_switch
from provenance.collectors.http import CollectionError
from provenance.models import AuditEvent, CollectionBudget, SourceRecord, SyncJob, SyncRun
from scripts.self_hosted_sync import RuntimeFailure


class InstagramFixture:
    def setUp(self):
        self.original = bundled_instagram()
        self.now = timezone.now().replace(hour=9, minute=0, second=0, microsecond=0)
        self.enterContext(patch("django.utils.timezone.now", side_effect=lambda: self.now))
        self.enterContext(patch.dict(os.environ, ARTIST_SYNC_MODE="cron", ARTIST_SCRAPER_MODE="self_hosted",
            ARTIST_REMOTE_SCRAPERS="instagram", ARTIST_HOSTED_FALLBACK="", ARTIST_SCRAPER_CONTRACT="1",
            ARTIST_SCRAPER_INSTAGRAM_URL="http://scraper-instagram.railway.internal:8080",
            ARTIST_SCRAPER_INSTAGRAM_TOKEN="r"*48, ARTIST_SCRAPER_INSTAGRAM_REVISION=self.original.revision))
        self.remote = scraper_backend("instagram")
        self.staff = get_user_model().objects.create_user(username="operator", is_staff=True)
        self.client.force_login(self.staff)
        self.index = reverse("portal:collection-operations")
        call_command("seed_artists", stdout=StringIO())
        service = Service.objects.create(slug="instagram", name="Instagram")
        for artist in collection_artists():
            ArtistProfileLink.objects.create(artist=artist, platform=service, verification_status="verified",
                url=f"https://www.instagram.com/{artist.bootstrap_key}/")
        call_command("configure_artist_sync", apply=True, stdout=StringIO())
        self.outage = True
        self.requests = []
        with patch.dict(os.environ, ARTIST_REMOTE_SCRAPERS="", ARTIST_SCRAPER_INSTAGRAM_URL=self.original.origin), \
                patch("provenance.collectors.providers.omkar_client", return_value=self.fetch):
            for _ in range(4):
                self.assertEqual(runner.run_due()["failed"], 3)
                self.now += timedelta(minutes=1)
        self.jobs = list(SyncJob.objects.order_by("id"))
        self.assertTrue(all(job.cursor_json["blocked"] for job in self.jobs))
        self.job = self.jobs[0]
        self.outage = False
        self.requests.clear()

    def fetch(self, path, **params):
        self.requests.append(path)
        if path == "/users/profile":
            return {"id":"42", "is_private":False}
        if path == "/users/posts":
            if self.outage:
                raise CollectionError("provider_upstream_error")
            return {"posts":[{"id":"9","code":"p9"}]}
        if path == "/posts/details":
            code = params.get("post","p9")
            return {"id":code.removeprefix("p"),"code":code,"stats":{"like_count":5}}
        if path == "/users/reels":
            return {"reels":[]}
        raise AssertionError(path)

    def approve(self, job, *, expected=302):
        page = self.client.get(self.index)
        row = next(r for r in page.context["page_obj"] if r["job"] == job.pk)
        action = reverse("portal:collection-action", args=[job.pk])
        data = {"action":"resume_instagram","version":row["version"]}
        self.assertEqual(self.client.post(action, data).status_code, expected)
        if expected == 302:
            self.assertContains(page, "Resume on original Instagram scraper")
            self.assertEqual(self.client.post(action, data).status_code, 409)
            prior = job.cursor_json["continuation"]
            job.refresh_from_db()
            self.assertEqual(job.cursor_json["continuation"], prior)
            self.assertNotIn("blocked", job.cursor_json)

    def exchange(self, origin, target, headers, timeout, limit):
        self.assertEqual(origin, self.original.origin)
        self.assertEqual(headers["Authorization"], "Bearer "+"b"*48)
        data = {"platform":"instagram", "revision":self.original.revision, "build":"c"*40, "contract":"1"}
        reply = {"X-Bounced-"+k:v for k,v in data.items()}
        reply["X-Request-ID"] = headers["X-Request-ID"]
        path, _, query = target.partition("?")
        body = dict(data, status="ok") if path == "/ready" else self.fetch(path, **dict(parse_qsl(query)))
        return 200, reply, json.dumps(body).encode()


class InstagramRecoveryTests(InstagramFixture, TestCase):
    def test_three_blocked_jobs_recover_independently_then_use_remote_next_day(self):
        out = StringIO()
        with self.assertRaises(CommandError):
            call_command("check_scraper_backends", provider="instagram", preflight=True, stdout=out)
        reports = json.loads(out.getvalue())["backends"][0]["jobs"]
        self.assertEqual(len(reports), 3)
        for row in reports:
            self.assertTrue(row["blocked"] and row["checkpoint_conflict"] and row["same_day_conflict"])
            self.assertTrue(row["bundled_resume_compatible"])
            self.assertFalse(row["eligible_for_cron"] or row["safe"])
        before = set(SourceRecord.objects.values_list("pk","payload_hash"))
        self.approve(self.job)
        events = []
        output = StringIO()
        with patch("scripts.self_hosted_sync.instagram_recovery_provider",
                   side_effect=lambda b: nullcontext("b"*48)) as start, \
                patch("provenance.collectors.private.exchange", side_effect=self.exchange), \
                patch("sys.stdout", output):
            result = runner.run_due(progress=events.append)
            self.assertEqual((result["succeeded"], result["skipped"]), (1,2))
            self.assertEqual([e["reason"] for e in events if e["event"]=="job_skipped"], ["blocked"]*2)
            for other in self.jobs[1:]:
                self.approve(other)
            self.assertEqual(runner.run_due()["succeeded"], 2)
            self.assertEqual(start.call_count, 3)
        self.assertEqual(AuditEvent.objects.filter(action="collection.resume_instagram").count(), 3)
        self.assertNotIn("b"*48, output.getvalue())
        self.assertNotIn("r"*48, output.getvalue())
        self.assertEqual(self.requests.count("/users/posts"), 3)
        self.assertNotIn("/users/reels", self.requests)
        self.assertTrue(before <= set(SourceRecord.objects.values_list("pk","payload_hash")))
        self.assertEqual(SyncRun.objects.filter(status="succeeded", counts_json__bundled_resume=True,
            counts_json__backend_identity=self.original.identity, counts_json__topology="bundled").count(), 3)
        for job in SyncJob.objects.all():
            self.assertNotIn("continuation", job.cursor_json)
            self.assertNotIn("resume_bundled_instagram", job.cursor_json)
            self.assertTrue(inspect_switch(job, self.remote)["same_day_conflict"])
        self.assertEqual(scraper_backend("instagram"), self.remote)
        self.now += timedelta(days=1)
        with patch("provenance.collectors.providers.omkar_client", return_value=self.fetch):
            self.assertEqual(runner.run_due()["succeeded"], 3)
        self.assertEqual(SyncRun.objects.filter(status="succeeded", counts_json__topology="remote",
            counts_json__backend_identity=self.remote.identity).count(), 3)

    def test_changed_or_expired_checkpoint_and_throttle_refuse_approval(self):
        pending = self.job.cursor_json["continuation"]
        original = self.job.cursor_json
        for change in (dict(owner="other"), dict(identity="other"), dict(window="2020-01-01")):
            state = {**pending, **change}
            state.pop("checksum")
            state["checksum"] = content_hash(state)
            SyncJob.objects.filter(pk=self.job.pk).update(cursor_json={**original,"continuation":state})
            self.approve(self.job, expected=409)
        SyncJob.objects.filter(pk=self.job.pk).update(cursor_json=original)
        CollectionBudget.objects.create(provider="instagram", resume_at=self.now+timedelta(hours=1))
        self.approve(self.job, expected=409)
        page = self.client.get(self.index)
        self.assertContains(page, "Recovery is on hold.")
        self.assertNotContains(page, "Retry failed batch")
        row = next(row for row in page.context["page_obj"] if row["job"] == self.job.pk)
        url = reverse("portal:collection-action", args=[self.job.pk])
        self.assertEqual(self.client.post(url, {"version":row["version"],"action":"retry"}).status_code, 409)
        self.job.refresh_from_db()
        self.assertEqual(self.job.cursor_json, original)

    def test_failure_keeps_progress_and_never_tries_remote_or_hosted(self):
        self.approve(self.job)
        before = self.job.cursor_json["continuation"]
        with patch("scripts.self_hosted_sync.instagram_recovery_provider", side_effect=RuntimeFailure("unavailable")), \
                patch("provenance.collectors.providers.omkar_client") as provider:
            self.assertEqual(runner.run_due()["failed"], 1)
            provider.assert_not_called()
        self.job.refresh_from_db()
        self.assertEqual(self.job.cursor_json["continuation"], before)
        self.assertIn("resume_bundled_instagram", self.job.cursor_json)
        self.assertEqual(SyncRun.objects.latest("created_at").error_summary, "provider_startup_unavailable")

    def test_dispatch_rechecks_approval_and_pin_without_touching_saved_state(self):
        self.approve(self.job)
        before = self.job.cursor_json
        with patch.dict(os.environ, ARTIST_SCRAPER_INSTAGRAM_REVISION="d"*40), \
                patch("scripts.self_hosted_sync.instagram_recovery_provider") as start:
            self.assertEqual(runner.run_due()["failed"], 1)
            start.assert_not_called()
        self.job.refresh_from_db()
        self.assertEqual(self.job.cursor_json, before)
        self.assertEqual(SyncRun.objects.latest("created_at").error_summary, "unsafe_backend_switch")

    def test_repeated_failure_stops_after_three_stalls_without_losing_reels(self):
        self.approve(self.job)
        self.outage = True
        before = self.job.cursor_json["continuation"]
        with patch("scripts.self_hosted_sync.instagram_recovery_provider",
                   side_effect=lambda b: nullcontext("b"*48)) as start, \
                patch("provenance.collectors.private.exchange", side_effect=self.exchange), \
                patch("sys.stdout", StringIO()):
            for _ in range(3):
                self.assertEqual(runner.run_due()["failed"], 1)
                self.now += timedelta(minutes=1)
            self.assertEqual(runner.run_due()["skipped"], 3)
            self.assertEqual(start.call_count, 3)
        self.job.refresh_from_db()
        self.assertTrue(self.job.cursor_json["blocked"])
        self.assertEqual(self.job.cursor_json["continuation"], before)
        self.assertNotIn("/users/reels", self.requests)

    def test_cross_day_conflict_and_operator_permissions(self):
        self.now += timedelta(days=1)
        report = inspect_switch(self.job, self.remote)
        self.assertTrue(report["checkpoint_conflict"])
        self.assertFalse(report["same_day_conflict"] or report["safe"])
        row = next(row for row in self.client.get(self.index).context["page_obj"] if row["job"] == self.job.pk)
        url = reverse("portal:collection-action", args=[self.job.pk])
        self.assertEqual(self.client.post(url, {"version":row["version"], "action":"retry"}).status_code, 409)
        self.client.force_login(get_user_model().objects.create_user(username="viewer"))
        self.assertEqual(self.client.post(url, {"version":row["version"],"action":"resume_instagram"}).status_code, 403)
        self.job.refresh_from_db()
        self.assertTrue(self.job.cursor_json["blocked"])
        self.assertFalse(AuditEvent.objects.filter(action="collection.resume_instagram").exists())

    def test_changed_same_day_evidence_prevents_recovery_before_provider_io(self):
        self.approve(self.job)
        receipt = SyncRun.objects.filter(sync_job=self.job, sourcerecord__isnull=False).first()
        # Emulate unrelated conflicting evidence in the disposable database.
        receipt.counts_json["backend_identity"] = self.remote.identity
        receipt.save(update_fields=["counts_json"])
        before = self.job.cursor_json
        with patch("scripts.self_hosted_sync.instagram_recovery_provider") as start:
            self.assertEqual(runner.run_due()["failed"], 1)
            start.assert_not_called()
        self.job.refresh_from_db()
        self.assertEqual(self.job.cursor_json, before)
