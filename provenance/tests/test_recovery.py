from datetime import timedelta
from io import BytesIO, StringIO
import json
import os
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4

from django.core.management import call_command, CommandError
from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from analytics import snapshots
from analytics.models import DashboardSnapshot, MetricObservation
from artists.models import ArtistProfileLink
from provenance.collectors import runner
from provenance.collectors.http import Budget, CollectionError, JsonClient
from provenance.models import SourceRecord, SyncJob, SyncRun, CollectionBudget
from . import test_batches


class RecoveryTests(TestCase):
    setUp = test_batches.BatchTests.setUp
    social = test_batches.BatchTests.social
    fetch = test_batches.BatchTests.fetch

    def run_batch(self, fetch=None, **kwargs):
        with patch("provenance.collectors.providers.omkar_client", return_value=fetch or self.fetch):
            return runner.run_due(**kwargs)

    def partial(self):
        with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"):
            self.assertEqual(self.run_batch()["failed"], 1)
        return SyncJob.objects.get()

    def test_tampered_page_never_supplies_pending_detail(self):
        self.partial()
        SourceRecord.objects.filter(object_type="channels-videos").update(
            payload_json={"videos":[{"id":"a"}, {"id":"foreign"}]})
        self.assertEqual(self.run_batch()["failed"], 1)
        self.assertTrue(SyncJob.objects.get().cursor_json["blocked"])
        self.assertEqual(SyncRun.objects.latest("created_at").error_summary, "checkpoint_evidence_mismatch")
        self.assertFalse(SourceRecord.objects.filter(external_id="foreign").exists())

    def test_missing_page_and_malformed_state_have_recovery(self):
        job = self.partial()
        for invalid in ([], {"identity":job.cursor_json["continuation"]["identity"], "window":"bad"}):
            with transaction.atomic():
                state = dict(job.cursor_json, continuation=invalid)
                SyncJob.objects.update(cursor_json=state)
                self.assertEqual(self.run_batch()["failed"], 1)
                self.assertEqual(SyncRun.objects.latest("created_at").error_summary, "invalid_checkpoint")
                self.assertEqual(self.run_batch(force=True)["succeeded"], 1)
                transaction.set_rollback(True)
        SourceRecord.objects.filter(object_type="channels-videos").delete()
        self.assertEqual(self.run_batch()["failed"], 1)
        self.assertEqual(SyncRun.objects.latest("created_at").error_summary, "missing_page_evidence")
        self.assertEqual(self.run_batch(force=True)["succeeded"], 1)

    def test_legacy_pending_ids_and_expiry(self):
        job = self.partial()
        state = job.cursor_json["continuation"]
        for key in set(state)-{"identity","window","branches","processed"}:
            state.pop(key)
        job.save()
        with transaction.atomic():
            self.assertEqual(self.run_batch()["succeeded"], 1)
            self.assertEqual([kw["video"] for path,kw in self.calls if path == "/videos/details"], list("abc"))
            transaction.set_rollback(True)
        state["window"] = (timezone.now().date()-timedelta(days=7)).isoformat()
        job.save()
        self.assertEqual(self.run_batch()["succeeded"], 1)
        self.assertEqual(sum(path == "/channels/videos" for path,_ in self.calls), 4)

    def test_cursor_failures_are_bounded(self):
        for failure, code in (("repeat","repeated_pagination_cursor"), ("empty","non_advancing_page"),
                              ("expired","expired_pagination_cursor"), ("schema","invalid_collection_shape")):
            def bad(path, **params):
                if path == "/channels/videos" and "cursor" in params:
                    if failure == "expired":
                        raise CollectionError("http_410")
                    if failure == "schema":
                        return {"videos":"bad"}
                    return {"videos":[] if failure == "empty" else [{"id":"z"}], "next_cursor":"next"}
                return self.fetch(path, **params)
            with transaction.atomic():
                self.assertEqual(self.run_batch(bad, social_rounds=3)["failed"], 1)
                self.assertEqual(SyncRun.objects.get().error_summary, code)
                self.assertTrue(SyncJob.objects.get().cursor_json.get("blocked"))
                transaction.set_rollback(True)

    def test_youtube_branch_duplicates_and_playlist_resume(self):
        def many(path, **params):
            if path == "/channels/shorts":
                return {"shorts":[{"id":"a"}, {"id":"s"}]}
            if path == "/channels/live":
                return {"videos":[{"id":"s"}, {"id":"l"}]}
            if path == "/channels/playlists":
                return {"playlists":[{"id":"p"}, {"id":"q"}]}
            return self.fetch(path, **params)
        with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="2"):
            result = self.run_batch(many, social_rounds=6)
        self.assertEqual(result["succeeded"], 1)
        self.assertEqual(MetricObservation.objects.count(), 5)
        self.assertEqual(SourceRecord.objects.filter(object_type="channels-playlists").count(), 1)
        self.assertEqual([kw["video"] for path,kw in self.calls if path == "/videos/details"], list("abcsl"))

    def test_pause_or_lost_lease_during_detail_does_not_write_or_advance(self):
        for change in ({"enabled":False}, {"lease_token":uuid4()}):
            with transaction.atomic():
                def pause(path, **params):
                    if path == "/videos/details":
                        SyncJob.objects.update(**change)
                    return self.fetch(path, **params)
                result = self.run_batch(pause, social_rounds=3)
                self.assertEqual(result["failed"], 1)
                self.assertEqual(MetricObservation.objects.count(), 0)
                self.assertTrue(SyncJob.objects.filter(**change).exists())
                self.assertFalse(SyncRun.objects.filter(status="running").exists())
                transaction.set_rollback(True)

    def test_retry_paused_between_batches_counts_one_failure(self):
        def pause(event):
            if event["event"] == "job_finished":
                SyncJob.objects.update(enabled=False)
        with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"):
            result = self.run_batch(progress=pause, social_rounds=3)
        self.assertEqual((result["failed"], result["skipped"],result["succeeded"]), (1,0,0))
        self.assertEqual(SyncRun.objects.count(),1)

    def test_profile_replaced_during_fetch_and_between_attempts(self):
        def switched(path, **params):
            if path == "/videos/details":
                ArtistProfileLink.objects.update(url="https://www.youtube.com/@replacement")
            return self.fetch(path, **params)
        self.assertEqual(self.run_batch(switched)["failed"], 1)
        self.assertEqual(MetricObservation.objects.count(), 0)
        self.assertEqual(self.run_batch()["succeeded"], 1)
        self.assertEqual(sum(path == "/channels/videos" for path,_ in self.calls), 3)

    def test_unresolved_deduplicated_progress_and_stalled_attempts(self):
        self.failure = "provider_upstream_error"
        self.assertEqual(self.run_batch()["failed"], 1)
        with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"):
            result = self.run_batch(force=True)
            self.assertEqual(result["snapshots"], 0)
            latest = SyncRun.objects.latest("created_at")
            self.assertTrue(latest.counts_json["advanced"])
            self.assertEqual(latest.counts_json["outcome"],"continuation")
        for _ in range(4):
            self.run_batch()
        self.assertTrue(SyncJob.objects.get().cursor_json["blocked"])
        self.assertEqual(SyncJob.objects.get().cursor_json["retry_count"], 3)
        self.assertEqual(self.run_batch()["skipped"], 1)

    def test_limits_in_followup_and_last_job(self):
        with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"):
            result = self.run_batch(social_rounds=4, job_limit=2)
        self.assertTrue(result["job_limit_reached"])
        self.assertEqual((result["resumed_batches"],result["failed"]), (1,1))
        def client(platform,budget):
            def fetch(path, **params):
                budget.take()
                return self.fetch(path, **params)
            return fetch
        with patch("provenance.collectors.providers.omkar_client",side_effect=client):
            result = runner.run_due(request_limit=2, social_rounds=3)
        self.assertTrue(result["request_limit_reached"])
        self.assertEqual(result["requests"], 2)

    def test_retry_after_is_shared_and_short_wait_is_measured(self):
        budget = Budget(3)
        client = JsonClient("https://example.invalid", budget=budget)
        response = HTTPError("", 429,"",{"Retry-After":"120"},BytesIO())
        with patch.object(client.opener,"open",side_effect=response), patch("time.sleep") as sleep:
            def blocked(platform, actual):
                client.budget = actual
                return client.get
            with patch("provenance.collectors.providers.omkar_client",side_effect=blocked):
                result = runner.run_due(social_rounds=3)
            self.assertEqual(result["requests"],1)
            sleep.assert_not_called()
        self.assertTrue(CollectionBudget.objects.filter(provider="youtube",
            resume_at__gt=timezone.now()+timedelta(seconds=115)).exists())
        self.assertEqual(self.run_batch()["skipped"],1)
        clock = [0]
        client.budget = budget
        client.unavailable_endpoints.clear()
        with patch.object(client.opener, "open", side_effect=[HTTPError("",503,"",{"Retry-After":"2"},BytesIO()),
                BytesIO(b'{"ok":true}')]), patch("time.monotonic", side_effect=lambda:clock[0]), \
                patch("time.sleep", side_effect=lambda x:clock.__setitem__(0,x)), patch("random.uniform",return_value=0):
            client.get("/users/profile")
        self.assertEqual((budget.retries,budget.retry_seconds), (1,2))

    def test_snapshot_failure_after_success_keeps_last_valid_payload_and_summary(self):
        snapshots.rebuild(self.artist)
        row = DashboardSnapshot.objects.get()
        out = StringIO()
        with patch("provenance.collectors.providers.omkar_client",return_value=self.fetch), \
                patch("analytics.snapshots.project", side_effect=RuntimeError("private")), \
                self.assertLogs("analytics.snapshots"), self.assertRaises(CommandError):
            call_command("sync_artist_platforms",apply=True,stdout=out)
        summary = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual((summary["failed"], summary["succeeded"], summary["snapshot_failures"]), (0,1,2))
        self.assertEqual(summary["snapshot_refreshes"],0)
        self.assertEqual(DashboardSnapshot.objects.get(pk=row.pk).payload, row.payload)
        self.assertTrue(DashboardSnapshot.objects.get(pk=row.pk).dirty)
        self.assertNotIn("private",out.getvalue())

    def tiktok_only(self):
        SyncJob.objects.update(enabled=False)
        self.social("tiktok", "https://www.tiktok.com/@collector")

    def test_tiktok_committed_details_cannot_regress_to_list_on_replay(self):
        self.tiktok_only()
        profile = dict(id="42",username="collector",is_private=False)
        def fetch(path, **params):
            self.calls.append(path)
            if path == "/users/profile":
                return profile
            if path == "/users/videos":
                return {"videos":[{"id":"101","author":profile,"stats":{"play_count":8}}]}
            if path == "/videos/details":
                return {"id":"101","author":profile,"stats":{"play_count":10}}
            return {"playlists":[]}
        original = runner.persist
        def crash(run, row, at):
            result = original(run, row, at)
            if row.payload.get("_collection",{}).get("endpoint") == "tiktok-videos-details":
                raise SystemExit
            return result
        with patch.object(runner, "persist", crash), self.assertRaises(SystemExit):
            self.run_batch(fetch)
        self.assertEqual(self.run_batch(fetch)["succeeded"],1)
        self.assertEqual(self.calls.count("/videos/details"),1)
        self.assertEqual(list(MetricObservation.objects.order_by("revision").values_list("value","revision")),
                         [(8,1),(10,2)])

    def test_nested_playlist_and_sound_failures_keep_distinct_pending_work(self):
        self.tiktok_only()
        profile = dict(id="42",username="collector",is_private=False)
        def fetch(path, **params):
            self.calls.append((path, params))
            if path == "/users/profile":
                return profile
            if path == "/users/videos":
                return {"videos":[]}
            if path == "/users/playlists":
                return {"playlists":[{"id":"11","creator":profile}]}
            if path == "/playlists/details":
                return {"id":"11","creator":profile}
            if path == "/playlists/videos":
                return {"playlist_id":"11","videos":[{"id":"101","author":profile,"music":{"id":"55"}}]}
            if path == "/videos/details":
                return {"id":"101","author":profile,"stats":{"play_count":3}}
            if path == "/music/details":
                if params["music"]=="55" and self.failure:
                    raise CollectionError(self.failure)
                return {"id":params["music"],"author":profile}
            self.assertEqual(path, "/music/videos")
            return {"music_id":params["music"], "videos":[
                {"id":params["music"]+"0", "author":{"id":"77"}, "stats":{"play_count":5}},
                {"id":"101","author":profile}]}
        self.failure = "http_502"
        with patch("provenance.collectors.tiktok_catalog.music_context",return_value=(["55","56"],None)), \
                patch.dict(os.environ, ARTIST_SYNC_BATCH_PAGES="1"):
            result = self.run_batch(fetch,social_rounds=5)
            self.assertEqual(result["failed"],1)
            state = SyncJob.objects.get(enabled=True).cursor_json["continuation"]
            self.assertIn("55",state["sounds"])
            self.assertEqual(SyncRun.objects.latest("created_at").counts_json["endpoint_errors"],
                             {"tiktok-music":{"http_502":1}})
            self.assertEqual(self.run_batch(fetch)["failed"],1)
            state = SyncJob.objects.get(enabled=True).cursor_json["continuation"]
            self.assertEqual(state["completed_music"],["56"])
            self.assertEqual(SyncRun.objects.latest("created_at").counts_json["pending_music"],1)
            self.failure = None
            self.assertEqual(self.run_batch(fetch, social_rounds=3)["succeeded"],1)
        self.assertEqual(sum(p=="/users/playlists" for p,_ in self.calls),1)
        self.assertEqual(sum(p=="/music/details" and k["music"]=="56" for p,k in self.calls),1)
        self.assertEqual(set(SourceRecord.objects.filter(object_type="tiktok-usage-video").values_list(
            "external_id",flat=True)),{"550","560"})
        self.assertEqual(set(SourceRecord.objects.filter(object_type="tiktok-video").values_list(
            "external_id",flat=True)),{"101"})

    def test_new_profile_link_cannot_reuse_previous_link_evidence(self):
        job = self.partial()
        old = ArtistProfileLink.objects.get()
        old.verification_status = "unverified"
        old.save()
        replacement = ArtistProfileLink.objects.create(artist=self.artist, platform=old.platform,
            url=old.url+"?new=1", verification_status="verified")
        job.cursor_json["profile_link_id"] = str(replacement.pk)
        job.save()
        self.assertEqual(self.run_batch()["succeeded"], 1)
        self.assertEqual([kw["video"] for path,kw in self.calls if path=="/videos/details"],list("aabc"))

    def test_utc_rollover_resumes_pending_without_redating_old_page(self):
        now = timezone.now().replace(hour=23,minute=59)
        with patch("django.utils.timezone.now",return_value=now):
            self.partial()
        with patch("django.utils.timezone.now",return_value=now+timedelta(minutes=2)):
            self.assertEqual(self.run_batch()["succeeded"], 1)
        self.assertEqual(SourceRecord.objects.filter(object_type="channels-videos",external_id="channel:1").count(),1)
        self.assertEqual([kw["video"] for path,kw in self.calls if path=="/videos/details"],list("abc"))

    def test_same_day_deduplicated_page_survives_a_new_logical_window(self):
        def pages(path, **params):
            if path == "/channels/videos" and params.get("cursor"):
                return {"videos":[{"id":"c"}, {"id":"d"}]}
            return self.fetch(path, **params)

        yesterday = timezone.now() - timedelta(days=1)
        with patch("django.utils.timezone.now", return_value=yesterday):
            self.partial()
        # Today's page 2 belongs to a job that started yesterday. A fresh
        # discovery today reuses that identical source before another stop.
        with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="2"):
            self.assertEqual(self.run_batch(pages)["failed"], 1)
        with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="3"):
            self.assertEqual(self.run_batch(pages, force=True)["failed"], 1)
        self.assertEqual(self.run_batch(pages)["succeeded"], 1)
        self.assertEqual(SourceRecord.objects.filter(object_type="channels-videos", external_id="channel:2").count(), 1)
        self.assertEqual(MetricObservation.objects.count(), 5)

    def test_preview_does_not_touch_database_or_provider(self):
        with self.assertNumQueries(1), patch("provenance.collectors.runner.collect", side_effect=AssertionError):
            out = StringIO()
            call_command("sync_artist_platforms", stdout=out)
            self.assertFalse(json.loads(out.getvalue())["apply"])
        self.assertFalse(SyncRun.objects.exists())

    def test_schema_failure_is_distinct_from_capped_or_denied_coverage(self):
        def malformed(path, **params):
            if path == "/channels/videos":
                return {"videos":None}
            return self.fetch(path,**params)
        self.assertEqual(self.run_batch(malformed)["failed"],1)
        self.assertEqual(SyncRun.objects.get().counts_json["outcome"],"invalid_schema")

    def test_lost_claim_between_rounds_does_not_lose_summary_or_start_more_work(self):
        def replace(event):
            if event["event"] == "job_finished":
                SyncJob.objects.update(lease_token=uuid4(), lease_until=timezone.now()+timedelta(minutes=1))
        with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"):
            result = self.run_batch(social_rounds=3,progress=replace)
        self.assertEqual((result["failed"],result["skipped"],result.get("resumed_batches",0)), (1,0,0))

    def test_only_one_profile_attempt_when_whole_allowance_spent(self):
        self.social("instagram", "https://www.instagram.com/collector/")
        def client(platform,budget):
            def fetch(path, **params):
                budget.take()
                return self.fetch(path, **params)
            return fetch
        with patch("provenance.collectors.providers.omkar_client", side_effect=client):
            result = runner.run_due(request_limit=2, social_rounds=3)
        self.assertEqual(result["requests"],2)
        self.assertTrue(result["request_limit_reached"])
        self.assertEqual(SyncRun.objects.count(),1)

    def test_retry_after_too_long_for_remaining_budget_is_deferred(self):
        def client(platform,budget):
            http = JsonClient("https://example.invalid",budget=budget,provider_errors=True)
            def busy(*args, **kwargs):
                raise HTTPError("",503,"",{"Retry-After":"4"},BytesIO(b'{"error_code":"provider_upstream_error"}'))
            http.opener.open = busy
            return http.get
        with patch("provenance.collectors.providers.omkar_client", side_effect=client), patch("time.sleep") as sleep:
            result = runner.run_due(job_time_limit=2,social_rounds=3)
        sleep.assert_not_called()
        self.assertEqual((result["failed"],result["requests"]), (1,1))
        self.assertTrue(CollectionBudget.objects.filter(provider="youtube",resume_at__gt=timezone.now()).exists())
        self.assertEqual(SyncRun.objects.get().error_summary,"provider_upstream_error")

    def test_deferred_http_page_does_not_add_blind_retry_or_sleep(self):
        from provenance.collectors.providers import pages
        client = JsonClient("https://example.invalid", budget=Budget(6))
        with patch.object(client.opener,"open",side_effect=HTTPError("",503,"",{"Retry-After":"90"},BytesIO())), \
                patch("time.sleep") as sleep, self.assertRaisesRegex(CollectionError,"http_503"):
            list(pages(lambda **params:client.get("/users/posts",**params),"posts"))
        sleep.assert_not_called()
        self.assertEqual(client.budget.used,1)

    def test_old_checkpoint_and_facts_are_reused_without_fresh_revisions(self):
        job = self.partial()
        state = job.cursor_json["continuation"]
        state.pop("owner", None)
        state.pop("checksum", None)
        for branch in state["branches"].values():
            branch.pop("source_id", None)
        job.save()
        old = SyncRun.objects.get()
        old.counts_json.pop("profile_binding", None)
        old.save()
        with transaction.atomic():
            self.assertEqual(self.run_batch()["succeeded"],1)
            self.assertEqual(SourceRecord.objects.filter(object_type="channel-details").count(),1)
            transaction.set_rollback(True)
        with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"):
            self.assertEqual(self.run_batch(social_rounds=4)["succeeded"], 1)
        self.assertEqual(SourceRecord.objects.filter(object_type="channel-details").count(), 1)

    def test_replaced_locator_blocks_ambiguous_continuation(self):
        self.partial()
        def switched(path, **kwargs):
            if path == "/channels/details":
                return {"channel":{"id":"different"}}
            return self.fetch(path,**kwargs)
        self.assertEqual(self.run_batch(switched)["failed"],1)
        self.assertEqual(SyncRun.objects.latest("created_at").error_summary,"checkpoint_evidence_mismatch")

    def test_future_retry_and_throttle_remain_failed_without_second_receipt(self):
        for waiting in ("future","throttled"):
            with transaction.atomic():
                def defer(event):
                    if event["event"] == "job_finished":
                        future = timezone.now()+timedelta(minutes=3)
                        if waiting == "future":
                            SyncJob.objects.update(next_run_at=future)
                        else:
                            CollectionBudget.objects.create(provider="youtube", resume_at=future)
                with patch.dict(os.environ, ARTIST_SYNC_BATCH_ITEMS="1"):
                    result = self.run_batch(social_rounds=3,progress=defer)
                self.assertEqual((result["failed"],result["skipped"]), (1,0))
                self.assertEqual(SyncRun.objects.count(),1)
                transaction.set_rollback(True)

    def test_unauthorized_response_is_not_retried_and_errors_are_sanitized(self):
        self.failure = "http_403"
        result = self.run_batch(social_rounds=3)
        self.assertEqual(result["failed"],1)
        receipt = SyncRun.objects.get()
        self.assertEqual(receipt.counts_json["endpoint_errors"], {"video-details":{"http_403":1}})
        self.assertEqual(receipt.counts_json["outcome"],"authentication")
        self.assertTrue(SyncJob.objects.get().cursor_json["blocked"])

    def test_unresolved_social_job_does_not_reschedule_completed_streaming(self):
        service = self.service
        ArtistProfileLink.objects.create(artist=self.artist,platform=service,
            url="https://open.spotify.com/artist/"+"a"*22, verification_status="verified")
        call_command("configure_artist_sync",apply=True,stdout=StringIO())
        calls = []
        def collected(platform,*args,**kwargs):
            calls.append(platform)
            if platform=="youtube":
                raise CollectionError("provider_upstream_error")
            yield Collected("artist-details","artist","a",{"id":"a"})
        from provenance.collectors.providers import Collected
        with patch.object(runner,"collect",side_effect=collected):
            first = runner.run_due(social_rounds=3)
            self.assertEqual((first["succeeded"], first["failed"]), (1,1))
            self.assertEqual(runner.run_due()["failed"],1)
        self.assertEqual(calls,["spotify","youtube","youtube"])
