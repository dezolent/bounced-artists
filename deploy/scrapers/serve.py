"""Private, fixed-route service for one pinned source. No Django or platform probes."""
import hmac
import json
import multiprocessing
import os
from pathlib import Path
from queue import Empty, Queue
import signal
from email.utils import parsedate_to_datetime
import sys
import threading
import time
from uuid import uuid4
from wsgiref.util import setup_testing_defaults

import contract

MAX_BODY = 16 * 1024 * 1024


def adapter(pipe, source):
    # Discard all native and Python output before importing third-party code.
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    os.chdir(source)
    sys.path.insert(0, str(source))
    import bottle
    import routes
    from adapters import POST_FAILURE, POST_READER, install
    install(source.name, routes)
    app = bottle.default_app()
    pipe.send_bytes(b"ready")
    while True:
        path, query = json.loads(pipe.recv_bytes(65536))
        try:
            # Deliberately construct a clean request. Neither authorization nor
            # job metadata, forwarded host, cookies or HTTP headers can escape.
            env = {"PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": "GET"}
            setup_testing_defaults(env)
            meta = {}
            def start(status, headers, exc_info=None):
                meta["status"] = int(status.split()[0])
                meta["wait"] = dict(headers).get("Retry-After", "")
                value = dict(headers).get("X-Bounced-Upstream-Status", "")
                meta["upstream"] = int(value) if re_full_digits(value, 3) and 100 <= int(value) < 600 else None
            POST_READER.set(None)
            POST_FAILURE.set(None)
            raw = b"".join(app(env, start))
            body = json.loads(raw) if len(raw) <= MAX_BODY else None
            if not isinstance(body, dict):
                raise ValueError
            status = meta["status"]
            code = ""
            if status >= 400 or body.get("error"):
                code = body.get("error_code")
                if code not in contract.ERRORS:
                    code = {401:"provider_login_required", 403:"provider_blocked", 429:"provider_rate_limited"}.get(
                        status, "provider_upstream_error" if status >= 500 else "invalid_service_response")
                if meta["upstream"] == 429:
                    code = "provider_rate_limited"
                if status < 400:
                    status = 502
                body = {}
            elif status != 200:
                raise ValueError
            diagnostics = {}
            if source.name == "instagram" and path == "/users/posts":
                diagnostics = {"posts_reader":POST_READER.get() or "lookup",
                               "posts_issue":POST_FAILURE.get()}
            result = json.dumps([status, code, body, meta["wait"], meta["upstream"], diagnostics], allow_nan=False).encode()
            if len(result) > MAX_BODY:
                raise ValueError
        except Exception:
            result = b'[502,"invalid_service_response",{},"",null,{}]'
        pipe.send_bytes(result)


class Workers:
    """Hard execution deadline, bounded concurrency and no unbounded task queue."""
    def __init__(self, source, count):
        self.source = source
        self.idle = Queue(count)
        self.active = set()
        self.lock = threading.Lock()
        for _ in range(count):
            self.idle.put(self.start())

    def start(self):
        ctx = multiprocessing.get_context("spawn")
        local, remote = ctx.Pipe()
        process = ctx.Process(target=adapter, args=(remote, self.source), daemon=True)
        process.start()
        remote.close()
        with self.lock:
            self.active.add(process)
        try:
            if local.poll(20) and local.recv_bytes(16) == b"ready":
                return process, local
        except EOFError:
            pass
        self.discard(process)
        raise RuntimeError("adapter_unavailable")

    def discard(self, process):
        if process.is_alive():
            process.kill()
        process.join(2)
        with self.lock:
            self.active.discard(process)

    def ready(self):
        with self.lock:
            return any(p.is_alive() for p in self.active)

    def stop(self):
        for process in list(self.active):
            self.discard(process)

    def fetch(self, path, query, seconds):
        try:
            process, pipe = self.idle.get_nowait()
        except Empty:
            return 503, "service_busy", {}, "2", None, {}
        try:
            pipe.send_bytes(json.dumps([path, query]).encode())
            if pipe.poll(seconds):
                result = json.loads(pipe.recv_bytes(MAX_BODY))
                self.idle.put((process, pipe))
                return result
        except (EOFError, OSError, ValueError):
            pass
        pipe.close()
        self.discard(process)
        # Never replay an interrupted request. Recover capacity independently.
        threading.Thread(target=self.replace, daemon=True).start()
        return 504, "service_timeout", {}, "", None, {}

    def replace(self):
        try:
            self.idle.put(self.start())
        except Exception:
            print(json.dumps({"event":"worker_unavailable","time":contract.utc(),"level":"error"})+"\n", end="", flush=True)


class Service:
    def __init__(self, identity, tokens, workers, timeout):
        self.identity, self.tokens, self.workers, self.timeout = identity, tokens, workers, timeout

    def __call__(self, env, start):
        started = time.monotonic()
        platform = self.identity["platform"]
        path, query = env.get("PATH_INFO",""), env.get("QUERY_STRING","")
        request_id = contract.trace_id(env.get("HTTP_X_REQUEST_ID")) or str(uuid4())
        attempt = env.get("HTTP_X_BOUNCED_ATTEMPT", "1")
        attempt = int(attempt) if re_full_digits(attempt, 6) else 1
        endpoint = path.strip("/").replace("/", "-") if path in contract.HEALTH | contract.ROUTES[platform].keys() else "unknown"
        public_probe = path in {"/health", "/__bounced_health", "/live"}
        auth = env.get("HTTP_AUTHORIZATION", "").encode()
        status, code, body, wait, upstream = 200, "", {}, "", None
        diagnostics = {}
        if env.get("REQUEST_METHOD") != "GET" or env.get("CONTENT_LENGTH") not in (None,"","0") or env.get("HTTP_TRANSFER_ENCODING"):
            status, code = 405, "invalid_request"
        elif not public_probe and not any(hmac.compare_digest(auth, b"Bearer " + key) for key in self.tokens):
            status, code = 401, "service_unauthorized"
        elif path in contract.HEALTH and not query:
            if path != "/live" and not self.workers.ready():
                status, code = 503, "service_busy"
            else:
                body = {"status":"ok", **self.identity}
        elif not contract.valid_query(platform, path, query):
            status, code = 400, "invalid_request"
        else:
            seconds = env.get("HTTP_X_BOUNCED_TIMEOUT_MS", "")
            limit = min(self.timeout, max(0.01, int(seconds)/1000)) if re_full_digits(seconds, 6) else self.timeout
            status, code, body, wait, upstream, diagnostics = self.workers.fetch(path, query, limit)
        if code:
            body = {"error":code, "error_code":code}
        payload = json.dumps(body, allow_nan=False).encode()
        headers = [("Content-Type","application/json"), ("Content-Length",str(len(payload))),
                   ("Cache-Control","no-store"), ("X-Request-ID",request_id)]
        headers.extend(("X-Bounced-"+name, value) for name,value in self.identity.items())
        if upstream:
            headers.append(("X-Bounced-Upstream-Status",str(upstream)))
        if wait and not re_full_digits(wait, 8):
            try:
                wait = str(max(0, int(parsedate_to_datetime(wait).timestamp()-time.time())+1))
            except (ValueError, TypeError, OverflowError):
                wait = ""
        if wait and re_full_digits(wait, 8):
            headers.append(("Retry-After",str(min(int(wait), 604800))))
        if not public_probe or code:
            print(json.dumps({"event":"scraper_request", "time":contract.utc(), "level":"error" if code else "info",
                "service":"scraper-"+platform, **self.identity, "endpoint":endpoint, "request_id":request_id,
                "job_id":contract.trace_id(env.get("HTTP_X_BOUNCED_JOB")), "run_id":contract.trace_id(env.get("HTTP_X_BOUNCED_RUN")),
                "attempt":attempt, "elapsed_ms":round((time.monotonic()-started)*1000),
                "status":status, "upstream_status":upstream, "error_code":code, "category":contract.category(code),
                **diagnostics})+"\n", end="", flush=True)
        start(f"{status} {'OK' if status == 200 else 'Error'}", headers)
        return [payload]


def re_full_digits(value, length):
    return isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= length


def main():
    from cheroot import wsgi
    bundled = len(sys.argv) == 2 and sys.argv[1].isdigit()
    if not bundled and len(sys.argv) != 1:
        raise ValueError
    if bundled:
        source = Path.cwd()
        port = int(sys.argv[1])
    else:
        source, = Path("/opt/provider").iterdir()
        port = int(os.environ.get("PORT", "8080"))
    if source.name not in contract.ENVIRONMENT or not (source/"LICENSE").is_file() or not 1 <= port <= 65535:
        raise ValueError
    rev = contract.revision((source/".source-revision").read_text().strip())
    if rev == "unknown":
        raise ValueError
    build = contract.revision(os.environ.get("RAILWAY_GIT_COMMIT_SHA"))
    if not bundled and Path("/runtime/build").is_file():
        baked = contract.revision(Path("/runtime/build").read_text().strip())
        if baked != "unknown":
            build = baked
    identity = {"platform":source.name.replace("_","-"), "revision":rev, "contract":contract.VERSION, "build":build}
    keys = [os.environ.get("SCRAPER_TOKEN","")]
    if os.environ.get("SCRAPER_PREVIOUS_TOKEN"):
        keys.append(os.environ["SCRAPER_PREVIOUS_TOKEN"])
    if not all(map(contract.valid_token,keys)):
        raise ValueError
    count = int(os.environ.get("SCRAPER_CONCURRENCY","1" if bundled else "2"))
    timeout = int(os.environ.get("SCRAPER_TIMEOUT_SECONDS","40"))
    if not 1 <= count <= 4 or not 1 <= timeout <= 45:
        raise ValueError
    keep = {"PATH","HOME","TZ","LANG","SSL_CERT_DIR","SSL_CERT_FILE","PYTHONHOME","LD_LIBRARY_PATH",
            "PYTHONDONTWRITEBYTECODE","PYTHONUNBUFFERED","PORT",*contract.ENVIRONMENT[source.name]}
    for key in list(os.environ):
        if key not in keep:
            del os.environ[key]
    workers = Workers(source, count)
    app = Service(identity, [key.encode() for key in keys], workers, timeout)
    server = wsgi.Server(("127.0.0.1" if bundled else "::",port), app, numthreads=count+3,
        server_name="bounced-private-scraper", timeout=10, shutdown_timeout=5, accepted_queue_size=12,
        accepted_queue_timeout=1)
    closing = threading.Event()
    def stop(*_):
        if not closing.is_set():
            closing.set()
            threading.Thread(target=server.stop, daemon=True).start()
    for sig in (signal.SIGINT,signal.SIGTERM):
        signal.signal(sig, stop)
    try:
        server.start()
    finally:
        workers.stop()


if __name__ == "__main__":
    try:
        # Cheroot and third-party diagnostic strings are never application logs.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 2)
        main()
    except Exception:
        print(json.dumps({"event":"service_start_failed","time":contract.utc(),"level":"error"})+"\n", end="", flush=True)
        sys.exit(1)
