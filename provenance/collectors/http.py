"""Bounded HTTP with fixed origins, safe errors and in-memory credentials."""
import base64
import json
import os
import random
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class CollectionError(Exception):
    """Only fixed, non-sensitive error codes may cross the collector boundary."""


PROVIDER_ERROR_CODES = frozenset({
    "provider_login_required", "provider_blocked", "provider_upstream_error", "provider_internal_error",
})

SAFE_ERROR_CODES = {
    "service_unauthorized", "service_timeout", "service_busy", "service_dns", "service_connection",
    "invalid_service_response", "service_wrong_revision", "service_wrong_provider", "service_contract_mismatch",
    "service_trace_mismatch", "service_build_changed", "unsafe_backend_switch", "invalid_provider_selection",
    "persistence_error", "invalid_request", "provider_rate_limited",
    "invalid_checkpoint", "checkpoint_evidence_mismatch", "invalid_social_rounds", "interrupted",
    "missing_page_evidence", "expired_pagination_cursor", "non_advancing_page", "batch_limit",
    "job_paused", "lease_lost", "provider_throttled", "shared_request_limit", "unexpected_collection_error",
    "request_limit", "invalid_request_limit", "invalid_job_limit", "invalid_request_path",
    "network_error", "invalid_json", "invalid_response_shape", "provider_error",
    "response_too_large", "rate_limit_wait_exceeded", "missing_omkar_credentials",
    "missing_spotify_credentials", "invalid_spotify_token_response", "invalid_object_id",
    "invalid_collection_shape", "missing_pagination_cursor", "repeated_pagination_cursor",
    "pagination_limit", "invalid_apple_storefront", "invalid_profile_url",
    "invalid_artist_profile", "invalid_channel_profile", "invalid_user_profile",
    "missing_album_tracks", "private_profile", "provider_collection_truncated", "job_request_limit",
    "profile_identity_mismatch", "video_identity_mismatch", "music_identity_mismatch",
    "invalid_scraper_backend", "missing_scraper_url", "invalid_scraper_url", "unsupported_platform", "provider_startup_unavailable",
    "invalid_catalog_seed", "catalog_identity_mismatch", "invalid_audio_features", "spotify_audio_features_access_unavailable", "missing_rapid_audio_credentials", "rapid_audio_provider_blocked",
    "playlist_identity_mismatch", "missing_privacy_status", "time_limit", "job_time_limit", "invalid_time_limit",
} | PROVIDER_ERROR_CODES


def safe_error_code(error):
    code = str(error)
    return code if code in SAFE_ERROR_CODES or re.fullmatch(r"http_[1-5][0-9]{2}", code) else "collection_error"


def retry_delay(attempt, retry_after=None):
    try:
        delay = max(2 ** attempt, float(retry_after)) if retry_after is not None else 2 ** attempt
    except (TypeError, ValueError):
        delay = 2 ** attempt
    if not 0 <= delay <= 30:
        raise CollectionError("rate_limit_wait_exceeded")
    return min(30, delay + random.uniform(0, 0.5))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Budget:
    def __init__(self, limit=1000, *, parent=None, seconds=None):
        if not 1 <= limit <= 100000:
            raise CollectionError("invalid_request_limit")
        self.limit = limit
        self.used = 0
        self.retry_after = 0
        self.retries = 0
        self.service_stats = {"calls":0, "elapsed_ms":0, "failures":[]}
        self.retry_seconds = 0.0
        self.fetch_seconds = 0.0
        self.reserve = None
        self.parent = parent
        if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds <= 86400):
            raise CollectionError("invalid_time_limit")
        self.deadline = time.monotonic() + seconds if seconds is not None else None

    def check_time(self):
        if self.parent is not None:
            self.parent.check_time()
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise CollectionError("job_time_limit" if self.parent is not None else "time_limit")

    def can_wait(self, seconds):
        now = time.monotonic()
        return all(not b or b.deadline is None or now + seconds < b.deadline for b in (self.parent, self))

    def wait(self, seconds):
        now = time.monotonic()
        for budget in (self.parent, self):
            if budget and budget.deadline is not None and now + seconds >= budget.deadline:
                raise CollectionError("job_time_limit" if budget.parent else "time_limit")
        time.sleep(seconds)
        self.retry_seconds += time.monotonic()-now

    def take(self):
        self.check_time()
        if self.used >= self.limit:
            raise CollectionError("job_request_limit" if self.parent is not None else "request_limit")
        if self.parent is not None:
            self.parent.take()
        if self.reserve:
            self.reserve()
        self.used += 1


REQUEST_ENDPOINTS = {
    "/api/token", "/artists/details", "/artists/discovered-on", "/artists/appears-on",
    "/artists/albums", "/albums/details", "/albums/tracks", "/tracks/details",
    "/users/details", "/users/tracks", "/users/playlists", "/users/spotlight",
    "/users/social-links", "/songs/details", "/artists/music-videos", "/artists/playlists",
    "/channels/details", "/channels/videos", "/channels/shorts", "/channels/live",
    "/channels/playlists", "/videos/details", "/users/profile", "/users/posts",
    "/users/reels", "/posts/details", "/artists/top-songs", "/users/videos",
    "/music/details", "/music/videos", "/playlists/videos", "/playlists/details",
    "/tracks/lyrics",
}
ENDPOINT_NAMES = {path.strip("/").replace("/", "-") for path in REQUEST_ENDPOINTS} | {"ready", "spotify-track", "spotify-audio-features", "musixmatch-track-lyrics", "request"}


def request_endpoint(path):
    if path == '/v1/audio-features':
        return 'spotify-audio-features'
    if path in REQUEST_ENDPOINTS:
        return path.strip("/").replace("/", "-")
    if re.fullmatch(r"/audio-features/[A-Za-z0-9]{22}", path):
        return "spotify-audio-features"
    if path.startswith("/tracks/") and path.count("/") == 2:
        return "spotify-track"
    return "request"


class JsonClient:
    def __init__(self, origin, headers=None, budget=None, *, provider_errors=False, max_attempts=3, cache_rate_limits=False, rapid_audio_errors=False):
        self.origin = origin
        self.headers = headers or {}
        self.budget = budget or Budget()
        self.opener = build_opener(ProxyHandler({}), NoRedirect()) if provider_errors else build_opener(NoRedirect())
        self.provider_errors = provider_errors
        self.rapid_audio_errors = rapid_audio_errors
        self.cache_rate_limits = cache_rate_limits
        self.max_attempts = max_attempts
        self.unavailable_endpoints = {}

    def request(self, path, params=None, data=None):
        started, waited = time.monotonic(), self.budget.retry_seconds
        try:
            return self._request(path, params, data)
        except CollectionError as exc:
            exc.endpoint = request_endpoint(path)
            exc.budget = self.budget
            raise
        finally:
            self.budget.fetch_seconds += max(0, time.monotonic()-started-(self.budget.retry_seconds-waited))

    def _request(self, path, params=None, data=None):
        # Neither scraped links nor pagination URLs are allowed to choose an origin.
        report = self.origin == "https://analyticsdata.googleapis.com" and re.fullmatch(r"/v1beta/properties/[0-9]+:runReport", path)
        if not report and (not path.startswith("/") or path.startswith("//") or any(c in path for c in (":", "?", "#", "\\"))):
            raise CollectionError("invalid_request_path")
        self.budget.check_time()
        if path in self.unavailable_endpoints:
            raise CollectionError(self.unavailable_endpoints[path])
        url = self.origin + path
        if params:
            url += "?" + urlencode(params)
        for attempt in range(self.max_attempts):
            self.budget.take()
            if attempt:
                self.budget.retries += 1
            request = Request(url, data=data, headers={"Accept": "application/json", **self.headers})
            try:
                with self.opener.open(request, timeout=45) as response:
                    raw = response.read(16 * 1024 * 1024 + 1)
                if len(raw) > 16 * 1024 * 1024:
                    raise CollectionError("response_too_large")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise CollectionError("invalid_response_shape")
                if result.get("error") or result.get("code") in {"quota_exceeded", "invalid_api_key", "missing_api_key", "subscription_expired"}:
                    raise CollectionError("provider_error")
                return result
            except HTTPError as exc:
                retry_after = (exc.headers or {}).get("Retry-After")
                code = ""
                try:
                    if self.provider_errors or (self.rapid_audio_errors and exc.code == 403):
                        # Only our private route adapter emits these fixed codes.
                        # Never copy a provider error body/message into receipts.
                        body = json.loads(exc.read(4097))
                        candidate = body.get("error_code") if isinstance(body, dict) else None
                        if self.provider_errors and isinstance(candidate, str) and candidate in PROVIDER_ERROR_CODES:
                            code = candidate
                        if self.rapid_audio_errors and isinstance(body, dict):
                            detail = body.get('body', body)
                            if (isinstance(detail, dict) and detail.get('error_code') == 1010 and
                                detail.get('cloudflare_error') is True and detail.get('zone') == 'api.musicae.io' and
                                detail.get('error_name') == 'browser_signature_banned'):
                                code = 'rapid_audio_provider_blocked'
                except (ValueError, UnicodeError, OSError):
                    pass
                finally:
                    exc.close()
                if code in {"provider_login_required", "provider_blocked"}:
                    # Upstream already exhausted its retries. Repeating this
                    # surface for every catalog item cannot fix a login/IP gate.
                    self.unavailable_endpoints[path] = code
                if code and code != "provider_upstream_error":
                    raise CollectionError(code) from None
                if retry_after:
                    from email.utils import parsedate_to_datetime
                    try:
                        wait = int(retry_after) if retry_after.isdigit() else int(parsedate_to_datetime(retry_after).timestamp()-time.time())+1
                    except (TypeError, ValueError, OverflowError):
                        wait = 0
                    if wait > 0 and (wait > 5 or not self.budget.can_wait(wait+0.5) or
                                     attempt+1 == self.max_attempts or self.budget.used >= self.budget.limit or
                                     (self.budget.parent and self.budget.parent.used >= self.budget.parent.limit)):
                        self.budget.retry_after = max(self.budget.retry_after, wait)
                        self.unavailable_endpoints[path] = code or f"http_{exc.code}"
                        raise CollectionError(self.unavailable_endpoints[path]) from None
                    retry_after = wait
                if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < self.max_attempts:
                    self.budget.wait(retry_delay(attempt, retry_after))
                    continue
                if exc.code == 429 and self.cache_rate_limits:
                    self.unavailable_endpoints[path] = 'http_429'
                raise CollectionError(code or f"http_{exc.code}") from None
            except (URLError, TimeoutError, OSError):
                if attempt + 1 < self.max_attempts:
                    self.budget.wait(retry_delay(attempt))
                    continue
                raise CollectionError("network_error") from None
            except (ValueError, UnicodeError):
                raise CollectionError("invalid_json") from None

    def get(self, path, **params):
        return self.request(path, params)


def omkar_client(platform, budget):
    from .backends import scraper_backend, topology
    backend = scraper_backend(platform, hosted=getattr(budget, "hosted_fallback", False))
    if backend.mode not in {"hosted", "self_hosted"}:
        raise CollectionError("unsupported_platform")
    if backend.mode == "self_hosted":
        if platform in topology()[0] or os.environ.get("ARTIST_SCRAPER_CONTRACT"):
            from .private import PrivateClient
            client = PrivateClient(platform, budget)
            client.get("/ready")
            return client.get
        return JsonClient(backend.origin, {}, budget, provider_errors=True,
            cache_rate_limits=platform in {'youtube', 'instagram', 'tiktok'}).get
    key = os.environ.get("OMKAR_API_KEY")
    if not key:
        raise CollectionError("missing_omkar_credentials")
    return JsonClient(backend.origin, {"API-Key": key}, budget,
        cache_rate_limits=platform in {'youtube', 'instagram', 'tiktok'}).get


def rapid_audio_client(budget):
    host = 'spotify-extended-audio-features-api.p.rapidapi.com'
    configured = os.environ.get('X-RapidAPI-Host', os.environ.get('X_RAPIDAPI_HOST', ''))
    key = os.environ.get('X-RapidAPI-Key', os.environ.get('X_RAPIDAPI_KEY', ''))
    if configured != host or not key:
        raise CollectionError('missing_rapid_audio_credentials')
    headers = {'X-RapidAPI-Host': host, 'X-RapidAPI-Key': key,
               'User-Agent': 'BouncedArtistsDailySync/1.0'}
    return JsonClient('https://' + host, headers, budget, max_attempts=1, rapid_audio_errors=True).get


class SpotifyClient:
    def __init__(self, budget):
        self.budget = budget
        self.token = None
        self.expires = 0
        self.api_client = JsonClient("https://api.spotify.com/v1", budget=budget)

    def get(self, path, **params):
        if not self.token or time.monotonic() >= self.expires:
            client_id = os.environ.get("SPOTIFY_CLIENT_ID")
            secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
            if not client_id or not secret:
                raise CollectionError("missing_spotify_credentials")
            basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
            response = JsonClient("https://accounts.spotify.com", {
                "Authorization": "Basic " + basic,
                "Content-Type": "application/x-www-form-urlencoded",
            }, self.budget).request("/api/token", data=b"grant_type=client_credentials")
            token, expiry = response.get("access_token"), response.get("expires_in")
            if not isinstance(token, str) or not isinstance(expiry, (int, float)) or expiry <= 0:
                raise CollectionError("invalid_spotify_token_response")
            self.token, self.expires = token, time.monotonic() + max(1, expiry - 60)
        if not path.startswith("/audio-features/"):
            params.setdefault("market", "US")
        self.api_client.headers["Authorization"] = "Bearer " + self.token
        return self.api_client.get(path, **params)
