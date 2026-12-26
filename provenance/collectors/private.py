"""One bounded attempt per internal call. No proxy, redirects or public origins."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import http.client
import json
import math
import os
from queue import Empty, Queue
import socket
import threading
import time
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from deploy.scrapers import contract
from .backends import bundled_instagram, credential, scraper_backend
from .http import Budget, CollectionError, request_endpoint, safe_error_code

UNAVAILABLE = {"service_connection", "service_dns", "service_timeout", "service_busy", "provider_startup_unavailable"}
IDENTITY = {"service_wrong_provider", "service_wrong_revision", "service_contract_mismatch",
            "service_unauthorized", "service_trace_mismatch", "service_build_changed"}
MAX_BODY = 16 * 1024 * 1024


def exchange(origin, target, headers, timeout, limit):
    """Cap wall time including resolution and a slow stream, not just socket inactivity."""
    out = Queue(1)
    address = urlsplit(origin)
    cls = http.client.HTTPConnection if address.scheme == "http" else http.client.HTTPSConnection
    connection = cls(address.hostname, address.port, timeout=timeout)
    deadline = time.monotonic() + timeout

    def send():
        try:
            connection.connect()
            if time.monotonic() >= deadline:
                raise TimeoutError
            connection.request("GET", target, headers=headers)
            response = connection.getresponse()
            data = response.read(limit + 1)
            out.put((response.status, response.headers, data))
        except socket.gaierror:
            out.put("service_dns")
        except TimeoutError:
            out.put("service_timeout")
        except (OSError, http.client.HTTPException):
            out.put("service_connection")
        except Exception:
            out.put("invalid_service_response")
        finally:
            connection.close()

    threading.Thread(target=send, daemon=True).start()
    try:
        result = out.get(timeout=timeout)
    except Empty:
        connection.close()
        raise CollectionError("service_timeout") from None
    if isinstance(result, str):
        raise CollectionError(result)
    return result


def retry_after(value):
    if not value:
        return 0
    try:
        delay = int(value) if value.isdigit() else math.ceil(
            (parsedate_to_datetime(value)-datetime.now(timezone.utc)).total_seconds())
        return min(604800, max(0, delay))
    except (ValueError, TypeError, OverflowError):
        return 0


class PrivateClient:
    def __init__(self, platform, budget, *, log=True, recovery_token=None):
        self.platform = platform
        if recovery_token is not None and (platform != "instagram" or not contract.valid_token(recovery_token)):
            raise CollectionError("service_unauthorized")
        self._recovery_token = recovery_token
        self.backend = bundled_instagram() if recovery_token else scraper_backend(platform)
        if self.backend.mode != "self_hosted" or not self.backend.revision:
            raise CollectionError("invalid_scraper_backend")
        self.budget = budget
        self.log = log
        self.build = None
        self.unavailable = None

    def get(self, path, **params):
        if self.unavailable:
            raise CollectionError(self.unavailable)
        probe = path == "/ready"
        query = urlencode(params)
        if not probe and not contract.valid_query(self.platform, path, query):
            raise CollectionError("invalid_request_path")
        budget = self.budget
        budget.check_time()
        request_id = str(uuid4())
        started = time.monotonic()
        timeout = min([3 if probe else 45] + [max(.001, b.deadline-started)
            for b in (budget, budget.parent) if b and b.deadline is not None])
        endpoint = "ready" if probe else request_endpoint(path)
        attempt = getattr(budget, "attempt", 1)
        job, run = getattr(budget,"job_id",None), getattr(budget,"run_id",None)
        status, code, observed, build = None, "", "unknown", "unknown"
        upstream = None
        try:
            headers = {"Accept":"application/json", "Authorization":"Bearer "+(self._recovery_token or credential(self.platform)),
                "X-Request-ID":request_id, "X-Bounced-Attempt":str(attempt),
                "X-Bounced-Timeout-Ms":str(max(1, int(timeout*1000)-100))}
            if job and run:
                headers.update({"X-Bounced-Job":job, "X-Bounced-Run":run})
            maximum = 2048 if probe else MAX_BODY
            budget.take()
            task_id = contract.trace_id(getattr(budget,"task_id",None))
            if task_id and self.log:
                # Emit before I/O so a killed process leaves an exact request to investigate.
                budget.service_stats["last_request_id"] = request_id
                print(json.dumps(dict(time=contract.utc(),event="scraper_request_started",level="info",
                    service="coordinator",platform=self.platform,endpoint=endpoint,task_id=task_id,
                    request_id=request_id,job_id=job,run_id=run,attempt=attempt))+"\n",end="",flush=True)
            status, response, raw = exchange(self.backend.origin, path+("?"+query if query else ""),
                                              headers, timeout, maximum)
            observed = contract.revision(response.get("X-Bounced-revision"))
            build = contract.revision(response.get("X-Bounced-build"))
            if response.get("X-Request-ID") != request_id:
                raise CollectionError("service_trace_mismatch")
            if response.get("X-Bounced-platform") != self.platform:
                raise CollectionError("service_wrong_provider")
            if (response.get("X-Bounced-contract") != contract.VERSION
                    or response.get("X-Bounced-build") != build):
                raise CollectionError("service_contract_mismatch")
            if observed != self.backend.revision:
                raise CollectionError("service_wrong_revision")
            if self.build is not None and build != self.build:
                raise CollectionError("service_build_changed")
            self.build = build
            reported = response.get("X-Bounced-Upstream-Status", "")
            if len(reported)==3 and reported.isascii() and reported.isdigit() and 100 <= int(reported) < 600:
                upstream = int(reported)
            if len(raw) > maximum or 300 <= status < 400:
                raise CollectionError("invalid_service_response")
            try:
                payload = json.loads(raw)
            except (ValueError, RecursionError):
                raise CollectionError("invalid_service_response") from None
            if not isinstance(payload, dict):
                raise CollectionError("invalid_service_response")
            if status != 200 or payload.get("error") or payload.get("error_code"):
                budget.retry_after = max(budget.retry_after, retry_after(response.get("Retry-After")))
                error = payload.get("error_code")
                if status == 401 and error not in ("provider_login_required", "provider_blocked"):
                    raise CollectionError("service_unauthorized")
                if status == 429 or error == "provider_rate_limited":
                    raise CollectionError("http_429")
                if isinstance(error, str) and error in contract.ERRORS and error != "invalid_service_response":
                    raise CollectionError(error)
                if status in {400,404,410}:
                    raise CollectionError(f"http_{status}")
                raise CollectionError("invalid_service_response")
            if probe and payload != {"status":"ok", "platform":self.platform, "revision":observed,
                                      "contract":contract.VERSION, "build":build}:
                raise CollectionError("service_contract_mismatch")
            return payload
        except CollectionError as exc:
            code = safe_error_code(exc)
            if code in UNAVAILABLE | IDENTITY or code in {"provider_blocked","provider_login_required","http_429"}:
                self.unavailable = code
            exc.endpoint = endpoint
            exc.private = True
            raise
        finally:
            elapsed = time.monotonic()-started
            budget.fetch_seconds += elapsed
            event = dict(time=contract.utc(), event="scraper_request", level="error" if code else "info",
                         service="coordinator", platform=self.platform, revision=observed,
                         build=contract.revision(os.getenv("RAILWAY_GIT_COMMIT_SHA")), service_build=build,
                         endpoint=endpoint, request_id=request_id, task_id=getattr(budget,"task_id",None), job_id=job, run_id=run, attempt=attempt,
                         elapsed_ms=round(elapsed*1000), status=status, upstream_status=upstream,
                         error_code=code, category=contract.category(code))
            if self.log:
                print(json.dumps(event)+"\n",end="",flush=True)
            stats = budget.service_stats
            if probe:
                stats.update(probe_at=event["time"], probe_request_id=request_id, probe_error=code, observed_revision=observed, service_build=build)
            else:
                stats["calls"] += 1
                stats["elapsed_ms"] += event["elapsed_ms"]
            if code:
                stats["failures"].append({key:event[key] for key in (
                    "endpoint","request_id","error_code","status","upstream_status","elapsed_ms","time","attempt")})
                stats["failures"] = stats["failures"][-5:]


def check_remote(platforms):
    for platform in sorted(platforms):
        try:
            PrivateClient(platform, Budget(1, seconds=4)).get("/ready")
        except CollectionError:
            return False
    return True
