"""Small compatibility boundary around the pinned standalone scraper routes.

Keep upstream source intact. Reuse shared enrichment lookups and preserve its
exception taxonomy without exposing exception text or retrying login gates.
"""
from collections import OrderedDict
from copy import deepcopy
from functools import wraps
import importlib
import json
import threading
import time


class PublicPageDenied(Exception):
    """Keep a web denial out of the pinned mobile-to-web retry handler."""


def install_instagram_posts(users, transport):
    """Reuse the pinned public reader only on a failed first-page transport."""
    mobile = users._app_posts

    @wraps(mobile)
    def first_page(user, cursor):
        try:
            return mobile(user, cursor)
        except transport.InstagramUpstreamError as exc:
            # The pinned transport also uses subclasses for rate limits,
            # login requirements and invalid queries. Preserve those unchanged.
            if (type(exc) is not transport.InstagramUpstreamError or cursor or
                    user.get("is_private") is not False or not user.get("username") or
                    not str(exc).startswith(("request failed:", "HTTP 5"))):
                raise
            try:
                page = users._web_posts(user, None)
            except (transport.InstagramGated, transport.InstagramBlocked) as denial:
                raise PublicPageDenied() from denial
            # The web reader can return an empty list on a missing connection.
            # Do not overwrite a real upstream failure with an unverified empty feed.
            if not page[0]:
                raise
            return page

    users._app_posts = first_page


class memoize:
    def __init__(self, fn, *, maxsize=128, ttl=300):
        self.fn, self.maxsize, self.ttl = fn, maxsize, ttl
        self.entries = OrderedDict()
        self.lock = threading.RLock()

    def __call__(self, *args, **kwargs):
        key = json.dumps([args, kwargs], sort_keys=True)
        # The private server has four threads. Serialize shared misses as well
        # as hits so simultaneous enrichment calls cannot duplicate a fetch.
        with self.lock:
            now = time.monotonic()
            entry = self.entries.get(key)
            if entry and now < entry[0]:
                self.entries.move_to_end(key)
                return deepcopy(entry[1])
            self.entries.pop(key, None)
            result = self.fn(*args, **kwargs)
            self.remember(result, *args, **kwargs)
            return deepcopy(result)

    def remember(self, result, *args, **kwargs):
        with self.lock:
            key = json.dumps([args, kwargs], sort_keys=True)
            self.entries[key] = (time.monotonic() + self.ttl, deepcopy(result))
            self.entries.move_to_end(key)
            while len(self.entries) > self.maxsize:
                self.entries.popitem(last=False)


def cache_musixmatch(lookup):
    original = lookup.track_object

    @wraps(original)
    def fetch(ref):
        result = original(ref)
        native_id = result.get('track_id')
        if isinstance(native_id, int) and not isinstance(native_id, bool) and native_id > 0:
            # Retain both reference forms for the confirmed native identity.
            # The lyrics response can reuse this lookup without a second fetch.
            cached.remember(result, {'kind': 'track_id', 'value': native_id})
        return result

    cached = memoize(fetch)
    lookup.track_object = cached


def reported_status(exc):
    # Only an actual transport response supplies an HTTP status. Exception
    # strings and the adapter's own service status are never upstream evidence.
    if isinstance(exc, PublicPageDenied):
        exc = exc.__cause__
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if type(status) is int and 100 <= status < 600 else None


def install(platform, routes):
    if platform not in {'instagram', 'musixmatch', 'tiktok'}:
        return
    transport = importlib.import_module(platform + '.fetch')
    prefix = {'instagram': 'Instagram',
              'musixmatch': 'Musixmatch', 'tiktok': 'TikTok'}[platform]
    if platform == 'instagram' and hasattr(routes, 'get_posts'):
        install_instagram_posts(importlib.import_module('instagram.users'), transport)

    def classify(exc):
        if isinstance(exc, PublicPageDenied):
            exc = exc.__cause__
        for suffix, code in [('Gated', 'provider_login_required'),
                             ('Blocked', 'provider_blocked'),
                             ('UpstreamError', 'provider_upstream_error')]:
            cls = getattr(transport, prefix + suffix, None)
            if cls is not None and isinstance(exc, cls):
                return code
        return 'provider_internal_error'

    original = routes.call

    @wraps(original)
    def call(*args, **kwargs):
        code = upstream = None
        arguments = list(args)
        index = 1 if platform == 'instagram' else 2
        fn = arguments[index]

        def guarded(*a, **kw):
            nonlocal code, upstream
            try:
                result = fn(*a, **kw)
                if platform == 'musixmatch' and arguments[0] == '/tracks/lyrics' and isinstance(result, dict) and isinstance(result.get('track'), dict):
                    # The pinned lyrics route already resolved this exact reference.
                    # Reuse that cached raw object to retain its Spotify identity;
                    # track_summary omits external_ids and no details call is needed.
                    lookup = importlib.import_module('musixmatch.lookup')
                    parsers = importlib.import_module('musixmatch.parsers')
                    parsed = parsers.track_from_api(lookup.track_object(kw.get('track')))
                    if str(parsed.get('id')) == str(result['track'].get('id')):
                        result['track']['external_ids'] = parsed.get('external_ids')
                return result
            except Exception as exc:
                upstream = reported_status(exc)
                code = classify(exc)
                raise

        arguments[index] = guarded
        result = original(*arguments, **kwargs)
        status = routes.response.status_code
        if upstream and hasattr(routes.response, "set_header"):
            routes.response.set_header("X-Bounced-Upstream-Status", str(upstream))
        if status >= 400:
            # Retain validation/not-found status codes. Never return raw upstream
            # exception strings, which can contain proxy credentials or tokens.
            code = code if status >= 500 and code else f'http_{status}'
            return routes.json_response({'error': code, 'error_code': code}, status)
        return result

    routes.call = call
    if platform == 'musixmatch':
        cache_musixmatch(importlib.import_module('musixmatch.lookup'))
