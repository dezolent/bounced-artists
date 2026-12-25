"""No external requests. Use synthetic credentials and real PostgreSQL jobs."""
from datetime import timedelta
from io import StringIO
import json
import os
from pathlib import Path
import socket
import tomllib
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command, CommandError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from deploy.scrapers import contract
from provenance.collectors import runner
from provenance.collectors.backends import credential, scraper_backend, topology
from provenance.collectors.http import Budget, CollectionError
from provenance.collectors.private import PrivateClient
from provenance.models import SourceRecord, SyncJob, SyncRun
from . import test_batches

REMOTE = dict(ARTIST_SCRAPER_MODE="self_hosted",ARTIST_REMOTE_SCRAPERS="youtube",
              ARTIST_SCRAPER_YOUTUBE_URL="http://scraper-youtube.railway.internal:8080",
              ARTIST_SCRAPER_YOUTUBE_REVISION="a"*40,ARTIST_SCRAPER_YOUTUBE_TOKEN="t"*40)


@patch.dict(os.environ,REMOTE)
class BoundaryTests(SimpleTestCase):
    def test_names_pins_origins_and_tokens(self):
        self.assertEqual(topology()[0],{"youtube"})
        with patch.dict(os.environ,ARTIST_REMOTE_SCRAPERS="apple-music"):
            self.assertEqual(topology()[0],{"apple-music"})
        for bad in ("apple_music","youtube,youtube","unknown","youtube,","*"):
            with patch.dict(os.environ,ARTIST_REMOTE_SCRAPERS=bad), self.assertRaises(CollectionError):
                topology()
        for url in ("https://example.org","http://youtube.railway.internal:8080",
                    "http://127.0.0.1:8080",REMOTE["ARTIST_SCRAPER_YOUTUBE_URL"]+"/path",
                    "http://secret@scraper-youtube.railway.internal:8080"):
            with patch.dict(os.environ,ARTIST_SCRAPER_YOUTUBE_URL=url), self.assertRaises(CollectionError):
                scraper_backend("youtube")
        with patch.dict(os.environ,ARTIST_SCRAPER_TIKTOK_TOKEN="t"*40),self.assertRaises(CollectionError):
            credential("youtube")
        for name in contract.PLATFORMS:
            config = tomllib.loads(Path(f"deploy/scrapers/railway/{name}.toml").read_text())
            manifest = json.loads(Path("deploy/scrapers/sources.json").read_text())
            key = name.replace("-","_")
            self.assertEqual(config["variables"]["SCRAPER_PROVIDER"], key)
            self.assertEqual(config["coordinator"]["ARTIST_SCRAPER_"+key.upper()+"_REVISION"],
                             next(row["revision"] for row in manifest if row["platform"] == key))
            self.assertEqual(config["deploy"]["healthcheckPath"],"/health")
            self.assertIn("/deploy/scrapers/contract.py",config["build"]["watchPatterns"])

    def test_unknown_routes_and_parameters_are_rejected(self):
        for path, query in (("/admin","user=a"),("/users/posts","user=a&user=b"),("/users/posts","user=a&url=http://private"),
                            ("/users/posts","user=a&cursor=https://example.org"),("/users/posts","user=bad%0a")):
            self.assertFalse(contract.valid_query("instagram",path,query))
        self.assertFalse(contract.valid_query("youtube","/channels/details","channel=https://evil.example"))
        self.assertTrue(contract.valid_query("youtube","/channels/details","channel=https://www.youtube.com/@collector"))

    def response(self, origin, target, headers, timeout, limit):
        self.assertEqual(origin,REMOTE["ARTIST_SCRAPER_YOUTUBE_URL"])
        self.assertLessEqual(timeout,3)
        self.assertNotIn("Bearer", target)
        self.assertNotIn("API-Key",headers)
        info={"revision":"a"*40,"build":"b"*40,"contract":"1","platform":"youtube"}
        body = dict(info,status="ok") if target=="/ready" else {"video":{"id":"PRIVATE_FIXTURE_BODY"}}
        reply = {"X-Bounced-"+key:value for key,value in info.items()}
        reply["X-Request-ID"] = headers["X-Request-ID"]
        reply.update(self.override)
        return self.status,reply,json.dumps(body).encode()

    def test_validates_every_response_and_redacts_traces(self):
        self.override,self.status={},200
        budget = Budget(30,seconds=3)
        budget.job_id,budget.run_id,budget.attempt=str(uuid4()),str(uuid4()),2
        output=StringIO()
        with patch("provenance.collectors.private.exchange",side_effect=self.response),patch("sys.stdout",output):
            for field, value, code in (("platform","tiktok","service_wrong_provider"),("contract","2","service_contract_mismatch"),
                    ("revision","c"*40,"service_wrong_revision"),("build","c"*40,"service_build_changed"),
                    ("request_id","wrong","service_trace_mismatch"),("status",401,"service_unauthorized"),
                    ("status",302,"invalid_service_response")):
                client=PrivateClient("youtube",budget)
                self.override,self.status={},200
                client.get("/ready")
                client.get("/videos/details",video="PRIVATE_FIXTURE_BODY")
                if field=="status":
                    self.status=value
                else:
                    self.override={"X-Request-ID" if field=="request_id" else "X-Bounced-"+field:value}
                with self.assertRaisesRegex(CollectionError,code):
                    client.get("/videos/details",video="PRIVATE_FIXTURE_BODY")
        lines=[json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(set(e["request_id"] for e in lines)),21)
        self.assertEqual(len(budget.service_stats["failures"]),5)
        self.assertTrue(all(e["job_id"]==budget.job_id and e["attempt"]==2 and e["upstream_status"] is None for e in lines))
        for value in ("PRIVATE_FIXTURE_BODY","t"*40,"Bearer","railway.internal","?video"):
            self.assertNotIn(value,output.getvalue()+str(budget.service_stats))

    def test_verified_upstream_login_is_distinct_from_service_auth(self):
        self.override,self.status={"X-Bounced-Upstream-Status":"401"},401
        def denied(*args):
            status,headers,_=self.response(*args)
            return status,headers,b'{"error_code":"provider_login_required"}'
        budget=Budget(2,seconds=2)
        with patch("provenance.collectors.private.exchange",side_effect=denied),self.assertRaisesRegex(CollectionError,"provider_login_required"):
            PrivateClient("youtube",budget,log=False).get("/videos/details",video="a")
        self.assertEqual(budget.service_stats["failures"][0]["upstream_status"],401)

    def test_dns_connection_timeout_and_proxy_isolation(self):
        for error, code in [(socket.gaierror(),"service_dns"),(ConnectionRefusedError(),"service_connection"),
                            (TimeoutError(),"service_timeout")]:
            with patch.dict(os.environ,HTTP_PROXY="http://unwanted.example"),patch(
                    "http.client.HTTPConnection.connect",side_effect=error) as open_connection:
                budget=Budget(5,seconds=.5)
                with self.assertRaisesRegex(CollectionError,code):
                    PrivateClient("youtube",budget,log=False).get("/ready")
                self.assertEqual((budget.used,open_connection.call_count),(1,1))

    def test_health_only_filter_and_safe_json(self):
        self.override,self.status={},200
        with patch("provenance.collectors.private.exchange",side_effect=self.response) as fetch:
            output=StringIO()
            call_command("check_scraper_backends",provider="youtube",stdout=output)
            fetch.assert_not_called()
            output=StringIO()
            call_command("check_scraper_backends",provider="youtube",probe=True,stdout=output)
            self.assertEqual(fetch.call_args.args[1],"/ready")
            self.assertEqual(json.loads(output.getvalue())["backends"][0]["status"],"ready")
            self.assertNotIn("railway.internal",output.getvalue())


@patch.dict(os.environ, REMOTE)
class IsolationTests(TestCase):
    setUp = test_batches.BatchTests.setUp
    social = test_batches.BatchTests.social
    fetch = test_batches.BatchTests.fetch

    def test_open_checkpoint_and_same_day_switch_refused_even_when_forced(self):
        with patch("provenance.collectors.providers.omkar_client",return_value=self.fetch):
            with patch.dict(os.environ,ARTIST_SYNC_BATCH_ITEMS="1"):
                self.assertEqual(runner.run_due()["failed"],1)
            cursor = SyncJob.objects.get().cursor_json
            original = SourceRecord.objects.count()
            for change in (dict(ARTIST_SCRAPER_YOUTUBE_REVISION="c"*40),
                           dict(ARTIST_REMOTE_SCRAPERS="",ARTIST_SCRAPER_YOUTUBE_URL="http://127.0.0.1:18102")):
                with patch.dict(os.environ,change):
                    out=StringIO()
                    with self.assertRaises(CommandError):
                        call_command("check_scraper_backends",provider="youtube",preflight=True,stdout=out)
                    self.assertTrue(json.loads(out.getvalue())["backends"][0]["jobs"][0]["checkpoint_conflict"])
                    self.assertEqual(runner.run_due(force=True)["failed"],1)
                    self.assertEqual(SyncJob.objects.get().cursor_json,cursor)
                    self.assertEqual(SourceRecord.objects.count(),original)
            self.assertEqual(runner.run_due()["succeeded"],1)
            with patch.dict(os.environ,ARTIST_SCRAPER_YOUTUBE_REVISION="c"*40):
                self.assertEqual(runner.run_due(force=True)["failed"],1)
                self.assertEqual(SyncRun.objects.latest("created_at").error_summary,"unsafe_backend_switch")
                with patch("django.utils.timezone.now",return_value=timezone.now()+timedelta(days=1)):
                    self.assertEqual(runner.run_due()["succeeded"],1)

    def test_credential_failure_stops_before_evidence_and_does_not_trigger_hosted(self):
        with patch.dict(os.environ,ARTIST_SCRAPER_YOUTUBE_TOKEN="bad",ARTIST_HOSTED_FALLBACK="youtube",
                        OMKAR_API_KEY="offline"),patch("provenance.collectors.http.JsonClient") as hosted,patch("sys.stdout",StringIO()):
            self.assertEqual(runner.run_due()["failed"],1)
            hosted.assert_not_called()
        self.assertFalse(SourceRecord.objects.exists())
        receipt=SyncRun.objects.get()
        self.assertEqual(receipt.error_summary,"service_unauthorized")
        self.assertEqual(receipt.counts_json["requests"],0)
        self.assertEqual(len(receipt.counts_json["service_stats"]["failures"]),1)

    def test_hosted_requires_opt_in_and_a_clean_window(self):
        with patch("provenance.collectors.private.exchange",side_effect=CollectionError("service_connection")), \
                patch("provenance.collectors.http.JsonClient") as hosted,patch("sys.stdout",StringIO()), \
                patch.dict(os.environ,OMKAR_API_KEY="offline"):
            self.assertEqual(runner.run_due()["failed"],1)
            hosted.assert_not_called()
            hosted.return_value.get.side_effect=self.fetch
            with patch.dict(os.environ,ARTIST_HOSTED_FALLBACK="youtube"):
                self.assertEqual(runner.run_due()["succeeded"],1)
            self.assertEqual(hosted.call_args.args[0],"https://youtube-scraper.omkar.cloud")
            receipt=SyncRun.objects.latest("created_at")
            self.assertTrue(receipt.counts_json["hosted_fallback"])
            self.assertEqual(receipt.counts_json["scraper_backend"],"hosted")
            self.assertEqual(receipt.counts_json["service_stats"]["probe_error"],"service_connection")
            self.assertEqual(runner.run_due(force=True)["failed"],1)

    def test_invalid_selection_is_global_provider_pause_is_not(self):
        with patch.dict(os.environ,ARTIST_REMOTE_SCRAPERS="bad"),self.assertRaises(CollectionError):
            runner.run_due()
        job=SyncJob.objects.get()
        job.cursor_json["provider_paused"]=True
        job.save()
        self.assertEqual(runner.run_due(force=True)["requests"],0)
        self.assertFalse(SyncRun.objects.exists())

    def test_lost_global_lock_aborts_before_evidence(self):
        from django.db import connection
        def lost(path, **params):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)",[runner.LOCK_ID])
            return self.fetch(path, **params)
        out=StringIO()
        with patch("provenance.collectors.providers.omkar_client",return_value=lost),self.assertRaises(CommandError):
            call_command("sync_artist_platforms",apply=True,stdout=out)
        self.assertFalse(SourceRecord.objects.exists())
        self.assertEqual(json.loads(out.getvalue().splitlines()[-1])["error_code"],"coordinator_lock_lost")

    def test_persistence_failure_is_sanitized_and_fatal(self):
        from django.db import OperationalError
        out=StringIO()
        with patch("provenance.collectors.providers.omkar_client",return_value=self.fetch), \
                patch.object(runner,"persist",side_effect=OperationalError("PRIVATE_DATABASE_DETAIL")),self.assertRaises(CommandError):
            call_command("sync_artist_platforms",apply=True,stdout=out)
        self.assertNotIn("PRIVATE_DATABASE_DETAIL",out.getvalue())
        self.assertEqual(json.loads(out.getvalue().splitlines()[-1])["error_code"],"persistence_error")

    def test_targeted_retry_never_replays_success_or_unrelated_due_work(self):
        target=SyncJob.objects.get()
        self.social("instagram","https://www.instagram.com/collector/")
        SyncRun.objects.create(sync_job=target,status="failed",started_at=timezone.now())
        with patch("provenance.collectors.providers.omkar_client",return_value=self.fetch) as client:
            self.assertEqual(runner.run_due(retry_job=target.pk)["succeeded"],1)
            self.assertEqual(runner.run_due(retry_job=target.pk)["skipped"],1)
            self.assertEqual(client.call_count,1)
        self.assertFalse(SyncRun.objects.exclude(sync_job=target).exists())
        with self.assertRaises(CommandError):
            call_command("sync_artist_platforms",apply=True,retry_job=target.pk,force=True,stdout=StringIO())
