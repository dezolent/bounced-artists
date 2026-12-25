"""Private wire contract. Standard library only, shared by the two interpreters."""
from datetime import datetime, timezone
import re
from urllib.parse import parse_qsl
from uuid import UUID

VERSION = "1"
ENVIRONMENT = {
    "instagram": ("INSTAGRAM_PROXY",), "tiktok": ("TIKTOK_PROXY",),
    "youtube": ("YOUTUBE_PROXY",), "spotify": ("SPOTIFY_PROXY",),
    "apple_music": ("APPLE_MUSIC_PROXY", "APPLE_MUSIC_TOKEN"),
    "soundcloud": ("SOUNDCLOUD_PROXY", "SOUNDCLOUD_CLIENT_ID"),
}
PLATFORMS = frozenset(key.replace("_", "-") for key in ENVIRONMENT)
HEALTH = {"/health", "/__bounced_health", "/ready", "/live"}
ERRORS = {"provider_login_required", "provider_blocked", "provider_upstream_error",
          "provider_internal_error", "service_unauthorized", "service_timeout",
          "service_busy", "invalid_service_response", "invalid_request", "provider_rate_limited"}
# Required parameters. Optional parameters end in '?'.
ROUTES = {
    "instagram": {"/users/profile": "user", "/users/posts": "user cursor?",
                  "/users/reels": "user cursor?", "/posts/details": "post"},
    "tiktok": {"/users/profile": "user", "/users/videos": "user sort cursor?",
               "/users/playlists": "user cursor?", "/playlists/details": "playlist",
               "/playlists/videos": "playlist cursor?", "/videos/details": "video",
               "/music/details": "music", "/music/videos": "music cursor?"},
    "spotify": {"/artists/details": "artist", "/artists/albums": "artist page limit",
                "/artists/discovered-on": "artist", "/artists/appears-on": "artist",
                "/albums/details": "album", "/albums/tracks": "album page limit",
                "/tracks/details": "track"},
    "apple-music": {"/artists/details": "artist country", "/artists/albums": "artist country type page limit",
                    "/albums/details": "album country", "/songs/details": "song country",
                    "/artists/top-songs": "artist country page limit", "/artists/music-videos": "artist country page",
                    "/artists/playlists": "artist country page"},
    "youtube": {"/channels/details": "channel", "/videos/details": "video",
                **{"/channels/" + key: "channel cursor?" for key in ("videos","shorts","live","playlists")}},
    "soundcloud": {"/users/details": "user", "/users/tracks": "user cursor?", "/users/playlists": "user page",
                   "/users/spotlight": "user", "/users/social-links": "user", "/tracks/details": "track"},
}


def selection(value):
    if not value:
        return frozenset()
    keys = [key.strip() for key in value.split(",")]
    if len(keys) != len(set(keys)) or not set(keys) <= PLATFORMS:
        raise ValueError("invalid_provider_selection")
    return frozenset(keys)


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def revision(value):
    return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value) else "unknown"


def trace_id(value):
    try:
        return str(UUID(value)) if isinstance(value, str) and len(value) == 36 else None
    except ValueError:
        return None


def valid_token(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_+./=-]{32,256}", value))


def valid_query(platform, path, query):
    schema = ROUTES[platform].get(path)
    if not schema or len(query) > 8192:
        return False
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=8)
    except ValueError:
        return False
    params = dict(pairs)
    fields = schema.split()
    if (len(params) != len(pairs) or not set(params) <= {k.rstrip("?") for k in fields}
            or any(k not in params for k in fields if not k.endswith("?"))):
        return False
    for key, value in pairs:
        pattern = {"user": r"[\w.-]{1,128}", "country": "[A-Z]{2}", "page": "[1-9][0-9]{0,2}|1000",
                   "limit": "100", "sort": "latest", "type": "all", "cursor": r"[^\x00-\x1f\x7f]{1,2048}"}.get(key, r"[\w-]{1,255}")
        if key == "channel":
            pattern = (r"https://www\.youtube\.com/(?:@|channel/|c/|user/)?[\w.-]{1,255}"
                       if path == "/channels/details" else r"[\w-]{1,255}")
        if not re.fullmatch(pattern, value) or value in {".", ".."} or (key == "cursor" and "://" in value):
            return False
    return True


def category(code):
    if code in {"batch_limit", "job_time_limit", "job_request_limit", "time_limit", "request_limit"}:
        return "continuation"
    if code in {"http_429", "provider_throttled", "provider_rate_limited"}:
        return "rate_limit"
    if code in {"provider_login_required", "provider_blocked", "http_401", "http_403"}:
        return "upstream_denial"
    if code in {"invalid_response_shape", "invalid_collection_shape", "invalid_json", "invalid_service_response"}:
        return "invalid_response"
    if code.startswith("http_5") or code == "provider_upstream_error":
        return "upstream_error"
    return code or "ok"
