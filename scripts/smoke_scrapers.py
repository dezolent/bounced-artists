#!/usr/bin/env python3
"""Disposable, no egress network. Never read .env or run real platform routes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT/"deploy/service_smoke"
SOURCES = {row["platform"].replace("_","-"):row for row in json.loads(
    (ROOT/"deploy/scrapers/sources.json").read_text())}
ALL = ",".join(sorted(SOURCES))


def smoke(folder, replay):
    project = "bounced-private-"+secrets.token_hex(5)
    control = folder/"control"
    control.mkdir()
    control.chmod(0o777)
    names = [replay] if replay else sorted(SOURCES)
    keys = {name:secrets.token_urlsafe(40) for name in names}
    env = dict(PYTHONPATH="/tests:/app",DJANGO_SETTINGS_MODULE="settings_smoke",
               ARTIST_SCRAPER_MODE="self_hosted",ARTIST_REMOTE_SCRAPERS=",".join(names),
               ARTIST_SYNC_MODE="cron",ARTIST_SYNC_CATALOG_ENRICHMENT="0")
    mounts = [f"{FIXTURES}:/tests:ro"]
    services = {}
    for name in names:
        row = SOURCES[name]
        key = row["platform"]
        prefix = "ARTIST_SCRAPER_"+key.upper()
        env[prefix+"_URL"] = f"http://scraper-{name}.railway.internal:8080"
        env[prefix+"_REVISION"] = row["revision"]
        env[prefix+"_TOKEN"] = keys[name]
        mounts.append(f"{FIXTURES}/routes.py:/opt/scrapers/{key}/routes.py:ro")
        services[name] = dict(image=f"bounced-{key}:test",
            environment=dict(SCRAPER_TOKEN=keys[name],SCRAPER_TIMEOUT_SECONDS="2"),
            volumes=[f"{FIXTURES}/routes.py:/opt/provider/{key}/routes.py:ro",f"{control}:/control"],
            networks={"default":{"aliases":[f"scraper-{name}.railway.internal"]}})
    if not replay:
        services["db"] = dict(image="postgres:18",environment={"POSTGRES_DB":"bounced_smoke",
            "POSTGRES_USER":"bounced_dev","POSTGRES_HOST_AUTH_METHOD":"trust"},
            tmpfs=["/var/lib/postgresql"],healthcheck={"test":["CMD","pg_isready","-U","bounced_dev","-d","bounced_smoke"],
            "interval":"1s","retries":30,"timeout":"3s"})
    services["check"] = dict(image="bounced-artists:test",environment=env,volumes=mounts[:1])
    if not replay:
        for service in ("full","light"):
            services[service]=dict(image="bounced-collect:test" if service=="full" else "bounced-artists:test",
                environment=env,volumes=mounts if service=="full" else mounts[:1],network_mode="service:db")
    for item in services.values():
        item["pull_policy"] = "never"
    config = folder/"compose.json"
    def write_config():
        config.write_text(json.dumps(dict(services=services,networks={"default":{"internal":True}})))
    write_config()

    def invoke(*args, timeout=150):
        p = subprocess.run(args,cwd=ROOT,capture_output=True,text=True,timeout=timeout)
        output = p.stdout + p.stderr
        assert all(key not in output for key in keys.values()) and "PRIVATE_FIXTURE_BODY" not in output, "redaction failure"
        if p.returncode:
            if "compose" in args:
                print("Compose stage", args[args.index("-f")+2])
                print("Review local Docker prerequisites if services could not start.")
            for line in output.splitlines():
                if line.startswith(("RESULT ","Traceback ","  File ","AssertionError","ERROR:","CommandError")):
                    print(line[:180])
            raise RuntimeError("Offline Docker step failed: "+str(p.returncode))
        return p.stdout

    def compose(*args):
        return invoke("docker","compose","--env-file","/dev/null","-p",project,"-f",str(config),*args)

    def run(stage, remote=ALL):
        host = "check" if stage in {"replay","probe","diagnose"} else "light" if remote==ALL else "full"
        result = compose("run","--rm","-T","--no-deps","-e","ARTIST_REMOTE_SCRAPERS="+remote,host,
                         "python","/tests/coordinate.py",stage,*([replay] if replay else []))
        for line in result.splitlines():
            if line.startswith(("RESULT ","PASS ")):
                print(line,flush=True)
        return result

    def benchmark(stage, remote=ALL):
        output = run(stage, remote)
        return next(line.split()[9] for line in output.splitlines() if line.startswith("RESULT "))

    def matching(output):
        events = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
        events = [e for e in events if e.get("event")=="scraper_request" and e["endpoint"]!="ready"]
        if replay or any(e.get("error_code") for e in events):
            events = [e for e in events if e.get("error_code")=="provider_upstream_error"] or events
        event = events[0]
        service = event["platform"]
        logs = compose("logs","--no-log-prefix","--no-color",service)
        server = next(json.loads(line) for line in logs.splitlines() if line.startswith("{") and event["request_id"] in line)
        for field in ("request_id","job_id","run_id","attempt","endpoint","status","error_code"):
            assert event[field]==server[field]
        print("CORRELATED",service,event["endpoint"],event["request_id"],event["status"],event["category"],
              event["job_id"],event["run_id"], flush=True)

    if "instagram" in names:
        # Mount only the replay. The synthetic routes.py must not shadow the pinned route.
        output = invoke("docker", "run", "--rm", "--pull=never", "--network=none", "--read-only",
                        "-v", f"{FIXTURES}/posts_replay.py:/tests/posts_replay.py:ro",
                        "-e", "PYTHONPATH=/runtime:/opt/provider/instagram",
                        "-w", "/opt/provider/instagram", "--entrypoint", "python",
                        "bounced-instagram:test", "/tests/posts_replay.py")
        assert "PASS pinned Instagram route" in output
        print("PASS pinned Instagram route, web recovery, pagination and login denial", flush=True)
    try:
        compose("up","-d","--wait",*names,*([] if replay else ["db"]))
        if replay:
            matching(run("replay",replay))
            return
        run("probe")
        run("setup")
        run("instagram-recovery", "instagram")
        baseline = benchmark("bundled","")
        for platform in sorted(SOURCES):
            assert benchmark("only-"+platform,platform)==baseline
        assert benchmark("social","instagram,tiktok,youtube")==baseline
        assert benchmark("remote")==baseline
        (control/"outage").touch()
        matching(run("upstream"))
        (control/"outage").unlink()
        matching(run("diagnose"))
        compose("stop","spotify")
        benchmark("outage")
        compose("start","spotify")
        run("probe")
        (control/"interrupt").touch()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(run,"stop")
            for _ in range(900):
                if (control/"inflight").exists() or pending.done():
                    break
                time.sleep(.1)
            if pending.done():
                pending.result()
            assert (control/"inflight").exists()
            compose("stop","-t","1","instagram")
            pending.result()
        (control/"interrupt").unlink()
        compose("start","instagram")
        run("probe")
        finished = run("resume")
        assert next(line.split()[9] for line in finished.splitlines() if line.startswith("RESULT "))==baseline
        matching(finished)
        unaffected = [name for name in names if name!="instagram"]
        def ids():
            return sorted(compose("ps","-q",*unaffected).splitlines())
        previous = ids()
        assert len(previous)==5
        image = "bounced-instagram:"+project
        invoke("docker","build","-f","deploy/scrapers/Provider.Dockerfile",
               "--build-arg","SCRAPER_PROVIDER=instagram","--build-arg","RAILWAY_GIT_COMMIT_SHA="+"b"*40,
               "-t",image,".")
        for tag,canary in ((image,True),("bounced-instagram:test",False)):
            services["instagram"]["image"] = tag
            write_config()
            compose("up","-d","--no-deps","instagram")
            assert ("READY instagram "+"b"*40 in run("probe"))==canary
            assert ids()==previous
        print("PASS cold restart, source and observation parity, independent rebuild and rollback")
    finally:
        compose("down","--timeout","8")


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay",choices=sorted(SOURCES),help="Run a single private fixture with no database")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        smoke(Path(tmp),args.replay)
