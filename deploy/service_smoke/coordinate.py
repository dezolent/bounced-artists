"""Executed only by scripts/smoke_scrapers.py in a disposable internal network."""
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from unittest.mock import patch
import sys
import time

from deploy.scrapers.contract import PLATFORMS
from provenance.collectors.http import Budget, CollectionError
from provenance.collectors.private import PrivateClient


def probe(platform):
    for attempt in range(30):
        try:
            return PrivateClient(platform, Budget(1),log=False).get("/ready")
        except CollectionError as exc:
            if attempt==29:
                raise
            time.sleep(.3)


def diagnose(platform):
    probe(platform)
    from provenance.collectors.backends import variable
    for key, value, expected in (("TOKEN","z"*40,"service_unauthorized"),("REVISION","c"*40,"service_wrong_revision")):
        with patch.dict(os.environ,{variable(platform,key):value}):
            try:
                PrivateClient(platform,Budget(1)).get("/ready")
            except CollectionError as exc:
                assert str(exc)==expected
            else:
                raise AssertionError("Expected failed authentication or pin")
    print("PASS bad credential and wrong source pin",flush=True)
    for user, expected in [("outage","provider_upstream_error"),("limited","http_429"),
                           ("malformed","invalid_service_response"),("denied","provider_login_required"),
                           ("slow","service_timeout")]:
        client = PrivateClient(platform, Budget(2, seconds=4))
        try:
            client.get("/users/posts",user=user)
        except CollectionError as exc:
            assert str(exc)==expected, str(exc)
            assert client.budget.used==1
            if user=="limited":
                assert client.budget.retry_after==120
        else:
            raise AssertionError("Expected a sanitized failure")
    print("PASS injected 5xx 429 malformed denial timeout",flush=True)


def replay(platform):
    probe(platform)
    client = PrivateClient(platform,Budget(2, seconds=6))
    client.budget.job_id="11111111-1111-4111-8111-111111111111"
    client.budget.run_id="22222222-2222-4222-8222-222222222222"
    path, params = {
        "instagram":("/users/posts",{"user":"outage"}), "tiktok":("/users/profile",{"user":"collector"}),
        "youtube":("/channels/details",{"channel":"https://www.youtube.com/@collector"}),
        "spotify":("/artists/details",{"artist":"123"}), "apple-music":("/artists/details",{"artist":"123","country":"US"}),
        "soundcloud":("/users/details",{"user":"collector"})}[platform]
    try:
        client.get(path, **params)
        assert platform!="instagram"
    except CollectionError as exc:
        assert platform=="instagram" and str(exc)=="provider_upstream_error"
    print("PASS single-service replay",platform,flush=True)


def resume_bundled():
    """Mixed-mode cron with a held checkpoint and an actual ephemeral Instagram child."""
    from django.db import transaction
    from provenance.collectors.backends import bundled_instagram, scraper_backend
    from provenance.collectors.cutover import can_resume_instagram, inspect_switch
    from provenance.collectors.runner import run_due
    from provenance.models import SyncJob, SyncRun, SourceRecord
    from django.utils import timezone

    def outage(path, **kwargs):
        if path == "/users/profile":
            return {"id":"42","username":"collector","is_private":False,"follower_count":9}
        if path == "/users/posts":
            raise CollectionError("provider_upstream_error")
        assert path == "/users/reels"
        return {"reels":[]}

    with transaction.atomic():
        job = SyncJob.objects.get(connection__service__slug="instagram")
        SyncJob.objects.exclude(pk=job.pk).update(enabled=False)
        original, remote = bundled_instagram(), scraper_backend("instagram")
        with patch.dict(os.environ, ARTIST_REMOTE_SCRAPERS="", ARTIST_SCRAPER_INSTAGRAM_URL=original.origin), \
                patch("provenance.collectors.providers.omkar_client", return_value=outage):
            for _ in range(4):
                assert run_due()["failed"] == 1
        job.refresh_from_db()
        assert can_resume_instagram(job, SyncRun.objects.latest("created_at"), timezone.now())
        assert inspect_switch(job, remote)["checkpoint_conflict"]
        job.cursor_json["resume_bundled_instagram"] = job.cursor_json["continuation"]["identity"]
        job.cursor_json.pop("blocked")
        job.cursor_json.pop("retry_count")
        job.save()
        assert run_due()["succeeded"] == 1
        job.refresh_from_db()
        receipt = SyncRun.objects.get(status="succeeded")
        assert receipt.counts_json["backend_identity"] == original.identity
        assert receipt.counts_json["bundled_resume"] and not receipt.counts_json["service_stats"]["probe_error"]
        assert "continuation" not in job.cursor_json and "resume_bundled_instagram" not in job.cursor_json
        assert SourceRecord.objects.filter(object_type="users-reels").count() == 1
        assert inspect_switch(job, remote)["same_day_conflict"]
        assert scraper_backend("instagram") == remote
        transaction.set_rollback(True)
    print("PASS isolated bundled Instagram recovery with remote selection retained", flush=True)


def collect(stage):
    import django
    django.setup()
    from django.conf import settings
    from django.core.management import call_command, CommandError
    from django.db import transaction
    from analytics.models import MetricObservation, DashboardSnapshot
    from artists.models import Artist, ArtistProfileLink, Service
    from provenance.models import SyncJob, SyncRun, SourceRecord
    assert settings.DATABASES["default"]["NAME"]=="bounced_smoke"
    if stage=="instagram-recovery":
        return resume_bundled()
    if stage=="setup":
        call_command("migrate",interactive=False,verbosity=0)
        call_command("seed_artists",stdout=StringIO())
        artist=Artist.objects.get(bootstrap_key="dezolent")
        for platform, url in {
            "instagram":"www.instagram.com/collector/", "youtube":"www.youtube.com/@collector",
            "tiktok":"www.tiktok.com/@collector", "apple-music":"music.apple.com/us/artist/collector/123",
            "spotify":"open.spotify.com/artist/123","soundcloud":"soundcloud.com/collector"}.items():
            service=Service.objects.create(slug=platform,name=platform)
            ArtistProfileLink.objects.create(artist=artist,platform=service,url="https://"+url,verification_status="verified")
        call_command("configure_artist_sync",apply=True,stdout=StringIO())
        assert SyncJob.objects.count()==6
        return
    with transaction.atomic():
        out=StringIO()
        try:
            options={}
            if stage=="resume":
                options["retry_job"]=SyncJob.objects.get(connection__service__slug="instagram").pk
            call_command("sync_artist_platforms",apply=True,social_rounds=3,stdout=out,**options)
            rc=0
        except CommandError:
            rc=1
        summary=json.loads(out.getvalue().splitlines()[-1])
        assert summary["event"]=="sync_finished"
        successes=summary["succeeded"]
        errors=list(SyncRun.objects.filter(status="failed").values_list("sync_job__connection__service__slug","error_summary"))
        facts=list(SourceRecord.objects.order_by("service__slug","object_type","external_id").values_list(
            "service__slug","object_type","external_id","payload_hash"))
        obs=list(MetricObservation.objects.order_by("source_record__service__slug","source_record__external_id",
            "series__metric_definition__code","revision").values_list("source_record__service__slug",
            "source_record__external_id","series__metric_definition__code","value","revision"))
        # Compare the published values, identity, history and coverage in each
        # scope. Wall-clock timestamps naturally differ across fresh processes.
        from analytics.snapshots import scope
        def logical(payload):
            if isinstance(payload, list):
                return [logical(value) for value in payload]
            if isinstance(payload, dict):
                if "$datetime" in payload:
                    return payload["$datetime"][:10]
                return {k:logical(v) for k,v in payload.items()}
            return payload
        snapshots={key:logical(payload) for key,payload in DashboardSnapshot.objects.filter(
            dirty=False,revoked=False,published_at__isnull=False).values_list("scope","payload")}
        scopes=len(snapshots)
        for artist in Artist.objects.exclude(bootstrap_key="dezolent"):
            assert not snapshots[scope(artist)]["has_data"], "Cross-artist data in empty scope"
        digest=sha256(json.dumps([facts,obs,snapshots],default=str,sort_keys=True).encode()).hexdigest()
        print("RESULT",stage,successes,summary["failed"],summary["requests"],len(facts),len(obs),scopes,rc,digest,errors,flush=True)
        assert scopes==4 and not summary["snapshot_failures"]
        assert len(set(facts))==len(facts) and all(row[-1]==1 for row in obs)
        if stage=="upstream":
            assert (successes,summary["failed"],rc)==(4,2,1)
            assert sorted(errors)==[("instagram","provider_upstream_error"),("tiktok","provider_upstream_error")]
            for receipt in SyncRun.objects.filter(status="failed"):
                stats=receipt.counts_json["service_stats"]
                assert not stats["probe_error"] and stats["failures"][0]["error_code"]=="provider_upstream_error"
                assert stats["failures"][0]["upstream_status"] is None
        elif stage in {"outage","stop"}:
            slug="instagram" if stage=="stop" else "spotify"
            assert (successes,summary["failed"],rc)==(5,1,1)
            assert len(errors)==1 and errors[0][0]==slug
            if stage=="stop":
                job=SyncJob.objects.get(connection__service__slug=slug)
                pending=job.cursor_json["continuation"]["branches"]["users-posts:42"]["pending"]
                assert set(pending.values())=={"2","3"}, pending
        elif stage=="resume":
            assert (successes,rc)==(1,0) and len(errors)==1
            assert SyncRun.objects.filter(status="succeeded").count()==6
            assert not SyncJob.objects.filter(cursor_json__has_key="continuation").exists()
        else:
            assert (successes,rc)==(6,0)
        if stage not in {"stop","resume"}:
            transaction.set_rollback(True)


if __name__=="__main__":
    stage=sys.argv[1]
    if stage=="replay":
        replay(sys.argv[2])
    elif stage=="diagnose":
        diagnose("instagram")
    elif stage=="probe":
        for platform in sorted(PLATFORMS):
            ready=probe(platform)
            print("READY",platform,ready["build"])
    elif stage=="setup":
        collect(stage)
    elif stage=="run":
        collect(sys.argv[2])
    else:
        from scripts import self_hosted_sync
        sys.exit(self_hosted_sync.run_runtime(json.loads(self_hosted_sync.MANIFEST.read_text()),
            command=["python",__file__,"run",stage]))
