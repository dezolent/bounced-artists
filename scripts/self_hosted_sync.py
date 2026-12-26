#!/usr/bin/env python3
"""Finite cron supervisor for private, pinned scraper processes (no Django import)."""
import argparse
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import time
from uuid import UUID

APP_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = APP_ROOT / 'deploy/scrapers/sources.json'
PROVIDER_HOME = Path('/opt/provider-python')
SOURCE_ROOT = Path('/opt/scrapers')
SOCIAL_PROVIDERS = frozenset({'youtube', 'instagram', 'tiktok'})
if __name__ == "__main__":
    sys.path.insert(0, str(APP_ROOT))
from deploy.scrapers.contract import ENVIRONMENT as PROVIDER_ENVIRONMENT, VERSION, selection


class RuntimeFailure(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


class InterruptedRun(Exception):
    def __init__(self, signum):
        self.signum = signum


def exit_code(code):
    return code if code >= 0 else 128 - code


def healthy(port, revision):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=0.5)
    try:
        connection.request('GET', '/__bounced_health')
        response = connection.getresponse()
        body = json.loads(response.read(1024))
        return (response.status == 200 and isinstance(body, dict) and body.get("revision") == revision
                and body.get("contract") == VERSION and body.get("status") == "ok")
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def stop_children(children):
    # Kill process groups, including descendants whose direct parent has exited.
    for child in children:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 5
    for child in children:
        try:
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    for child in children:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()


def launch_provider(source, environment, token, provider_home, source_root, *, new_session):
    # Never give a child Django, database, remote service or storage credentials.
    allowed = PROVIDER_ENVIRONMENT[source['platform']]
    child_env = {key: value for key, value in environment.items()
                 if key in ('HOME', 'LANG', 'TZ', 'PATH', 'SSL_CERT_FILE', 'SSL_CERT_DIR')
                 or key in allowed}
    child_env.update(SCRAPER_TOKEN=token,
                     RAILWAY_GIT_COMMIT_SHA=environment.get("RAILWAY_GIT_COMMIT_SHA", ""),
                     PYTHONHOME=str(provider_home), LD_LIBRARY_PATH=str(provider_home / 'lib'),
                     PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1', PORT=str(source['port']))
    return subprocess.Popen(
        [str(provider_home / 'bin/python3.12'), str(APP_ROOT / 'deploy/scrapers/serve.py'), str(source['port'])],
        cwd=source_root / source['platform'], env=child_env,
        stdout=None, stderr=subprocess.DEVNULL, start_new_session=new_session)


@contextmanager
def instagram_recovery_provider(budget):
    """One approved cron job. Keep the child in the supervised sync process group."""
    source = next(row for row in json.loads(MANIFEST.read_text()) if row["platform"] == "instagram")
    directory = SOURCE_ROOT / "instagram"
    port = source["port"]
    token = secrets.token_urlsafe(36)
    try:
        if (not (directory / "LICENSE").is_file() or
                (directory / ".source-revision").read_text().strip() != source["revision"]):
            raise RuntimeFailure("provider_startup_unavailable")
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
        child = launch_provider(source, os.environ, token, PROVIDER_HOME, SOURCE_ROOT, new_session=False)
    except OSError:
        raise RuntimeFailure("provider_startup_unavailable") from None
    try:
        deadline = time.monotonic() + 60
        while True:
            budget.check_time()
            if child.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeFailure("provider_startup_unavailable")
            if healthy(port, source["revision"]):
                break
            time.sleep(0.1)
        yield token
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def run_runtime(sources, *, provider_home=PROVIDER_HOME, source_root=SOURCE_ROOT,
                command=None, environment=None, ready_timeout=60, health_only=False, worker=False):
    """Start bundled providers, verify imports/health, run the bounded existing sync."""
    environment = dict(os.environ if environment is None else environment)
    try:
        remote = selection(environment.get("ARTIST_REMOTE_SCRAPERS"))
        fallback = selection(environment.get("ARTIST_HOSTED_FALLBACK"))
        if not fallback <= remote:
            raise ValueError
    except ValueError:
        raise RuntimeFailure("invalid_provider_selection") from None
    sources = [s for s in sources if s["platform"].replace("_", "-") not in remote]
    provider_python = provider_home / 'bin/python3.12'
    if sources and not provider_python.is_file():
        raise RuntimeFailure('Isolated Python 3.12 runtime is missing')
    # Streaming readiness is mandatory; a broken social source must not block it.
    all_sources = sources
    available, unavailable = [], set()
    for source in sources:
        directory = source_root / source['platform']
        try:
            try:
                revision = (directory / '.source-revision').read_text().strip()
            except OSError:
                raise RuntimeFailure(f"Missing pinned source: {source['platform']}") from None
            if revision != source['revision'] or not (directory / 'LICENSE').is_file():
                raise RuntimeFailure(f"Invalid pinned source: {source['platform']}")
            with socket.socket() as probe:
                # Like the provider HTTP server, tolerate TIME_WAIT after a graceful restart.
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(('127.0.0.1', source['port']))
        except (RuntimeFailure, OSError):
            if health_only or (not remote and source['platform'] not in SOCIAL_PROVIDERS):
                raise
            unavailable.add(source['platform'])
            continue
        available.append(source)
    sources = available
    children = []
    previous_handlers = {}

    def interrupted(signum, _frame):
        raise InterruptedRun(signum)

    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous_handlers[signum] = signal.signal(signum, interrupted)
        for source in sources:
            token = secrets.token_urlsafe(36)
            environment["ARTIST_SCRAPER_"+source["platform"].upper()+"_TOKEN"] = token
            try:
                children.append(launch_provider(source, environment, token, provider_home, source_root,
                                                new_session=True))
            except OSError:
                if health_only or (not remote and source['platform'] not in SOCIAL_PROVIDERS):
                    raise
                unavailable.add(source['platform'])
                children.append(None)
        deadline = time.monotonic() + ready_timeout
        pending = {index for index, child in enumerate(children) if child is not None}
        while pending:
            for index, child in enumerate(children):
                if child is not None and child.poll() is not None:
                    if (remote or sources[index]['platform'] in SOCIAL_PROVIDERS) and not health_only:
                        unavailable.add(sources[index]['platform'])
                        pending.discard(index)
                        continue
                    raise RuntimeFailure(f"Provider exited during startup: {sources[index]['platform']}",
                                         exit_code(child.returncode) or 1)
            for index in list(pending):
                source = sources[index]
                if healthy(source['port'], source['revision']):
                    pending.remove(index)
            if pending and time.monotonic() >= deadline:
                if health_only or not remote and any(sources[index]['platform'] not in SOCIAL_PROVIDERS for index in pending):
                    raise RuntimeFailure('Private provider readiness timed out')
                unavailable.update(sources[index]['platform'] for index in pending)
                pending.clear()
            if pending:
                time.sleep(0.1)
        ready_count = sum(source['platform'] not in unavailable for source in sources)
        print(json.dumps({"event":"bundled_providers_ready", "level":"info", "bundled":ready_count,
                          "remote":sorted(remote), "message":f"Self-hosted scraper runtime ready ({ready_count} private providers)."}), flush=True)
        if health_only:
            if remote:
                from provenance.collectors.private import check_remote
                if not check_remote(remote):
                    raise RuntimeFailure("remote_probe_failed")
            return 0
        environment["ARTIST_SCRAPER_CONTRACT"] = VERSION
        environment['ARTIST_SCRAPER_MODE'] = 'self_hosted'
        environment['ARTIST_SCRAPER_UNAVAILABLE'] = ','.join(sorted(unavailable))
        for header, variable in (('X-RapidAPI-Host', 'X_RAPIDAPI_HOST'),
                                 ('X-RapidAPI-Key', 'X_RAPIDAPI_KEY')):
            if header in environment and not environment.get(variable):
                environment[variable] = environment[header]
        environment.setdefault('ARTIST_SYNC_REQUEST_LIMIT', '24000')
        environment.setdefault('ARTIST_SYNC_CATALOG_ENRICHMENT', '1')
        for source in all_sources:
            environment[f"ARTIST_SCRAPER_{source['platform'].upper()}_URL"] = f"http://127.0.0.1:{source['port']}"
            environment[f"ARTIST_SCRAPER_{source['platform'].upper()}_REVISION"] = source['revision']
        if worker:
            command = ['sh', 'scripts/queue.sh', 'collection']
        sync = subprocess.Popen(command or ['sh', 'scripts/sync_artist_platforms.sh'],
                                cwd=APP_ROOT, env=environment, start_new_session=True)
        providers = list(children)
        children.append(sync)
        next_health = time.monotonic()+30
        failures = {}
        while sync.poll() is None:
            probe = worker and time.monotonic() >= next_health
            if probe:
                next_health = time.monotonic()+30
            for index, child in enumerate(providers):
                source = sources[index]
                if probe and child is not None and source['platform'] not in unavailable:
                    failures[index] = 0 if healthy(source['port'], source['revision']) else failures.get(index, 0)+1
                    if failures[index] >= 3 and not remote:
                        raise RuntimeFailure(f"Provider unhealthy: {source['platform']}")
                if child is not None and child.poll() is not None:
                    if worker and not remote and source['platform'] not in unavailable:
                        raise RuntimeFailure(f"Provider exited during collection: {source['platform']}")
                    if remote or sources[index]['platform'] in SOCIAL_PROVIDERS:
                        unavailable.add(sources[index]['platform'])
                        continue
                    raise RuntimeFailure(f"Provider exited during sync: {sources[index]['platform']}",
                                         exit_code(child.returncode) or 1)
            time.sleep(0.1)
        if unavailable:
            print(json.dumps({'level': 'error', 'event': 'provider_unavailable',
                'message': 'Bundled provider unavailable', 'platforms': sorted(unavailable)}), flush=True)
        return exit_code(sync.returncode) or bool(unavailable)
    except InterruptedRun as exc:
        return 128 + exc.signum
    finally:
        # Ignore a second termination signal while bounded cleanup is in progress.
        for signum in previous_handlers:
            signal.signal(signum, signal.SIG_IGN)
        if worker and 'sync' in locals() and sync.poll() is None:
            # Warm Celery shutdown before taking away its providers.
            try:
                sync.terminate()
                sync.wait(timeout=60)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass
        stop_children([child for child in children if child is not None])
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--health-check-only', action='store_true',
                        help='Import and health-check providers without contacting platforms or the database.')
    parser.add_argument('--worker', action='store_true', help='Supervise one private collection worker and its providers.')
    parser.add_argument("--retry-job", type=UUID, help="Only retry a due, previously failed job.")
    args = parser.parse_args()
    if args.retry_job and (args.worker or args.health_check_only):
        parser.error("A targeted retry requires the finite cron coordinator.")
    try:
        command = (["sh", "scripts/sync_artist_platforms.sh", "--retry-job", str(args.retry_job)]
                   if args.retry_job else None)
        return run_runtime(json.loads(MANIFEST.read_text()), command=command,
                           health_only=args.health_check_only, worker=args.worker)
    except (RuntimeFailure, OSError) as exc:
        # No exception details: upstream errors can contain credentials or payloads.
        detail = str(exc) if isinstance(exc, RuntimeFailure) else 'runtime_io_error'
        print(json.dumps({'level': 'error', 'event': 'runtime_failed',
                          'message': 'Self-hosted scraper runtime stopped', 'error_code': detail}), file=sys.stderr, flush=True)
        return exc.code if isinstance(exc, RuntimeFailure) else 1


if __name__ == '__main__':
    sys.exit(main())
