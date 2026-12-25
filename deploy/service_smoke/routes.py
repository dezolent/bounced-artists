"""Synthetic Bottle routes, mounted only in an internal Docker network."""
import os
from pathlib import Path
import time
import bottle

assert not any(k in os.environ for k in ("DATABASE_URL","CELERY_BROKER_URL","SCRAPER_TOKEN",
    "DJANGO_SECRET_KEY","OMKAR_API_KEY","SCRAPER_PREVIOUS_TOKEN","SPOTIFY_CLIENT_SECRET"))


def call(*args):
    raise AssertionError


@bottle.get("/<path:path>")
def fixture(path):
    request = bottle.request
    assert not any(k.lower().startswith(("x-","authorization","cookie")) for k in request.headers)
    print("PRIVATE_FIXTURE_BODY",flush=True)
    q = request.query
    if path in {"users/posts","users/videos"} and Path("/control/outage").exists():
        bottle.response.status = 502
        return {"error":"PRIVATE_FIXTURE_BODY","error_code":"provider_upstream_error"}
    if q.user == "slow":
        time.sleep(4)
    if q.user == "malformed":
        return "PRIVATE_FIXTURE_BODY"
    if q.user in {"outage", "limited", "denied"}:
        bottle.response.status = {"limited":429,"outage":502,"denied":403}[q.user]
        if q.user == "limited":
            bottle.response.set_header("Retry-After","120")
        return {"error":"PRIVATE_FIXTURE_BODY", "error_code":{"outage":"provider_upstream_error",
            "limited":"provider_rate_limited","denied":"provider_login_required"}[q.user]}
    if path == "posts/details" and q.post == "p2" and Path("/control/interrupt").exists():
        Path("/control/inflight").touch()
        time.sleep(30)
    profile = {"id":"42","username":"collector","is_private":False,"follower_count":9}
    return {
        "users/profile":profile, "users/details":profile,
        "artists/details":{"id":"123", "stats":{"followers":4}}, "artists/discovered-on":{"results":[]},
        "artists/appears-on":{"results":[]}, "artists/albums":{"results":[], "albums":[]},
        "artists/top-songs":{"songs":[]}, "artists/playlists":{"playlists":[]},
        "artists/music-videos":{"music_videos":[]}, "users/tracks":{"tracks":[]},
        "users/playlists":{"playlists":[]}, "users/spotlight":{"tracks":[]}, "users/social-links":{"links":[]},
        "channels/details":{"channel":{"id":"channel","subscriber_count":9}},
        "channels/videos":{"videos":[{"id":"yt"}]}, "channels/shorts":{"shorts":[]},
        "channels/live":{"videos":[]}, "channels/playlists":{"playlists":[]},
        "users/posts":{"posts":[{"id":str(n),"code":"p"+str(n)} for n in (1,2,3)]},
        "users/reels":{"reels":[{"id":"4","code":"p4"}],"has_more":True,"next_cursor":None},
        "posts/details":{"id":q.post[1:],"code":q.post,"stats":{"like_count":12}},
        "users/videos":{"videos":[{"id":"tt","author":profile}]},
        "videos/details":{"id":q.video,"author":profile,"is_private":False,
                          "stats":{"play_count":11},"video":{"id":q.video,"view_count":5}},
    }[path]
