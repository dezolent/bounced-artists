"""Offline assertions run inside the temporary project, with no host DB configuration."""
from datetime import timedelta
from hashlib import sha256
from io import StringIO
import json
import os
import sys
import time
from unittest.mock import patch

assert os.environ["DJANGO_SETTINGS_MODULE"] == "queue_settings"
import django
django.setup()
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.management import call_command, CommandError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from analytics.models import DashboardSnapshot, MetricObservation
from analytics.snapshots import BUILDER, read, scope
from artists.customer_workspaces import collection_artists
from artists.models import ArtistProfileLink, ArtistResourceGrant, Service
from catalog.models import Recording
from portal.collection_operations import SALT
from provenance.models import CollectionBudget, QueueSignal, SourceRecord, SyncJob, SyncRun
from provenance.queue_monitor import jobs_report, locks, read_signals
from provenance.tasks import dispatch, refresh, collect, reporting, marketing

db = settings.DATABASES["default"]
assert (db["NAME"], db["HOST"], str(db["PORT"])) == ("bounced_smoke", "127.0.0.1", "5432")
jobs = SyncJob.objects.all()
runs = SyncRun.objects.all()
done = runs.filter(status="succeeded")
instagram = jobs.filter(connection__service__slug="instagram")
trial = instagram.filter(connection__artist__bootstrap_key="dezolent")
pages = SourceRecord.objects.filter(sync_run__sync_job__in=trial)
stages = sys.argv[1:]


def wait(condition, timeout=50):
    end = time.monotonic()+timeout
    while not condition():
        if time.monotonic() >= end:
            summary = jobs_report()
            for row in summary["jobs"]:
                if row["state"] != "scheduled" or row["error"]:
                    print("STATUS",row["provider"],row["state"],row["error"],flush=True)
            raise AssertionError("stage timeout")
        time.sleep(.4)


def command(name, **options):
    call_command(name, stdout=StringIO(), **options)


def health(mode, expect=True, retry=False):
    def check():
        nonlocal data
        out = StringIO()
        try:
            call_command("queue_health", *(["--"+mode] if mode else []), stdout=out)
        except CommandError:
            assert not json.loads(out.getvalue())["ok"]
        data = json.loads(out.getvalue())
        return data["ok"] == expect
    data = {}
    if retry:
        wait(check,70)
    elif not check():
        print("STATUS",mode,data["errors"],[item["reason"] for item in data.get("unsafe",[])],flush=True)
        raise AssertionError("wrong gate result")
    return data


def setup():
    command("migrate", interactive=False, verbosity=0)
    assert not jobs.exists()
    command("seed_artists")
    command("verify_official_artist_links", apply=True)
    # The real supervisor's startup verification must preserve editorial decisions.
    ArtistProfileLink.objects.update(verification_status="rejected")
    artists = list(collection_artists())
    assert len(artists)==3
    recording = Recording.objects.create(organization=artists[0].organization,title="Shared rehearsal")
    for artist in artists:
        ArtistResourceGrant.objects.create(artist=artist, recording=recording)
        for key, url in {
            "instagram":"www.instagram.com/collector/", "youtube":"www.youtube.com/@collector",
            "tiktok":"www.tiktok.com/@collector", "apple-music":"music.apple.com/us/artist/collector/123",
            "spotify":"open.spotify.com/artist/123","soundcloud":"soundcloud.com/collector"}.items():
            platform,_ = Service.objects.get_or_create(slug=key,defaults={"name":key})
            ArtistProfileLink.objects.create(artist=artist,platform=platform,url="https://"+url,
                                             verification_status="verified")
    command("configure_artist_sync", apply=True)
    assert jobs.count()==18
    jobs.update(next_run_at=timezone.now()-timedelta(seconds=5))
    paused = jobs.get(connection__service__slug="youtube",connection__artist__bootstrap_key="morbeato")
    paused.enabled=False
    paused.save()


def operator():
    client = Client()
    user,_ = get_user_model().objects.get_or_create(username="rehearsal", defaults={"is_staff":True})
    client.force_login(user)
    return client, user


def pause():
    client,user = operator()
    assert client.get(reverse("portal:collection-operations")).status_code==200
    version = signing.dumps([str(user.pk),"None"], salt=SALT+".dispatch")
    assert client.post(reverse("portal:queue-control"), {"action":"pause","version":version}).status_code==302
    assert dispatch.run()==0


def original():
    from provenance.collectors.backends import bundled_instagram
    from provenance.collectors.http import CollectionError
    from provenance.collectors.runner import run_due
    job = trial.get()
    jobs.exclude(pk=job.pk).update(enabled=False)

    def outage(path, **kwargs):
        if path=="/users/profile":
            return {"id":"42","username":"collector","is_private":False,"follower_count":9}
        if path=="/users/posts":
            raise CollectionError("provider_upstream_error")
        assert path=="/users/reels"
        return {"reels":[]}

    with patch.dict(os.environ,ARTIST_REMOTE_SCRAPERS="", ARTIST_SCRAPER_INSTAGRAM_URL=bundled_instagram().origin), \
            patch("provenance.collectors.providers.omkar_client",return_value=outage):
        for _ in range(4):
            assert run_due()["failed"] == 1
    job.refresh_from_db()
    assert job.cursor_json["blocked"]
    before = job.cursor_json["continuation"]["checksum"]
    result = health("preflight",False)
    assert result["unsafe"][0]["job"]==str(job.pk)
    client,user = operator()
    version = signing.dumps([str(job.pk),str(user.pk),job.updated_at.isoformat()],salt=SALT)
    assert client.post(reverse("portal:collection-action",args=[job.pk]),
                       {"action":"resume_instagram","version":version}).status_code==302
    assert health("preflight",False)["unsafe"][0]["reason"]=="finish_reviewed_cron"
    assert trial.get().cursor_json["continuation"]["checksum"]==before
    from django.test.utils import override_settings, setup_test_environment
    setup_test_environment()
    expired = timezone.now()+timedelta(days=8)
    with patch("django.utils.timezone.now", return_value=expired):
        assert health("preflight",False)["unsafe"][0]["reason"]=="expired_instagram"
        assert run_due()["requests"]==0 and not done.exists()
        # The collector image intentionally omits the web static asset manifest.
        with override_settings(STORAGES={**settings.STORAGES, "staticfiles":{
                "BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}}):
            page = client.get(reverse("portal:collection-operations"), {"provider":"instagram"})
        row = next(r for r in page.context["page_obj"] if r["job"]==job.pk)
        assert row["expired_recovery"]=="review_required"
        assert client.post(reverse("portal:collection-action",args=[job.pk]),
            {"action":"recover_expired_instagram","review":row["review_version"],"version":row["version"]}).status_code==302
        assert trial.get().cursor_json["continuation"]["checksum"]==before
        if run_due()["succeeded"]!=1:
            print("STATUS resume",runs.latest("created_at").error_summary,flush=True)
            raise AssertionError("expired original resume failed")
        counts = done.get().counts_json
        assert counts["bundled_resume"] and counts["expired_review_id"]
        assert counts["window"]==job.cursor_json["continuation"]["window"]
        print("PASS expired Instagram staff approval and bundled cron",flush=True)
        assert health("preflight",False)["unsafe"][0]["reason"]=="same_day_conflict"
    with patch("django.utils.timezone.now", return_value=expired+timedelta(days=1)):
        health("preflight")


def canary():
    job = trial.get()
    assert not runs.exists() and not locks()["beat"]
    with patch.dict(os.environ,ARTIST_CANARY_JOB=str(job.pk),ARTIST_SYNC_JOB_LIMIT="1"):
        assert dispatch.run()==1
    wait(lambda:runs.filter(status="failed").exists())
    result = runs.get()
    assert result.sync_job_id==job.pk and result.error_summary=="batch_limit"
    job.refresh_from_db()
    assert job.cursor_json["continuation"]["checksum"] and result.counts_json["pending_items"]
    used = CollectionBudget.objects.get(provider="all").requests-1
    assert 0 < used <= 20 and used==result.counts_json["requests"]
    health("preflight")
    refresh.delay()
    wait(lambda:DashboardSnapshot.objects.filter(dirty=False,published_at__isnull=False).count()==4)
    assert read(BUILDER,job.connection.artist)["has_data"]
    print("PASS bounded canary requests",used,"pending",result.counts_json["pending_items"],flush=True)


def workload():
    # Give only the interrupted trial the first slot, then race real duplicate dispatcher ticks.
    with patch.dict(os.environ,ARTIST_CANARY_JOB=str(trial.get().pk)):
        wait(lambda:trial.get().next_run_at<=timezone.now())
        assert dispatch.run()==1
    for _ in range(2):
        dispatch.delay()
    marketing.delay()
    today = str(timezone.localdate())
    reporting.delay(str(collection_artists().first().pk),today,today)
    wait(lambda:trial.filter(claimed_at__isnull=False).exists())


def progress():
    from provenance.collectors.runner import run_due
    assert trial.get().lease_token and locks()["queue"]
    with patch.dict(os.environ,ARTIST_SYNC_MODE="cron"):
        assert run_due()["locked"] and runs.filter(status="running").exists()
    wait(lambda:done.count()>=2)
    assert read(BUILDER,trial.get().connection.artist)["has_data"]
    assert not health("drain",False)["ok"]


def recover():
    assert not locks()["queue"]
    job = trial.get()
    assert job.lease_token and job.cursor_json["continuation"]["checksum"]
    assert pages.filter(object_type="post-details",external_id="1").count()==1
    result = health("drain",False)
    assert result["unacked"] + result["depths"]["social"] >= 1


def isolation():
    deadline = time.monotonic()+110
    while done.count()<14:
        assert time.monotonic()<deadline
        assert trial.get().lease_token and not done.filter(sync_job__in=instagram).exists()
        dispatch.apply_async(expires=30)
        time.sleep(2)
    assert done.values("sync_job__connection__service").distinct().count()==5
    assert read(BUILDER,trial.get().connection.artist)["has_data"]
    assert trial.get().cursor_json["continuation"]["checksum"]
    print("PASS other five providers completed all 14 jobs with Instagram offline",flush=True)


def expire():
    # Move only expired lease deadlines on this synthetic DB. No cursor, receipt or token edits.
    jobs.filter(lease_token__isnull=False).update(lease_until=timezone.now()-timedelta(seconds=1))
    assert jobs_report()["expired"]==1


def finish():
    start = time.monotonic()
    peak = 0
    # Keep the real Beat schedule. Extra ticks reduce rehearsal wall time and stress races.
    while done.count()<17:
        if time.monotonic()-start>150:
            wait(lambda:False,0)
        data = jobs_report()
        assert data["running"]+data["pending"]<=2 and not data["unsafe"]
        peak = max(peak,data["oldest_due_seconds"])
        dispatch.apply_async(expires=30)
        time.sleep(2.5)
    # No more manual ticks or refreshes. Require both periodic tasks to run again.
    after = timezone.now()
    def fresh(key):
        signal = read_signals()[key]
        return signal and signal["success"] and signal["at"]>after
    wait(lambda:fresh("dispatcher") and fresh("refresh"),100)
    wait(lambda:not DashboardSnapshot.objects.filter(dirty=True).exists())
    wait(lambda:bool(read_signals()["transport"] and read_signals()["transport"]["coverage"]))
    result = health("",retry=True)
    assert result["locks"]["beat"]==1 and result["paused_jobs"]==1
    assert result["runnable"]==0 and not result["unsafe"]
    assert result["matching_topology"] and result["analytics_slots"]==1 and result["collection_slots"]==2
    assert runs.filter(sync_job__in=trial,error_summary="interrupted").exists()
    assert pages.filter(object_type="post-details",external_id="1").count()==1
    assert not runs.filter(sync_job__enabled=False).exists()
    print("PASS peak sampled runnable age",peak,"seconds",flush=True)


def compare():
    assert done.count()==17 and done.values("sync_job_id").distinct().count()==17
    assert jobs.filter(enabled=False).count()==1 and not jobs.filter(cursor_json__has_key="continuation").exists()
    assert not runs.filter(status="running").exists() and not jobs.filter(lease_token__isnull=False).exists()
    facts = sorted(SourceRecord.objects.filter(sync_run__isnull=False).values_list(
        "sync_run__sync_job__connection__artist__bootstrap_key","service__slug","object_type","external_id","payload_hash"))
    obs = sorted(MetricObservation.objects.values_list("source_record__service__slug","source_record__external_id",
        "series__metric_definition__code","value","revision"))
    assert facts and obs and len(set(facts))==len(facts)
    scopes = {scope(artist):artist.bootstrap_key for artist in collection_artists()}
    scopes[scope(None)] = "portfolio"
    ids = {str(a.pk):a.bootstrap_key for a in collection_artists()}

    def normalize(value):
        if isinstance(value,list):
            return sorted([normalize(v) for v in value],key=lambda v:json.dumps(v,sort_keys=True))
        if isinstance(value,dict):
            if "$datetime" in value:
                return value["$datetime"][:10]
            if "$UUID" in value:
                return ids.get(value["$UUID"],"generated")
            return {k:normalize(v) for k,v in value.items()}
        return value

    snapshots = {scopes[row.scope]:normalize(row.payload) for row in DashboardSnapshot.objects.filter(
        dirty=False,revoked=False,published_at__isnull=False)}
    assert len(snapshots)==4 and all(v["has_data"] for v in snapshots.values())
    coverage = sorted(done.values_list("sync_job__connection__artist__bootstrap_key","sync_job__connection__service__slug",
                                       "counts_json__backend_identity"))
    def digest(data):
        return sha256(json.dumps(data,sort_keys=True,default=str).encode()).hexdigest()
    print("DIGEST",len(facts),len(obs),len(snapshots),*(digest(x) for x in (facts,obs,coverage,snapshots)),flush=True)
    counts = [r.counts_json for r in runs]
    print("PASS logical jobs",len(coverage),"attempts",len(counts),"HTTP retries",sum(c.get("http_retries",0) for c in counts),
          "max wait",max(c.get("queue_wait_seconds",0) for c in counts),"max dispatch lag",
          max(c.get("dispatch_lag_seconds",0) for c in counts),"seconds",flush=True)


def delayed():
    receipt = done.filter(sync_job__in=trial).get()
    collect.apply_async(args=[str(receipt.sync_job_id),str(receipt.lease_token)],queue="social",
                        countdown=10,argsrepr="(job, claim)")
    result = health("drain",False)
    assert result["unacked"] and (result["scheduled"] or result["reserved"])


stage = stages[0]
if stage=="setup":
    setup()
elif stage=="held":
    original()
elif stage=="preflight":
    assert jobs.filter(enabled=False).count()==1
    with patch.dict(os.environ,ARTIST_SYNC_REQUEST_LIMIT="1"):
        from provenance.collectors.policy import reserve_attempt
        reserve_attempt("soundcloud")
        assert health("preflight")["throttled"]==17 and dispatch.run()==0
    CollectionBudget.objects.create(provider="soundcloud",resume_at=timezone.now()+timedelta(seconds=6))
    assert health("preflight")["throttled"]==3
elif stage=="staged":
    health("staged",retry=True)
elif stage=="canary":
    canary()
elif stage=="workload":
    workload()
elif stage=="progress":
    progress()
elif stage=="offline":
    assert read(BUILDER,trial.get().connection.artist)["has_data"]
    assert not health("drain",False)["broker"]
elif stage=="recover":
    recover()
elif stage=="isolation":
    isolation()
elif stage=="expire":
    expire()
elif stage=="finish":
    finish()
elif stage=="compare":
    compare()
elif stage=="pause":
    pause()
elif stage=="delayed":
    delayed()
elif stage=="drain":
    health("drain",retry=True)
elif stage=="missing":
    assert not health("drain",False)["coverage"]
elif stage=="leader":
    wait(lambda:locks()["beat"]==1 and bool(read_signals()["scheduler"]))
else:
    raise AssertionError("unknown stage")
print("PASS",stage,flush=True)
