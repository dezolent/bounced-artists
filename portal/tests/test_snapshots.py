from datetime import timedelta
from io import StringIO
import json
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from redis import ConnectionError

from analytics import snapshots
from analytics.models import DashboardSnapshot, MetricObservation
from artists.models import ArtistMembership, ArtistResourceGrant
from catalog.models import Recording
from . import test_dashboard


@override_settings(DASHBOARD_SNAPSHOTS=True, DASHBOARD_CACHE_URL="")
class SnapshotTests(TestCase):
    setUp = test_dashboard.DashboardTests.setUp
    observation = test_dashboard.DashboardTests.observation

    @override_settings(DEBUG=False)
    def test_cron_needs_no_web_static_manifest(self):
        self.observation()
        with patch("catalog.brand_library.static", side_effect=ValueError("missing manifest")):
            self.assertEqual(snapshots.refresh_pending(), 0)
        self.assertEqual(DashboardSnapshot.objects.filter(dirty=False).count(), 3)
        data, _ = snapshots.presentation(self.user, self.artist, False)
        self.assertTrue(data["has_data"])
        self.assertTrue(data["platforms"][0]["logo_url"])

    def test_refresh_failure_is_sanitized_and_other_scopes_still_publish(self):
        original = snapshots.project

        def fail_one(artist):
            if artist == self.artist:
                raise ValueError("private input")
            return original(artist)

        with patch.object(snapshots, "project", fail_one), self.assertLogs("analytics.snapshots") as logs:
            self.assertEqual(snapshots.refresh_pending(), 1)
        self.assertIn("ValueError", logs.output[0])
        self.assertNotIn("private input", logs.output[0])
        self.assertEqual(DashboardSnapshot.objects.filter(dirty=False).count(), 2)

    def test_repeated_predeploy_preserves_published_dashboards(self):
        def seed():
            call_command("seed_artists", stdout=StringIO())
            call_command("seed_references", stdout=StringIO())
            call_command("verify_official_artist_links", apply=True, stdout=StringIO())

        seed()
        self.observation()
        call_command("rebuild_dashboards", apply=True, compare=True, stdout=StringIO())
        published = dict(DashboardSnapshot.objects.values_list("scope", "published_at"))
        self.assertEqual(len(published), 4)
        seed()  # Web runs this again when enabling the read switch.
        self.assertFalse(DashboardSnapshot.objects.filter(revoked=True).exists())
        self.assertFalse(DashboardSnapshot.objects.filter(dirty=True).exists())
        self.assertEqual(dict(DashboardSnapshot.objects.values_list("scope", "published_at")), published)
        for user, path in ((self.user, "/app/"), (self.staff, "/app/?metrics_scope=all")):
            self.client.force_login(user)
            response = self.client.get(path)
            self.assertNotContains(response, "Preparing dashboard")
            self.assertTrue(response.context["dashboard"]["has_data"])

    def test_rebuild_and_compare_recovers_revoked_dashboards(self):
        self.observation()
        call_command("rebuild_dashboards", apply=True, stdout=StringIO())
        self.artist.name = "Edited name"
        self.artist.save(update_fields=["name"])
        self.assertIsNone(snapshots.read(self.user, self.artist))
        self.assertIsNone(snapshots.read(self.staff, None))

        output = StringIO()
        call_command("rebuild_dashboards", apply=True, compare=True, stdout=output)
        self.assertEqual(output.getvalue().count("published equal"), 3)
        self.assertTrue(snapshots.read(self.user, self.artist)["has_data"])
        self.assertTrue(snapshots.read(self.staff, None)["has_data"])

    def test_miss_coalesces_and_read_cost_is_bounded(self):
        self.client.force_login(self.user)
        with patch("analytics.snapshots.project", side_effect=AssertionError):
            for _ in range(2):
                self.assertContains(self.client.get("/app/"), "Preparing dashboard")
        self.assertEqual(DashboardSnapshot.objects.count(), 1)
        counts = []
        for size in (1, 32):
            for i in range(size):
                self.observation(external=str(size), when=self.now-timedelta(days=i))
            snapshots.rebuild(self.artist)
            with CaptureQueriesContext(connection) as captured:
                response = self.client.get("/app/?metrics_scope=all")
            self.assertFalse(response.context["dashboard"]["portfolio"])
            counts.append(len(captured))
            self.assertLessEqual(len(captured), 22)
            for query in captured:
                self.assertNotRegex(query["sql"], r"analytics_metricobservation|provenance_sourcerecord")
        self.assertEqual(*counts)

    def test_portfolio_parity_and_presentation(self):
        self.observation()
        self.observation(artist=self.other, value=222, revision=2)
        self.observation(kind="artist", external="p", code="followers", value=0)
        self.observation(kind="artist", external="p", code="followers", when=self.now-timedelta(days=2))
        self.observation(kind="artist", external="q", code="followers", artist=self.other)
        call_command("rebuild_dashboards", stdout=StringIO())
        self.assertFalse(DashboardSnapshot.objects.exists())
        call_command("rebuild_dashboards", apply=True, compare=True, stdout=StringIO())
        data, _ = snapshots.presentation(self.staff, self.artist, True)
        reference = test_dashboard.DashboardTests.summary(self, user=self.staff, portfolio=True)
        self.assertEqual(data["headline_cards"], reference["headline_cards"])
        self.assertEqual(data["headline"]["plays"]["value"], 222)
        self.assertEqual(len(data["platforms"][0]["history"]), 1)
        self.assertIn(str(self.artist.pk), data["platforms"][0]["insights_url"])
        self.assertNotRegex(json.dumps(DashboardSnapshot.objects.get(scope=snapshots.scope(None)).payload),
                            r'url|/app/|payload_json')
        with self.assertRaises(PermissionDenied):
            snapshots.read(self.user, None)

    @override_settings(DASHBOARD_CACHE_URL="redis://invalid")
    def test_revocation_beats_cache_and_outage(self):
        self.observation()
        grant = ArtistResourceGrant.objects.create(artist=self.artist, recording=Recording.objects.create(
            organization=self.org, title="Granted"))
        snapshots.rebuild(self.artist)
        with patch("analytics.snapshots.cache") as cache:
            client = cache.return_value
            client.get.side_effect = ConnectionError()
            self.assertTrue(snapshots.read(self.user, self.artist)["has_data"])
            client.get.side_effect = None
            client.get.return_value = None
            snapshots.read(self.user, self.artist)
            client.get.return_value = client.setex.call_args.args[-1]
            self.assertTrue(snapshots.read(self.user, self.artist)["has_data"])
            client.get.reset_mock()
            grant.delete()
            self.assertIsNone(snapshots.read(self.user, self.artist))
            ArtistMembership.objects.filter(user=self.user).delete()
            with self.assertRaises(PermissionDenied):
                snapshots.read(self.user, self.artist)
            client.get.assert_not_called()

    def test_failed_build_correction_and_fencing(self):
        row = self.observation()
        snapshots.rebuild(self.artist)
        with transaction.atomic():
            MetricObservation.objects.filter(pk=row.pk).update(quality_status="rejected")
            transaction.set_rollback(True)
        self.assertFalse(DashboardSnapshot.objects.get().dirty)
        with patch("analytics.snapshots.project", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            snapshots.rebuild(self.artist)
        self.assertTrue(snapshots.read(self.user, self.artist)["has_data"])
        original = snapshots.project
        def race(artist):
            result = original(artist)
            MetricObservation.objects.filter(pk=row.pk).update(quality_status="rejected")
            return result
        with patch("analytics.snapshots.project", side_effect=race):
            self.assertFalse(snapshots.rebuild(self.artist))
        self.assertIsNone(snapshots.read(self.user, self.artist))
        snapshots.refresh_pending()
        self.assertFalse(snapshots.read(self.user, self.artist)["has_data"])
