from datetime import timedelta
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from artists.models import ArtistResourceGrant
from catalog.models import Recording, RecordingPlatformMatch, Release, ReleaseTrack
from portal.tests import test_dashboard
from provenance.models import ReviewItem, SourceRecord
from publishing.models import Website, FanlinkPage
from . import marketing as m
from .models import CampaignLink, DailySummary
from .reporting import select, rebuild_days, release_report


class ReportingTests(TestCase):
    observation = test_dashboard.DashboardTests.observation

    def setUp(self):
        test_dashboard.DashboardTests.setUp(self)
        self.client.force_login(self.user)
        self.day = self.now.date()-timedelta(days=10)
        self.release = Release.objects.create(title="Private",organization=self.org,release_date=self.day,date_precision="day")
        self.recording = Recording.objects.create(title="Song",organization=self.org)
        for obj in (self.release,self.recording):
            ArtistResourceGrant.objects.create(artist=self.artist, **{obj._meta.model_name:obj})
        ReleaseTrack.objects.create(release=self.release,recording=self.recording,track_number=1)
        web = Website.objects.create(organization=self.org,artist=self.artist,domain="example.org")
        self.link = FanlinkPage.objects.create(website=web,release=self.release,slug="song",title="Song",status="approved")
        self.account = m.configure(self.artist.pk,"ga4","123","UTC")

    def url(self, section, artist=None):
        return reverse("portal:reports", args=[(artist or self.artist).pk,section])

    def test_ga_exact_overlap_replay_and_no_profile_leak(self):
        end = self.day+timedelta(days=1)
        rows = [{"hostName":"example.org","pagePath":path,"eventName":event,"visitor":visitor,
                 "date":str(self.day+timedelta(days=i))} for i in range(2)
                for visitor,event,path in [("one","page_view","/stream/song"),("two","page_view","/stream/song"),
                     ("one",m.CLICK,"/stream/song"),("stranger",m.CLICK,"/stream/song"),
                     ("two","stream_click","/stream/song"),("three","page_view","/stream/song/")]]
        with TemporaryDirectory() as folder:
            path = Path(folder)/"test.json"
            path.write_text(json.dumps({"provider":"ga4","account":"123","timezone":"UTC",
                "from":str(self.day),"through":str(end),"rows":rows}))
            for _ in range(2):
                call_command("private_report","file",artist=str(self.artist.pk),provider="ga4",account="123",
                             file=path,apply=True,stdout=StringIO())
        self.assertEqual(SourceRecord.objects.filter(collector="ga4").count(),3)
        values = self.client.get(self.url("fanlinks")).json()["results"]
        period = next(r for r in values if r["start"]!=r["end"])
        self.assertEqual((period["clickers"],period["viewers"],period["rate"]), (1,2,"0.5"))
        self.assertEqual(period["events"]["stream_click"],1)
        self.assertNotIn("stranger",str(values))
        self.assertEqual(self.client.get(self.url("fanlinks",self.other)).status_code,404)
        self.assertEqual(self.client.post(self.url("fanlinks")).status_code,405)
        ArtistResourceGrant.objects.filter(release=self.release).delete()
        self.assertFalse(self.client.get(self.url("fanlinks")).json()["results"])

    def test_daily_milestones_revisions_reset_missing_and_grants(self):
        for n,value in [(-1,100),(0,103),(1,3),(6,12)]:
            obs = self.observation(when=self.now+timedelta(days=n-10),value=value)
        self.observation(when=self.now-timedelta(days=10),value=110,revision=2)
        RecordingPlatformMatch.objects.create(recording=self.recording,platform_object=obs.series.platform_object,
                                             review_status="accepted")
        for _ in range(2):
            rebuild_days(self.artist,self.day-timedelta(days=1),self.day+timedelta(days=6))
        self.assertEqual(DailySummary.objects.count(),4)
        self.assertTrue(DailySummary.objects.get(day=self.day+timedelta(days=1)).reset)
        data = release_report(self.user,self.artist,self.release.pk,1)
        points = data["milestones"][0]["points"]
        self.assertEqual(points[0]["vs_baseline"],10)
        self.assertTrue(points[1]["reset"])
        self.assertIsNone(points[2]["value"])
        url = reverse("portal:release-report",args=[self.artist.pk,self.release.pk])
        self.assertContains(self.client.get(url),"Platform outcomes")
        self.assertEqual(self.client.get(self.url("recordings")).json()["results"][0]["metric"],"plays")
        ArtistResourceGrant.objects.filter(recording=self.recording).delete()
        self.assertFalse(self.client.get(self.url("recordings")).json()["results"])

    def test_local_calendar_day_and_ambiguous_identity(self):
        self.artist.timezone = "America/New_York"
        self.artist.save()
        obs = self.observation(when=self.now.replace(hour=1))
        second = Recording.objects.create(organization=self.org,title="Another")
        ArtistResourceGrant.objects.create(artist=self.artist,recording=second)
        for item in [self.recording, second]:
            RecordingPlatformMatch.objects.create(recording=item,platform_object=obs.series.platform_object,review_status="accepted")
        rebuild_days(self.artist,self.now.date()-timedelta(days=1),self.now.date())
        self.assertEqual(DailySummary.objects.get().day,self.now.date()-timedelta(days=1))
        self.assertTrue(ReviewItem.objects.filter(issue_type="ambiguous_recording_identity").exists())
        self.assertFalse(select(self.user,self.artist.pk,"recordings",{}))

    def test_ads_review_late_correction_currency_and_permission(self):
        ads = m.configure(self.artist.pk,"meta-ads","456","UTC")
        row = dict(account_id="456",campaign_id="22",ad_id="33",account_currency="USD",
                   impressions="100",clicks="8",spend="1.20",date_start=str(self.day),date_stop=str(self.day))
        def put():
            return m.store(ads,self.day,self.day,m.normalize(ads,self.day,self.day,[row,row],[]))
        self.assertEqual(put(),1)
        self.assertEqual(put(),0)
        self.assertTrue(ReviewItem.objects.filter(issue_type="unassigned_campaign").exists())
        self.assertFalse(select(self.user,self.artist.pk,"campaigns",{}))
        CampaignLink.objects.create(account=ads,ad_id="33",fanlink=self.link,approved=True,utm_campaign="winter")
        row.update(spend="3.40")
        self.assertEqual(put(),1)
        self.assertNotIn("spend",str(self.client.get(self.url("campaigns")).json()))
        self.assertEqual(self.client.get(self.url("royalties")).status_code,403)
        self.user.user_permissions.add(Permission.objects.get(codename="view_financial_reports"))
        data = self.client.get(self.url("campaigns")).json()["results"][0]
        self.assertEqual((data["spend"],data["currency"]),("3.40","USD"))
        self.assertEqual(self.client.get(self.url("royalties",self.other)).status_code,404)
        with self.assertRaises(ValueError):
            m.configure(self.other.pk,"meta-ads","456","UTC")

    def test_custom_path_used_for_live_request_offline_rows_and_historical_evidence(self):
        self.link.url_path = "/listen/private-song/"
        self.link.save()
        self.account.job.enabled = True
        with patch.dict(os.environ, REPORT_INGEST_ENABLED="1", GA4_READ_TOKEN="fixture"), patch.object(
                m.JsonClient, "request", return_value={"rows": []}) as request:
            list(m.live_rows(self.account, self.day, self.day, [self.link]))
            filters = json.loads(request.call_args.kwargs["data"])["dimensionFilter"]["andGroup"]["expressions"]
            self.assertEqual(filters[1]["filter"]["stringFilter"]["value"], self.link.url_path)
        rows = [{"hostName": "example.org", "pagePath": path, "eventName": "page_view",
                 "date": str(self.day), "visitor": str(n)}
                for n,path in enumerate(["/stream/song", "/listen/private-song", self.link.url_path])]
        facts = m.normalize(self.account, self.day, self.day, rows, [self.link])
        self.assertEqual(next(iter(facts.values()))["viewers"], 1)
        self.assertEqual(m.store(self.account, self.day, self.day, facts), 1)
        self.link.url_path = "/listen/updated"
        self.link.save()
        with self.assertRaises(ValueError):
            m.store(self.account, self.day, self.day, facts)
        report = release_report(self.user, self.artist, self.release.pk)
        self.assertEqual(report["conversions"][0]["path"], "/listen/private-song/")
        self.assertEqual(report["fanlinks"][0]["url"], "https://example.org/listen/updated")
        response = self.client.get(reverse("portal:release-report", args=[self.artist.pk, self.release.pk]))
        self.assertContains(response, "Reported path /listen/private-song/")
        self.assertContains(response, "https://example.org/listen/updated")

    def test_paginated_fixed_origin_and_estimate(self):
        with self.assertRaises(ValueError):
            list(m.live_rows(self.account,self.day,self.day,[self.link]))
        self.account.job.enabled=True
        def row(name,count):
            return {"dimensionValues":[{"value":s} for s in ("example.org","/stream/song",name)],
                    "metricValues":[{"value":str(count)}]}
        with patch.dict(os.environ,REPORT_INGEST_ENABLED="1",GA4_READ_TOKEN="fixture"), patch.object(
                m.JsonClient,"request",side_effect=[{"rows":[row("page_view",0)],"rowCount":2},
                                                    {"rows":[row(m.CLICK,1)],"rowCount":2}]) as client:
            rows = list(m.live_rows(self.account,self.day,self.day,[self.link]))
            self.assertEqual(json.loads(client.call_args.kwargs["data"])["offset"],"1")
            fact = m.ga_window(rows,self.day,self.day,self.link)
            self.assertIn("estimate",fact["method"])
            self.assertIsNone(fact["rate"])
        ads = m.configure(self.artist.pk,"meta-ads","456","UTC")
        ads.job.enabled=True
        with patch.dict(os.environ,REPORT_INGEST_ENABLED="1",META_ADS_READ_TOKEN="fixture",META_GRAPH_VERSION="v20.0"), patch.object(
                m.JsonClient,"get",side_effect=[{"data":[],"paging":{"next":"https://invalid","cursors":{"after":"second"}}},{"data":[]}]) as client:
            self.assertEqual(list(m.live_rows(ads,self.day,self.day,[])),[])
            self.assertEqual(client.call_args.kwargs["after"],"second")
            self.assertEqual(client.call_args.args[0],"/v20.0/act_456/insights")

    def test_mcp_is_opt_in_and_scoped(self):
        path = reverse("portal:report-mcp")
        body = {"method":"tools/call","jsonrpc":"2.0","id":1,"params":{"name":"report",
                "arguments":{"artist":str(self.artist.pk),"section":"health"}}}
        def call():
            return self.client.post(path,body,content_type="application/json")
        self.assertEqual(call().status_code,404)
        with patch.dict(os.environ,REPORT_MCP_ENABLED="1"):
            self.assertEqual(call().status_code,200)
            body["params"]["arguments"]["artist"]=str(self.other.pk)
            self.assertEqual(call().status_code,404)

    def test_recency_never_discards_older_or_undated_items(self):
        from provenance.collectors.checkpoints import recent_order
        items = [{"created_at":"2000-01-01"}, {}, {"published_at":str(self.day)}]
        self.assertEqual(recent_order(items, ["0","1","2"], self.day),["2","0","1"])
        with patch.dict(os.environ, ARTIST_RECENT_DAYS="0"):
            self.assertEqual(recent_order(items, ["2","1","0"], self.day),["0","1","2"])

    def test_only_snapshot_metrics_and_valid_provider_pairs(self):
        row = self.observation()
        definition = row.series.metric_definition
        definition.aggregation_rule = "period_total"
        definition.save()
        self.observation(platform="instagram",kind="video",code="view_count")
        rebuild_days(self.artist,self.now.date(),self.now.date())
        self.assertFalse(DailySummary.objects.exists())
