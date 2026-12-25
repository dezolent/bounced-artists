"""December incident replay. Only the provider and clocks are synthetic."""
from datetime import timedelta
from io import StringIO
import json
import os
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import TestCase
from django.utils import timezone

from analytics.models import DashboardSnapshot, MetricObservation
from artists.models import Artist, ArtistProfileLink, Service
from provenance.collectors.http import CollectionError
from provenance.models import SourceRecord, SyncJob, SyncRun


@patch.dict(os.environ, ARTIST_SYNC_MODE="cron", ARTIST_SCRAPER_MODE="self_hosted",
            ARTIST_SYNC_BATCH_ITEMS="750", ARTIST_SYNC_BATCH_PAGES="50",
            ARTIST_SYNC_CATALOG_ENRICHMENT="0")
class IncidentReplay(TestCase):
    def setUp(self):
        call_command("seed_artists", stdout=StringIO())
        artist = Artist.objects.get(bootstrap_key="dezolent")
        self.origins = {}
        for slug, url in (("youtube", "https://www.youtube.com/@collector"),
                          ("instagram", "https://www.instagram.com/collector/"),
                          ("tiktok", "https://www.tiktok.com/@collector")):
            self.origins[f"ARTIST_SCRAPER_{slug.upper()}_URL"] = "http://127.0.0.1:19991"
            service = Service.objects.create(slug=slug, name=slug)
            ArtistProfileLink.objects.create(artist=artist, platform=service, url=url, verification_status="verified")
        self.elapsed = self.posts = self.attempts = 0
        self.details = []
        self.pages = []
        self.base = timezone.now().replace(hour=9, minute=0, second=0, microsecond=0)

    def provider(self, platform, budget):
        profile = dict(id="42", username="collector", is_private=False)
        def fetch(path, **params):
            budget.take()
            self.attempts += 1
            if path == "/users/profile":
                return profile
            if platform == "youtube":
                if path == "/channels/details":
                    return {"channel":{"id":"ch"}}
                if path == "/channels/videos":
                    return {"videos":[{"id":str(i)} for i in range(55)]}
                if path == "/videos/details":
                    self.elapsed += 6
                    self.details.append(params["video"])
                    return {"video":{"id":params["video"],"view_count":10}}
                return {"shorts":[], "videos":[], "playlists":[]}
            if platform == "instagram":
                if path == "/users/posts":
                    self.posts += 1
                    if self.persistent or self.posts == 1:
                        raise CollectionError("provider_upstream_error")
                    return {"posts":[{"id":"90","code":"90"}]}
                if path == "/users/reels":
                    return {"reels":[{"id":str(i),"code":str(i)} for i in range(12)],
                            "has_more":True, "next_cursor":None}
                if path == "/posts/details":
                    return {"id":params["post"],"code":params["post"],"stats":{"like_count":1}}
            if platform == "tiktok":
                if path == "/users/videos":
                    self.elapsed += 2
                    i = int(params.get("cursor","1"))
                    self.pages.append(i)
                    return {"videos":[{"id":str(i),"author":profile,"is_private":False}],
                            "next_cursor":str(i+1) if i < 55 else None}
                if path == "/videos/details":
                    return {"id":params["video"],"author":profile,"is_private":False,"stats":{"play_count":1}}
                if path == "/users/playlists":
                    return {"playlists":[]}
            raise AssertionError(path)
        return fetch

    def replay(self, rounds, persistent, complete, observations):
        self.persistent = persistent
        output = StringIO()
        with patch.dict(os.environ, self.origins), patch("provenance.collectors.providers.omkar_client", side_effect=self.provider), \
                patch("time.monotonic", side_effect=lambda:self.elapsed), \
                patch("django.utils.timezone.now", side_effect=lambda:self.base+timedelta(seconds=self.elapsed)):
            call_command("configure_artist_sync", apply=True, stdout=StringIO())
            try:
                call_command("sync_artist_platforms", apply=True, stdout=output,
                             **({"social_rounds": rounds} if rounds != 1 else {}))
                exit_code = 0
            except CommandError:
                exit_code = 1
        summary = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(summary["event"], "sync_finished")
        self.assertEqual((summary["succeeded"], summary["failed"], summary["skipped"]), (complete, 3-complete, 0))
        self.assertEqual(exit_code, int(complete < 3))
        self.assertEqual(summary["requests"], self.attempts)
        self.assertEqual(summary["snapshots"], SourceRecord.objects.count())
        self.assertEqual(summary.get("resumed_batches", 0), 0 if rounds == 1 else 3)
        self.assertEqual(summary["snapshot_failures"], 0)
        self.assertEqual(summary["snapshot_refreshes"], 4)
        self.assertEqual(DashboardSnapshot.objects.filter(dirty=False, revoked=False, published_at__isnull=False).count(), 4)
        self.assertEqual(MetricObservation.objects.count(), observations)
        self.assertFalse(MetricObservation.objects.exclude(revision=1).exists())
        self.assertEqual(SyncRun.objects.filter(status="failed").count(), 3+int(persistent and rounds > 1))
        self.assertEqual(self.pages, list(range(1,51 if rounds == 1 else 56)))
        if rounds == 1:
            yt = SyncJob.objects.get(connection__service__slug="youtube")
            pending = yt.cursor_json["continuation"]["branches"]["channels-videos:ch"]["pending"]
            self.assertEqual(list(pending.values()), [str(i) for i in range(49,55)])
        else:
            self.assertEqual(self.details, [str(i) for i in range(50)]+[str(i) for i in range(49,55)])
        ig = SyncRun.objects.filter(sync_job__connection__service__slug="instagram").latest("started_at")
        self.assertEqual(ig.counts_json["provider_limits"]["users-reels"]["returned"], 12)
        self.assertEqual(ig.error_summary, "provider_upstream_error" if rounds == 1 or persistent else "")
        print(f"Social replay passes={rounds} persistent={persistent} requests={self.attempts} "
              f"sources={summary['snapshots']} observations={observations} completed={complete}/3 "
              f"repeated_details={len(self.details)-len(set(self.details))} scopes=4 exit={exit_code}")
        yt_first = SyncRun.objects.get(error_summary="job_time_limit")
        self.assertEqual(yt_first.counts_json["fetch_seconds"], 300)
        self.assertEqual(yt_first.counts_json["pending_items"], 6)

    def test_one_pass(self):
        self.replay(1, False, 0, 111)

    def test_recovered(self):
        self.replay(3, False, 3, 123)

    def test_unavailable(self):
        self.replay(3, True, 2, 122)
