"""Private route boundary: safe errors and reuse of shared upstream lookups."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch


class UpstreamError(Exception):
    pass


class Blocked(UpstreamError):
    pass


class Gated(UpstreamError):
    pass


class ProviderAdapterTests(TestCase):
    def adapters(self):
        spec = importlib.util.spec_from_file_location('provider_adapters',
            Path(__file__).resolve().parents[2] / 'deploy/scrapers/adapters.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def routes(self):
        response = SimpleNamespace(status_code=200)
        def json_response(body, status=200):
            response.status_code = status
            return json.dumps(body)
        # The pinned Instagram call swallows transport exceptions into HTTP 500.
        def call(label, fn):
            try:
                return json_response(fn())
            except Exception as exc:
                return json_response({'error': str(exc)}, 500)
        return SimpleNamespace(call=call, response=response, json_response=json_response)

    def test_gate_is_machine_readable_and_exception_text_never_leaves_route(self):
        module = self.adapters()
        routes = self.routes()
        transport = SimpleNamespace(InstagramBlocked=Blocked, InstagramGated=Gated,
                                    InstagramUpstreamError=UpstreamError)
        with patch.object(module.importlib, 'import_module', return_value=transport):
            module.install('instagram', routes)
        for error, code in [(Gated('secret login URL'), 'provider_login_required'),
                            (Blocked('secret proxy URL'), 'provider_blocked'),
                            (UpstreamError('secret request URL'), 'provider_upstream_error'),
                            (RuntimeError('secret payload'), 'provider_internal_error')]:
            def fail():
                raise error
            result = json.loads(routes.call('users/posts', fail))
            self.assertEqual(result, {'error': code, 'error_code': code})
            self.assertNotIn('secret', json.dumps(result))
        self.assertEqual(json.loads(routes.call('users/reels', lambda: {'reels': []})), {'reels': []})

    def test_public_post_transport_recovery_excludes_denials_private_accounts_and_cursors(self):
        module = self.adapters()
        transport = SimpleNamespace(InstagramBlocked=Blocked, InstagramGated=Gated,
                                    InstagramUpstreamError=UpstreamError)
        user = {"username":"collector", "is_private":False}
        mobile = Mock(side_effect=UpstreamError("HTTP 502 on feed"))
        page = ([{"id":"1","code":"p1"}], None, False)
        web = Mock(return_value=page)
        users = SimpleNamespace(_app_posts=mobile, _web_posts=web)
        routes = self.routes()
        routes.get_posts = lambda: users._app_posts(user, None)
        with patch.object(module.importlib, "import_module", side_effect=[transport, users]):
            module.install("instagram", routes)
        self.assertEqual(routes.get_posts(), page)
        web.assert_called_once_with(user, None)
        for profile, cursor, error in (
            (user, "existing", UpstreamError("HTTP 502 on feed")),
            (dict(user, is_private=True), None, UpstreamError("HTTP 500 on feed")),
            (user, None, Gated("login")), (user, None, Blocked("HTTP 429")),
            (user, None, UpstreamError("invalid response")),
        ):
            mobile.side_effect = error
            with self.assertRaises(module.PublicPageDenied if isinstance(error, (Gated, Blocked)) else type(error)):
                users._app_posts(profile, cursor)
        self.assertEqual(web.call_count, 1)
        mobile.side_effect = UpstreamError("request failed: private text")
        web.return_value = ([], None, False)
        with self.assertRaises(UpstreamError):
            routes.get_posts()
        web.side_effect = Blocked("private message")
        denied = json.loads(routes.call("users/posts", routes.get_posts))
        self.assertEqual(denied, {"error":"provider_blocked", "error_code":"provider_blocked"})

    def test_public_numeric_flag_and_recovered_web_cursor_survive_a_new_process(self):
        transport = SimpleNamespace(InstagramBlocked=Blocked, InstagramGated=Gated,
                                    InstagramUpstreamError=UpstreamError)
        user = {"username":"collector", "is_private":0}
        mobile = Mock(side_effect=UpstreamError("HTTP 503 on feed"))
        web = Mock(side_effect=[([{"id":"1","code":"a"}], "next", True),
                                ([{"id":"2","code":"b"}], None, False)])
        def start():
            module = self.adapters()
            users = SimpleNamespace(_app_posts=mobile, _web_posts=web)
            module.install_instagram_posts(users, transport)
            return module, users
        module, users = start()
        _, cursor, more = users._app_posts(user, None)
        self.assertTrue(more)
        self.assertEqual(module.POST_READER.get(), "web_recovery")
        self.assertEqual(module.POST_FAILURE.get(), "server_error")
        module, users = start()
        self.assertEqual(users._app_posts(user, cursor), ([{"id":"2","code":"b"}], None, False))
        self.assertEqual(module.POST_READER.get(), "web")
        web.assert_called_with(user, "next")
        mobile.assert_called_once()
        for privacy in (True, None, "false", 1):
            with self.assertRaises(UpstreamError):
                users._app_posts(dict(user, is_private=privacy), cursor)
        self.assertEqual(web.call_count, 2)

    def test_unverified_pages_and_denials_do_not_resolve_as_success(self):
        module = self.adapters()
        transport = SimpleNamespace(InstagramBlocked=Blocked, InstagramGated=Gated,
                                    InstagramUpstreamError=UpstreamError)
        user = {"username":"collector", "is_private":False}
        mobile = Mock(side_effect=UpstreamError("could not parse JSON from secret"))
        web = Mock()
        users = SimpleNamespace(_app_posts=mobile, _web_posts=web)
        module.install_instagram_posts(users, transport)
        for page in [([], None, False), ([{}], None, False), ([{"id":"1","code":"x"}], None, True),
                     ([{"id":"1","code":"x"}], "https://invalid.example", True)]:
            web.return_value = page
            with self.assertRaises(UpstreamError):
                users._app_posts(user, None)
            self.assertEqual(module.POST_FAILURE.get(), "invalid_web_page")
        web.reset_mock()
        for error in [Gated("login"), Blocked("HTTP 429")]:
            mobile.side_effect = error
            with self.assertRaises(module.PublicPageDenied):
                # Match the pinned reader's exception handling, not just the inner call.
                try:
                    users._app_posts(user, None)
                except (Blocked, Gated):
                    users._web_posts(user, None)
        web.assert_not_called()

    def test_shared_lookup_reuse_is_bounded_and_does_not_cache_failures_or_mutations(self):
        module = self.adapters()
        calls = []
        def fetch(value):
            calls.append(value)
            if value == 'bad':
                raise UpstreamError('unavailable')
            return {'value': value, 'items': []}
        clock = [0]
        with patch.object(module.time, 'monotonic', side_effect=lambda: clock[0]):
            cached = module.memoize(fetch, maxsize=2, ttl=10)
            cached('one')['items'].append('modified')
            self.assertEqual(cached('one'), {'value': 'one', 'items': []})
            self.assertEqual(calls, ['one'])
            for _ in range(2):
                with self.assertRaises(UpstreamError):
                    cached('bad')
            cached('two')
            cached('three')
            cached('one')
            self.assertEqual(calls.count('one'), 2)
            clock[0] = 11
            cached('one')
            self.assertEqual(calls.count('one'), 3)

    def test_musixmatch_native_id_lookups_reuse_the_confirmed_spotify_result(self):
        module = self.adapters()
        calls = []
        def track_object(ref):
            calls.append(ref)
            return {'track_id': 77, 'track_spotify_id': 'spotify123'}
        lookup = SimpleNamespace(track_object=track_object)
        module.cache_musixmatch(lookup)
        first = lookup.track_object({'kind': 'spotify_id', 'value': 'spotify123'})
        first['track_id'] = 999
        second = lookup.track_object({'kind': 'track_id', 'value': 77})
        self.assertEqual(second['track_id'], 77)
        self.assertEqual(len(calls), 1)

    def test_lyrics_response_carries_cached_spotify_identity_without_detail_request(self):
        module = self.adapters()
        response = SimpleNamespace(status_code=200)
        calls = []
        def fetch(ref):
            calls.append(ref)
            return {'track_id': 77, 'track_spotify_id': 'spotify123'}
        lookup = SimpleNamespace(track_object=fetch)
        def get_lyrics(track):
            lookup.track_object(track)
            return {'track': {'id': 77}, 'has_lyrics': False, 'lyrics': None}
        def call(path, schema, fn, paginated):
            return json.dumps(fn(track={'kind': 'spotify_id', 'value': 'spotify123'}))
        routes = SimpleNamespace(call=call, response=response, json_response=lambda body, status: json.dumps(body))
        parsers = SimpleNamespace(track_from_api=lambda body: {'id': body['track_id'], 'external_ids': {'spotify_id': body['track_spotify_id']}})
        transport = SimpleNamespace(MusixmatchBlocked=Blocked, MusixmatchGated=Gated, MusixmatchUpstreamError=UpstreamError)
        def importer(name):
            return {'musixmatch.fetch': transport, 'musixmatch.lookup': lookup, 'musixmatch.parsers': parsers}[name]
        with patch.object(module.importlib, 'import_module', side_effect=importer):
            module.install('musixmatch', routes)
            body = json.loads(routes.call('/tracks/lyrics', None, get_lyrics, False))
        self.assertEqual(body['track']['external_ids'], {'spotify_id': 'spotify123'})
        self.assertEqual(len(calls), 1)
