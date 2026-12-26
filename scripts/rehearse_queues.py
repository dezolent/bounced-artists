#!/usr/bin/env python3
"""Full offline cron/queue switch. No host ports, production services, .env or live routes."""
from concurrent.futures import ThreadPoolExecutor
import argparse
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
import time

from smoke_scrapers import ROOT, FIXTURES, SOURCES


def rehearse(folder, all_remote=False):
    project = "bounced-queue-"+secrets.token_hex(5)
    control = folder/"control"
    control.mkdir()
    control.chmod(0o777)
    names = sorted(SOURCES) if all_remote else ["instagram"]
    secrets_by_name = {name:secrets.token_urlsafe(40) for name in names}
    config = folder/"compose.json"
    route = FIXTURES/"routes.py"
    base = dict(PYTHONPATH="/tests:/app", DJANGO_SETTINGS_MODULE="queue_settings",QUEUE_REHEARSAL="offline",
                ARTIST_SYNC_MODE="cron",ARTIST_SCRAPER_MODE="self_hosted",ARTIST_REMOTE_SCRAPERS=",".join(names),
                ARTIST_SYNC_REQUEST_LIMIT="24000", ARTIST_SYNC_CATALOG_ENRICHMENT="0")
    services = {db:dict(image="postgres:18",environment={"POSTGRES_DB":"bounced_smoke","POSTGRES_USER":"bounced_dev",
        "POSTGRES_HOST_AUTH_METHOD":"trust"},tmpfs=["/var/lib/postgresql"],
        healthcheck={"test":["CMD","pg_isready","-U","bounced_dev","-d","bounced_smoke"],
                     "interval":"1s","retries":30,"timeout":"3s"}) for db in ("db","reference","recovery")}
    password = secrets.token_hex(32)
    services["broker"] = dict(image="bounced-broker:test",environment=dict(REDIS_PASSWORD=password),
                              volumes=["journal:/data"])
    tokens = {}
    for name in names:
        key = SOURCES[name]["platform"]
        prefix = "ARTIST_SCRAPER_"+key.upper()
        base[prefix+"_URL"] = f"http://scraper-{name}.railway.internal:8080"
        base[prefix+"_REVISION"] = SOURCES[name]["revision"]
        tokens[prefix+"_TOKEN"] = secrets_by_name[name]
        services[name] = dict(image=f"bounced-{key}:test",
            environment=dict(SCRAPER_TOKEN=secrets_by_name[name],SCRAPER_TIMEOUT_SECONDS="25"),
            volumes=[f"{route}:/opt/provider/{key}/routes.py:ro",f"{control}:/control"],
            networks={"default":{"aliases":[f"scraper-{name}.railway.internal"]}})
    queue = dict(base, ARTIST_SYNC_MODE="queue", CELERY_BROKER_URL=f"redis://:{password}@broker:6379/0")

    def service(name, env, command=None, db="db", full=False):
        mounts = [f"{FIXTURES}:/tests:ro"]
        if full:
            env = dict(env,**tokens)
            mounts.extend(f"{route}:/opt/scrapers/{row['platform']}/routes.py:ro" for row in SOURCES.values())
        services[name] = dict(image="bounced-collect:test" if full else "bounced-artists:test",
            environment=env,volumes=mounts,network_mode="service:"+db,command=command)

    supervisor = ["python","scripts/self_hosted_sync.py"]
    service("baseline",base,supervisor,"reference",True)
    service("held",base,None,"recovery",True)
    service("cron",base,supervisor,full=True)
    service("check",queue)
    service("collection",dict(queue,ARTIST_SYNC_JOB_REQUEST_LIMIT="20",ARTIST_SYNC_BATCH_ITEMS="1",
        ARTIST_SYNC_JOB_TIME_LIMIT="60",ARTIST_SYNC_BATCH_PAGES="1"),supervisor+["--worker"],full=True)
    service("analytics",dict(queue,ARTIST_DISPATCH_PAUSED="1",SLOW_REPORT="1"),["sh","scripts/queue.sh","analytics"])
    service("beat",dict(queue),["sh","scripts/queue.sh","beat"])

    def configure():
        for item in services.values():
            item["pull_policy"]="never"
        config.write_text(json.dumps(dict(services=services,networks={"default":{"internal":True}},
                                          volumes={"journal":{}})))
    configure()

    def compose(*args, expect=0, timeout=190):
        try:
            result = subprocess.run(["docker","compose","--env-file","/dev/null","-p",project,"-f",str(config),*args],
                                    text=True,capture_output=True,cwd=ROOT,timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError("Timed out at "+args[-1]) from None
        output = result.stdout+result.stderr
        assert password not in output and all(key not in output for key in tokens.values()) and "PRIVATE_FIXTURE_BODY" not in output, "redaction failed"
        if (result.returncode==0) != (expect==0):
            print("FAILED",args[0],args[-1],result.returncode,flush=True)
            for line in output.splitlines():
                if line.startswith(("STATUS ","  File ","AssertionError","CommandError","RuntimeError","TypeError",
                                    "AttributeError","KeyError","NameError","ValueError","django.db.","ModuleNotFoundError")):
                    print(line[:170],flush=True)
            raise RuntimeError("Unexpected result from offline service")
        return result.stdout

    def stage(name, host="check"):
        args = ["python","/tests/queue_rehearsal.py",name]
        if name=="held":
            args = ["python","-c","from scripts.self_hosted_sync import *; "
                    "raise SystemExit(run_runtime(json.loads(MANIFEST.read_text()), "
                    "command=['python','/tests/queue_rehearsal.py','held']))"]
        output = compose("run","--rm","-T","--no-deps",host,*args)
        for line in output.splitlines():
            if line.startswith(("PASS ","DIGEST ")):
                print(host,line,flush=True)
        return next((line for line in output.splitlines() if line.startswith("DIGEST ")),None)

    def run_cron(host, expected):
        output = compose("run","--rm","-T","--no-deps",host)
        events = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
        last, = [event for event in events if event.get("event")=="sync_finished"]
        assert not last["failed"] and last["succeeded"]==expected
        print("PASS finite",host,expected,"successes",last["requests"],"requests",flush=True)

    def events(service):
        logs = compose("logs","--no-log-prefix","--no-color",service)
        assert "redis://" not in logs and "redis:/" not in logs and "lease_token" not in logs
        return [json.loads(line) for line in logs.splitlines() if line.startswith("{")]

    def wait_file():
        deadline=time.monotonic()+25
        while not (control/"inflight").exists():
            if time.monotonic()>deadline:
                raise AssertionError("missing interrupted detail")
            time.sleep(.2)

    def reference():
        run_cron("baseline",17)
        return stage("compare","baseline")

    try:
        compose("up","-d","--wait","db","reference","recovery","broker",*names)
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda host:stage("setup",host),("baseline","held","check")))
            control_result=pool.submit(reference)
            stage("held","held")
            expected=control_result.result()
        stage("preflight")
        compose("up","-d","--no-deps","analytics","collection")
        stage("staged")
        start = time.monotonic()
        stage("canary")
        compose("stop","collection")
        service("collection",queue,supervisor+["--worker"],full=True)
        configure()
        compose("up","-d","--no-deps","collection")
        stage("staged")
        services["analytics"]["environment"]["ARTIST_DISPATCH_PAUSED"]="0"
        configure()
        compose("up","-d","--no-deps","analytics")
        (control/"interrupt").touch()
        stage("workload")
        wait_file()
        stage("progress")
        interrupted = time.monotonic()
        compose("kill","-s","SIGKILL","collection")
        (control/"interrupt").unlink()
        compose("stop","-t","1","instagram")
        compose("stop","broker")
        stage("offline")
        compose("start","broker")
        stage("recover")
        compose("start","collection")
        stage("isolation")
        compose("start","instagram")
        stage("expire")
        compose("up","-d","--no-deps","beat")
        stage("leader")
        compose("run","--rm","-T","--no-deps","beat",expect=1,timeout=20)
        compose("restart","beat")
        stage("leader")
        stage("finish")
        elapsed=time.monotonic()-start
        print("PASS end to end seconds",round(elapsed,2),"logical jobs/min",round(17*60/elapsed,2),
              "kill to healthy seconds",round(time.monotonic()-interrupted,2),flush=True)
        assert stage("compare")==expected
        stage("pause")
        compose("stop","beat")
        stage("delayed")
        stage("drain")
        requests = [event for event in events("collection") if event.get("event")=="scraper_request"
                    and event.get("task_id") and event.get("endpoint")!="ready"]
        server = {event.get("request_id"):event for event in events("instagram")}
        assert any(all(e.get(k) and server.get(e["request_id"],{}).get(k)==e[k]
                       for k in ("job_id","run_id","request_id")) for e in requests)
        started = {e["request_id"]:e for e in events("collection") if e.get("event")=="scraper_request_started"}
        assert any(e["platform"]=="instagram" and e.get("task_id") and e.get("job_id") and e.get("run_id")
                   and key not in {r["request_id"] for r in requests} for key,e in started.items()
                   if e["endpoint"]!="ready")
        assert any(e.get("status")=="duplicate" for e in events("collection"))
        events("beat")
        events("analytics")
        assert "REHEARSAL slow report" in compose("logs","analytics")
        if not all_remote:
            # Crash only one of the bundled children after a successful drain.
            compose("exec","-T","collection","python","-c",
                    "import os,signal,pathlib; pid=next(p.parent.name for p in pathlib.Path('/proc').glob('[0-9]*/cmdline') "
                    "if p.parent.name!=str(os.getpid()) and b'/deploy/scrapers/serve.py' in p.read_bytes()); "
                    "os.kill(int(pid),signal.SIGKILL)")
            compose("wait","collection",expect=1,timeout=80)
            assert any(e.get("event")=="runtime_failed" for e in events("collection"))
            stage("missing")
            compose("start","collection")
            stage("drain")
        compose("stop","collection")
        stage("missing")
        compose("stop","analytics")
        run_cron("cron",0)
        assert stage("compare")==expected
        print("PASS correlation, delayed redelivery, safe drain, same-day rollback and all four hashes",flush=True)
    finally:
        compose("down","-v","--remove-orphans","-t","2")


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all-remote",action="store_true")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ba-queue-") as temp:
        rehearse(Path(temp),options.all_remote)
