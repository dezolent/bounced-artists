"""Use the shipped Python 3.12 server, adapters, ports and health probes offline."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from scripts import self_hosted_sync as runtime

sources = json.loads(runtime.MANIFEST.read_text())
with TemporaryDirectory() as tmp:
    root = Path(tmp)
    for item in sources:
        name = item["platform"]
        folder = root / name
        folder.mkdir()
        for file in ("LICENSE", ".source-revision"):
            (folder/file).symlink_to(runtime.SOURCE_ROOT/name/file)
        (folder/name).mkdir()
        (folder/name/"fetch.py").touch()
        (folder/"routes.py").write_text("""
import bottle
import os
assert not any(k in os.environ for k in ("CELERY_BROKER_URL","DATABASE_URL","DJANGO_SECRET_KEY","DASHBOARD_CACHE_URL"))
def call(*args): pass
@bottle.get('/health')
def health(): return {"status":"ok"}
@bottle.get('/channels/details')
def details(): return {"channel":{"id":"offline","subscriber_count":10}}
@bottle.get('/channels/<kind>')
def listing(kind): return {"shorts":[], "videos":[], "playlists":[]}
""")
    sys.exit(runtime.run_runtime(sources, source_root=root, worker="cron" not in sys.argv))
