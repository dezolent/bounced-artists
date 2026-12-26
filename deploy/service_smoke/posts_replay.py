"""Exercise the pinned Instagram Bottle route in a network-disabled test image."""
import json
from unittest.mock import Mock
from urllib.parse import urlencode
from wsgiref.util import setup_testing_defaults

import bottle
import routes
from instagram import fetch, users
from adapters import install, POST_FAILURE, POST_READER


def posts(cursor=None):
    params = {"user":"collector"}
    if cursor:
        params["cursor"] = cursor
    env = {"PATH_INFO":"/users/posts", "REQUEST_METHOD":"GET", "QUERY_STRING":urlencode(params)}
    setup_testing_defaults(env)
    POST_FAILURE.set(None)
    POST_READER.set(None)
    raw = b"".join(bottle.default_app()(env, lambda status, headers, exc_info=None: None))
    assert b"PRIVATE_FIXTURE_BODY" not in raw
    return json.loads(raw)


users.lookup = lambda user: {"pk":"42", "username":"collector", "is_private":0}
mobile = users._app_posts = Mock(side_effect=fetch.InstagramUpstreamError("HTTP 503 on feed"))
web = users._web_posts = Mock(side_effect=[
    ([{"id":"1","code":"abcd"}], "next", True), ([{"id":"2","code":"efgh"}], None, False)])
install("instagram", routes)
page = posts()
assert page["has_more"] is True and len(page["posts"]) == 1
assert POST_READER.get() == "web_recovery" and POST_FAILURE.get() == "server_error"
assert posts(page["next_cursor"])["posts"][0]["id"] == "2"
assert POST_READER.get() == "web" and POST_FAILURE.get() is None
assert mobile.call_count == 1
mobile.side_effect = fetch.InstagramGated("PRIVATE_FIXTURE_BODY")
assert posts()["error_code"] == "provider_login_required"
assert web.call_count == 2
print("PASS pinned Instagram route, web recovery, pagination and login denial")
