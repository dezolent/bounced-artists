"""Opt-in repeatable benchmark. Run as a Django test, never against a live DB."""
from collections import Counter
from datetime import timedelta
from math import ceil
from statistics import median
from time import perf_counter

from django.conf import settings
from django.db import connection
from django.test import TestCase

from analytics.models import MetricObservation
from artists.models import ArtistResourceGrant
from catalog.models import Recording, RecordingArtist, Release, ReleaseTrack, ReleaseAsset, Asset
from portal.tests import test_dashboard
from provenance.models import SourceRecord


class OverviewBenchmark(TestCase):
    setUp = test_dashboard.DashboardTests.setUp
    observation = test_dashboard.DashboardTests.observation

    def fixture(self):
        release = Release.objects.create(organization=self.org, title="Fixture")
        asset = Asset.objects.create(organization=self.org, mime_type="image/jpeg", source_url="https://example.org/a.jpg")
        ArtistResourceGrant.objects.create(artist=self.artist, release=release)
        ArtistResourceGrant.objects.create(artist=self.artist, asset=asset)
        ReleaseAsset.objects.create(release=release, asset=asset, purpose="cover")
        for i in range(32):
            song = Recording.objects.create(organization=self.org, title=f"Song {i}")
            ArtistResourceGrant.objects.create(artist=self.artist, recording=song)
            RecordingArtist.objects.create(recording=song, artist=self.artist)
            ReleaseTrack.objects.create(recording=song, release=release, track_number=i+1)
        self.observation(artist=self.other, revision=2)
        self.observation(code="plays")
        self.observation(external="missing", value=None)
        sources, values = [], []
        templates = [self.observation(kind="artist", external="profile", code="followers")]
        templates += [self.observation(external=f"video{i}", platform="youtube", kind="video",
                                      code="view_count") for i in range(160)]
        for template in templates:
            source = template.source_record
            for day in range(1, 36):
                at = self.now - timedelta(days=day)
                row = SourceRecord(organization=self.org, service_id=source.service_id, sync_run_id=source.sync_run_id,
                    collector="omkar", collection_method="scraper", object_type=source.object_type,
                    external_id=source.external_id, payload_hash="a"*64, payload_json={"id":source.external_id}, observed_at=at)
                sources.append(row)
                for revision in (1, 2):
                    values.append(MetricObservation(series_id=template.series_id, period_start=at.replace(hour=0),
                        period_end=at.replace(hour=0)+timedelta(days=1), observed_at=at, source_record=row,
                        revision=revision, value=100-day+revision))
        SourceRecord.objects.bulk_create(sources)
        MetricObservation.objects.bulk_create(values)
        with connection.cursor() as cursor:
            for table in ("analytics_metricobservation", "provenance_sourcerecord", "analytics_metricseries"):
                cursor.execute(f"ANALYZE {table}")
        print("sources", SourceRecord.objects.count(), "observations", MetricObservation.objects.count())

    def test_measure(self):
        self.fixture()
        self.client.force_login(self.user)
        if getattr(settings, "DASHBOARD_SNAPSHOTS", False):
            from analytics.snapshots import rebuild, read
            rebuild(self.artist)
            start = perf_counter()
            self.assertIsNotNone(read(self.user, self.artist))
            print("cold ms", round((perf_counter()-start)*1000, 2))
            self.measure(lambda: read(self.user, self.artist), "snapshot")
        self.measure(lambda: self.client.get("/app/", {"artist": self.artist.pk}).content, "overview")

    def measure(self, fn, label):
        fn()
        wall, db, counts = [], [], []
        def timer(execute, sql, params, many, context):
            start = perf_counter()
            result = execute(sql, params, many, context)
            queries.append((perf_counter()-start, sql, params))
            return result
        for _ in range(20):
            queries = []
            start = perf_counter()
            with connection.execute_wrapper(timer):
                self.assertTrue(fn())
            wall.append((perf_counter()-start)*1000)
            db.append(sum(q[0] for q in queries)*1000)
            counts.append(len(queries))
        print(label, "wall median/p95 ms", round(median(wall),2), round(sorted(wall)[ceil(len(wall)*.95)-1],2),
              "SQL median ms", round(median(db),2), "queries", median(counts), "repeated shapes",
              sum(n-1 for n in Counter(q[1] for q in queries).values()))
        with connection.cursor() as cursor:
            for _, sql, params in sorted(queries, key=lambda q:-q[0])[:4]:
                if not sql.startswith("SELECT"):
                    continue
                cursor.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "+sql, params)
                plan = cursor.fetchone()[0][0]
                node = plan["Plan"]
                print(sql.split(' FROM ')[1].split()[0], node["Node Type"], "rows", node["Actual Rows"],
                      "blocks", node["Shared Hit Blocks"], "execution ms", plan["Execution Time"])
