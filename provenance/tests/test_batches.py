import os
from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from urllib.error import HTTPError

from django.core.management import call_command, CommandError
from django.test import TestCase
from django.utils import timezone

from analytics.models import DashboardSnapshot, MetricObservation
from artists.models import ArtistProfileLink, Service
from provenance.collectors.http import Budget, CollectionError, JsonClient
from provenance.collectors.runner import run_due
from provenance.models import SourceRecord, SyncJob, SyncRun
from . import test_collectors


class BatchTests(TestCase):
    def setUp(self):
        test_collectors.DailySyncTests.setUp(self)
        self.link.delete()
        self.social("youtube", "https://www.youtube.com/@collector")
        self.calls = []
        self.failure = None

    def social(self, slug, url):
        service = Service.objects.create(name=slug, slug=slug)
        ArtistProfileLink.objects.create(artist=self.artist, platform=service, url=url, verification_status="verified")
        test_collectors.DailySyncTests.configure(self)

    def fetch(self, path, **kwargs):
        self.calls.append((path, kwargs))
        if path == "/channels/details":
            return {"channel":{"id":"channel"}}
        if path == "/channels/videos":
            if kwargs.get("cursor"):
                return {"videos":[{"id":"c"}]}
            return {"videos":[{"id":"a"}, {"id":"b"}], "next_cursor":"next"}
        if path == "/videos/details":
            if self.failure and kwargs["video"] == "b":
                raise CollectionError(self.failure)
            return {"video":{"id":kwargs["video"], "view_count":10}}
        return {"videos":[], "shorts":[], "playlists":[]}

    def test_commit_resume_partial_page_and_strict_cli(self):
        with patch("provenance.collectors.providers.omkar_client", return_value=self.fetch):
            with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"), self.assertRaises(CommandError):
                call_command("sync_artist_platforms", apply=True, stdout=StringIO())
            job = SyncJob.objects.get()
            self.assertEqual(job.cursor_json["continuation"]["branches"]["channels-videos:channel"]["pending"], {"1":"b"})
            self.assertEqual(SyncRun.objects.get().counts_json["outcome"], "continuation")
            self.assertTrue(DashboardSnapshot.objects.filter(revoked=False, dirty=False).exists())
            self.assertEqual(run_due()["succeeded"], 1)
            job.refresh_from_db()
            self.assertNotIn("continuation", job.cursor_json)
            self.assertEqual(MetricObservation.objects.count(), 3)
            self.assertEqual(sum(path == "/channels/videos" for path,_ in self.calls), 2)
            self.assertEqual([kw["video"] for path,kw in self.calls if path == "/videos/details"], list("abc"))

    def test_finite_cron_revisits_only_unfinished_profiles(self):
        self.social("instagram", "https://www.instagram.com/collector/")
        order = []
        def client(platform, budget):
            order.append(platform)
            if platform == "youtube":
                return self.fetch
            return lambda path, **params: {"id":"42", "posts":[], "reels":[]}
        with patch("provenance.collectors.providers.omkar_client", side_effect=client), \
                patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"):
            result = run_due(social_rounds=4)
        self.assertEqual((result["succeeded"], result["failed"]), (2, 0))
        self.assertEqual(order, ["youtube", "instagram", "youtube", "youtube", "youtube"])
        self.assertEqual(SyncRun.objects.filter(status="failed", error_summary="batch_limit").count(), 3)
        self.assertEqual(result["resumed_batches"], 3)
        self.assertEqual([kw["video"] for path,kw in self.calls if path == "/videos/details"], list("abc"))
        self.assertEqual(MetricObservation.objects.count(), 3)

    def test_cron_retries_keep_global_and_per_profile_caps_and_strict_exit(self):
        def client(platform, budget):
            def fetch(path, **params):
                budget.take()
                return self.fetch(path, **params)
            return fetch
        with patch("provenance.collectors.providers.omkar_client", side_effect=client), \
                patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"):
            with self.assertRaises(CommandError):
                call_command("sync_artist_platforms", apply=True, social_rounds=4,
                             job_request_limit=4, stdout=StringIO())
            self.assertEqual(len(self.calls), 4)
            self.assertEqual(SyncRun.objects.count(), 2)
            self.assertEqual(SyncRun.objects.latest("created_at").error_summary, "job_request_limit")
            result = run_due(social_rounds=4, request_limit=2)
            self.assertEqual((result["requests"], result["failed"]), (2, 1))
            self.assertTrue(SyncJob.objects.get().cursor_json["continuation"])

    def test_no_new_batch_when_job_count_exhausted_or_no_progress(self):
        with patch("provenance.collectors.providers.omkar_client", return_value=self.fetch), \
                patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"):
            self.assertEqual(run_due(social_rounds=3, job_limit=1)["failed"], 1)
        self.assertEqual(SyncRun.objects.count(), 1)
        with patch("provenance.collectors.providers.omkar_client", return_value=self.fetch):
            self.failure = "provider_upstream_error"
            self.assertEqual(run_due(social_rounds=3)["failed"], 1)
        self.assertEqual(SyncRun.objects.count(), 2)

    def test_followup_batch_gets_new_time_slice_but_shares_deadline(self):
        clock = [0]
        def slow(path, **params):
            if path == "/videos/details":
                clock[0] += 3
            return self.fetch(path, **params)
        with patch("provenance.collectors.providers.omkar_client", return_value=slow), \
                patch("time.monotonic", side_effect=lambda: clock[0]):
            result = run_due(social_rounds=3, job_time_limit=5, time_limit=20)
        self.assertEqual((result["succeeded"], result["failed"]), (1, 0))
        self.assertEqual(SyncRun.objects.filter(error_summary="job_time_limit").count(), 2)
        self.assertEqual(MetricObservation.objects.count(), 3)
        self.assertEqual(sum(path == "/channels/videos" for path,_ in self.calls), 2)

    def test_shared_deadline_stops_further_batches(self):
        clock = [0]
        def slow(path, **params):
            if path == "/videos/details":
                clock[0] += 3
            return self.fetch(path, **params)
        with patch("provenance.collectors.providers.omkar_client", return_value=slow), \
                patch("time.monotonic", side_effect=lambda: clock[0]):
            result = run_due(social_rounds=4, job_time_limit=5, time_limit=8)
        self.assertEqual((result["succeeded"], result["failed"]), (0, 1))
        self.assertEqual(SyncRun.objects.count(), 2)
        self.assertEqual(SyncRun.objects.latest("created_at").error_summary, "time_limit")
        self.assertEqual(MetricObservation.objects.count(), 1)

    def test_tiktok_music_pagination_continues_across_page_limits(self):
        SyncJob.objects.update(enabled=False)
        self.social("tiktok", "https://www.tiktok.com/@collector")
        cursors = []
        def tiktok(path, **params):
            if path == "/users/profile":
                return {"id":"42", "username":"collector", "is_private":False}
            if path == "/music/details":
                return {"id":"55", "is_private":False}
            if path == "/music/videos":
                cursors.append(params.get("cursor"))
                return {"music_id":"55", "videos":[{"id":str(len(cursors)), "author":{"id":"77"}}],
                        "next_cursor":str(len(cursors)) if len(cursors) < 3 else None}
            return {"videos":[], "playlists":[]}
        with patch("provenance.collectors.providers.omkar_client", return_value=tiktok), \
                patch("provenance.collectors.tiktok_catalog.music_context", return_value=(["55"], None)), \
                patch.dict(os.environ, ARTIST_SYNC_BATCH_PAGES="2"):
            result = run_due(social_rounds=3)
        self.assertEqual((result["succeeded"], result["failed"]), (1, 0))
        self.assertEqual(result["resumed_batches"], 2)
        self.assertEqual(cursors, [None, "1", "2"])
        self.assertEqual(SourceRecord.objects.filter(object_type="tiktok-usage-video").count(), 3)

    def test_transient_page_retried_once_after_other_jobs_and_persistent_outage_still_fails(self):
        self.social("instagram","https://www.instagram.com/collector/")
        now = [timezone.now()]
        def client(platform, budget):
            if platform == "instagram":
                now[0] += timedelta(minutes=1)
                return lambda path, **kwargs: {"id":"42", "posts":[], "reels":[]}
            return self.fetch
        self.failure = "provider_upstream_error"
        with patch("provenance.collectors.providers.omkar_client", side_effect=client), \
                patch("django.utils.timezone.now", side_effect=lambda:now[0]):
            result = run_due(social_rounds=4)
        self.assertEqual((result["succeeded"], result["failed"]), (1, 1))
        self.assertEqual(result["resumed_batches"], 1)
        self.assertEqual(SyncRun.objects.filter(error_summary="provider_upstream_error").count(), 2)
        self.assertEqual([kw["video"] for path,kw in self.calls if path == "/videos/details"], list("abb"))

    def test_instagram_limited_reels_survive_posts_outage_and_retry(self):
        SyncJob.objects.update(enabled=False)
        self.social("instagram","https://www.instagram.com/collector/")
        requests = []
        def instagram(path, **kwargs):
            requests.append(path)
            if path == "/users/posts":
                if requests.count(path) == 1:
                    raise CollectionError("provider_upstream_error")
                return {"posts":[]}
            if path == "/users/reels":
                return {"reels":[{"id":"9", "code":"a"}], "next_cursor":None, "has_more":True}
            if path == "/posts/details":
                return {"id":"9","code":"a","stats":{"like_count":7}}
            return {"id":"42"}
        with patch("provenance.collectors.providers.omkar_client", return_value=instagram), \
                patch.dict(os.environ, ARTIST_SCRAPER_MODE="self_hosted",
                           ARTIST_SCRAPER_INSTAGRAM_URL="http://127.0.0.1:1234"):
            self.assertEqual(run_due(social_rounds=3)["failed"], 1)
            run = SyncRun.objects.get()
            self.assertEqual(run.counts_json["endpoint_errors"], {"users-posts":{"provider_upstream_error":1}})
            self.assertEqual(run.counts_json["provider_limits"]["users-reels"]["returned"], 1)
            self.assertEqual(run_due()["succeeded"], 1)
        self.assertEqual(requests.count("/users/reels"), 1)
        self.assertEqual(MetricObservation.objects.count(), 1)
        self.assertEqual(SyncRun.objects.get(status="succeeded").counts_json["provider_limits"],
                         run.counts_json["provider_limits"])

    def test_failed_detail_and_other_provider_progress(self):
        self.social("instagram", "https://www.instagram.com/collector/")
        self.failure = "http_502"
        def client(platform, budget):
            if platform == "youtube":
                return self.fetch
            return lambda path, **params: {"id":"42", "posts":[], "reels":[]}
        with patch("provenance.collectors.providers.omkar_client", side_effect=client):
            result = run_due()
            self.assertEqual((result["failed"],result["succeeded"]), (1,1))
            run = SyncRun.objects.get(status="failed")
            self.assertEqual(run.error_summary, "http_502")
            self.assertEqual(run.counts_json["endpoint_errors"]["video-details"], {"http_502":1})
            self.failure = None
            self.assertEqual(run_due()["succeeded"], 1)
            self.assertEqual(SourceRecord.objects.filter(object_type="video-details").count(), 3)
            self.assertEqual(SyncRun.objects.filter(sync_job__connection__service__slug="instagram").count(), 1)

    def test_block_auth_and_throttle(self):
        self.failure = "http_401"
        with patch("provenance.collectors.providers.omkar_client", return_value=self.fetch):
            self.assertEqual(run_due()["failed"], 1)
            self.assertEqual(run_due()["skipped"], 1)
            self.assertTrue(SyncJob.objects.get().cursor_json["blocked"])
        client = JsonClient("https://example.invalid", budget=Budget(3))
        with patch.object(client.opener, "open", side_effect=HTTPError("",429,"",{"Retry-After":"120"},None)), patch("time.sleep") as sleep:
            with self.assertRaisesRegex(CollectionError, "http_429"):
                client.get("/videos/details")
            sleep.assert_not_called()
        self.assertEqual(client.budget.retry_after, 120)
        self.assertEqual(client.budget.used, 1)

    def test_no_progress_is_not_success(self):
        def malformed(path, **params):
            if path == "/channels/videos":
                return {"videos":[], "has_more":True}
            return self.fetch(path, **params)
        with patch("provenance.collectors.providers.omkar_client", return_value=malformed):
            self.assertEqual(run_due()["failed"], 1)
        self.assertEqual(SyncRun.objects.get().error_summary, "missing_pagination_cursor")

    def test_slow_persistence_is_measured_and_recovery_keeps_pending(self):
        from provenance.collectors import runner
        persist = runner.persist
        clock = [0]
        def slow(run, row, at):
            result = persist(run, row, at)
            if row.endpoint == "video-details":
                clock[0] += 6
            return result
        with patch("provenance.collectors.providers.omkar_client", return_value=self.fetch):
            with patch("time.monotonic", side_effect=lambda:clock[0]), patch.object(runner,"persist",side_effect=slow):
                self.assertEqual(run_due(job_time_limit=5)["failed"], 1)
            run = SyncRun.objects.get()
            self.assertEqual(run.counts_json["persist_seconds"], 6)
            self.assertEqual(run.error_summary, "job_time_limit")
            self.assertEqual(run_due()["succeeded"], 1)
            self.assertEqual(MetricObservation.objects.count(), 3)

    def test_instagram_and_tiktok_resume_discovery_without_refetching_list(self):
        SyncJob.objects.update(enabled=False)
        self.social("instagram","https://www.instagram.com/collector/")
        self.social("tiktok","https://www.tiktok.com/@collector")
        calls = []
        profile = {"id":"42","username":"collector","is_private":False}
        def stub(path, **params):
            calls.append(path)
            if path == "/users/profile":
                return profile
            if path == "/users/videos":
                return {"videos":[{"id":n,"author":profile,"is_private":False} for n in ("101","102")]}
            if path == "/videos/details":
                return {"id":params["video"],"author":profile,"is_private":False,"stats":{"play_count":0}}
            if path == "/users/posts":
                return {"posts":[{"id":n,"code":n} for n in ("201","202")]}
            if path == "/posts/details":
                return {"id":params["post"],"code":params["post"],"stats":{"like_count":9}}
            return {"reels":[],"playlists":[]}
        with patch("provenance.collectors.providers.omkar_client", return_value=stub):
            with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"):
                self.assertEqual(run_due()["failed"],2)
            self.assertEqual(run_due()["succeeded"],2)
        self.assertEqual(calls.count("/users/videos"),1)
        self.assertEqual(calls.count("/users/posts"),1)
        self.assertEqual(MetricObservation.objects.count(),4)
