"""Exercise process boundaries on the Django-managed loopback test DB only."""
import os
import subprocess
import sys
from unittest.mock import patch

from django.db import connection, transaction
from django.test import TransactionTestCase

from analytics.models import MetricObservation
from artists.models import Organization
from provenance.collectors import runner
from provenance.collectors.checkpoints import Progress
from provenance.models import SourceRecord, SyncJob, SyncRun
from . import test_batches


CHILD = """
import sys, django
from django.conf import settings
db = settings.DATABASES["default"]
if sys.argv[1] != "test_" + db["NAME"] or db["HOST"] not in {"localhost","127.0.0.1","::1"}:
    raise RuntimeError("Requires isolated Django loopback test database")
db["NAME"] = sys.argv[1]
django.setup()
from provenance.tests.test_process_resume import simulate
simulate(sys.argv[2])
"""


def simulate(stop):
    original_save, original_persist = Progress.save, runner.persist
    fetched = []

    def save(progress):
        if stop == "inside_page" and progress.page_to_save:
            raise SystemExit(73)
        original_save(progress)
        if stop == "after_save" and progress.state["processed"] == 10:
            raise SystemExit(73)

    def persist(run, row, observed_at):
        result = original_persist(run, row, observed_at)
        if stop == "before_save" and row.endpoint == "video-details" and row.external_id == "2":
            raise SystemExit(73)
        return result

    def client(platform, budget):
        def fetch(path, **params):
            budget.take()
            if path == "/channels/details":
                return {"channel":{"id":"channel"}}
            if path == "/channels/videos":
                if stop in {"after_save", "finish"}:
                    raise AssertionError("Refetched a committed discovery page")
                return {"videos":[{"id":str(i)} for i in range(12)]}
            if path == "/videos/details":
                fetched.append(int(params["video"]))
                return {"video":{"id":params["video"], "view_count":9}}
            return {"shorts":[], "videos":[], "playlists":[]}
        return fetch

    with patch.object(Progress, "save", save), patch.object(runner, "persist", persist), \
            patch("provenance.collectors.providers.omkar_client", side_effect=client):
        try:
            result = runner.run_due()
        finally:
            if stop == "after_save":
                assert fetched == list(range(3,10)), fetched
        assert result["succeeded"] == 1
        assert fetched == (list(range(10,12)) if stop == "finish" else list(range(12)))


class ProcessResumeTests(TransactionTestCase):
    social = test_batches.BatchTests.social

    def setUp(self):
        Organization.objects.get_or_create(slug="bounced-studio", defaults={"name":"Bounced Studio"})
        test_batches.BatchTests.setUp(self)

    @staticmethod
    def facts():
        return (sorted(SourceRecord.objects.values_list("object_type", "external_id", "payload_hash")),
                sorted(MetricObservation.objects.values_list("source_record__external_id",
                    "series__metric_definition__code", "value", "revision")))

    def test_control_matches_committed_process_restarts(self):
        with transaction.atomic():
            simulate("control")
            control = self.facts()
            transaction.set_rollback(True)
        self.assertEqual(len(control[1]), 12)

        def child(stage):
            result = subprocess.run([sys.executable, "-c", CHILD, connection.settings_dict["NAME"], stage],
                env={"DJANGO_SETTINGS_MODULE":"config.settings.test", "PYTHONDONTWRITEBYTECODE":"1"},
                capture_output=True, text=True, timeout=45)
            self.assertEqual(result.returncode, 0 if stage == "finish" else 73, result.stderr[-750:])

        child("inside_page")
        self.assertFalse(SourceRecord.objects.filter(object_type="channels-videos").exists())
        child("before_save")
        self.assertEqual(MetricObservation.objects.count(), 3)
        self.assertEqual(SourceRecord.objects.filter(object_type="channels-videos").count(), 1)
        child("after_save")
        pending = SyncJob.objects.get().cursor_json["continuation"]["branches"]["channels-videos:channel"]["pending"]
        self.assertEqual(pending, {"10":"10","11":"11"})
        child("finish")
        self.assertEqual(SyncRun.objects.filter(status="failed",error_summary="interrupted").count(),3)
        self.assertEqual(SyncRun.objects.get(status="succeeded").counts_json["requests"],6)
        self.assertNotIn("continuation", SyncJob.objects.get().cursor_json)
        self.assertEqual(self.facts(), control)
        print("Restart proof: 3 interruptions, 3 unsaved details reused, 2 pending at last restart, 12 unique facts")
