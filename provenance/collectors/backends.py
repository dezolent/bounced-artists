"""Trusted deployment configuration, separate from scraped URLs and credentials."""
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from .http import CollectionError

from deploy.scrapers.contract import PLATFORMS as SCRAPER_PLATFORMS


@dataclass(frozen=True)
class ScraperBackend:
    mode: str
    origin: str
    revision: str = ""

    @property
    def identity(self):
        return hashlib.sha256(f'{self.mode}\0{self.origin}\0{self.revision}'.encode()).hexdigest()


def bundled_instagram():
    return bundled_provider("instagram")


def bundled_provider(platform):
    """Match the pinned manifest used by the collection supervisor."""
    manifest = Path(__file__).resolve().parents[2] / "deploy/scrapers/sources.json"
    source = next(row for row in json.loads(manifest.read_text()) if row["platform"].replace("_", "-") == platform)
    return ScraperBackend("self_hosted", f"http://127.0.0.1:{source['port']}", source["revision"])


def scraper_mode():
    mode = os.environ.get('ARTIST_SCRAPER_MODE','hosted').strip().lower()
    if mode not in {'hosted','self_hosted'}:
        raise CollectionError('invalid_scraper_backend')
    return mode


def scraper_backend(platform, *, hosted=False):
    if platform == "spotify-audio-features":
        return ScraperBackend("rapidapi", "https://spotify-extended-audio-features-api.p.rapidapi.com")
    if platform not in SCRAPER_PLATFORMS:
        raise CollectionError('unsupported_platform')
    mode = "hosted" if hosted else scraper_mode()
    if mode == 'hosted':
        return ScraperBackend(mode,f'https://{platform}-scraper.omkar.cloud')
    remote, _ = topology()
    key = variable(platform, "URL")
    origin = os.environ.get(key,'').strip()
    if not origin:
        raise CollectionError('missing_scraper_url')
    try:
        parsed = urlsplit(origin)
        host = parsed.hostname or ''
        if (parsed.scheme not in {'http','https'} or not host or parsed.username or parsed.password
                or parsed.path not in {'','/'} or any(c in origin for c in ('?','#','\\'))
                or any(c.isspace() for c in origin) or parsed.port == 0):
            raise ValueError
        # HTTP is limited to the local runtime or a Railway private service.
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host == 'localhost'
        if not (loopback or re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?',host)):
            raise ValueError
        if platform in remote:
            if (not parsed.port or origin != f"http://scraper-{platform}.railway.internal:{parsed.port}"):
                raise ValueError
        elif not loopback or origin != f"http://{parsed.netloc}" or "@" in origin:
            raise ValueError
    except (ValueError,TypeError,UnicodeError):
        raise CollectionError('invalid_scraper_url') from None
    revision = os.environ.get(key.removesuffix('_URL') + '_REVISION','').strip()
    if (revision or platform in remote) and not re.fullmatch(r'[a-fA-F0-9]{40}',revision):
        raise CollectionError('invalid_scraper_backend')
    return ScraperBackend(mode,origin.rstrip('/'),revision.lower())


def catalog_enrichment_enabled():
    value = os.environ.get('ARTIST_SYNC_CATALOG_ENRICHMENT')
    if value is None:
        return scraper_mode() == 'self_hosted'
    if value.strip().lower() not in {'0','1','false','true'}:
        raise CollectionError('invalid_scraper_backend')
    return value.strip().lower() in {'1','true'}


def topology():
    from deploy.scrapers.contract import selection
    env = os.environ
    try:
        remote = selection(env.get("ARTIST_REMOTE_SCRAPERS"))
        fallback = selection(env.get("ARTIST_HOSTED_FALLBACK"))
        if not fallback <= remote or (remote and scraper_mode() != "self_hosted"):
            raise ValueError
    except ValueError:
        raise CollectionError("invalid_provider_selection") from None
    return remote, fallback


def variable(platform, name):
    return "ARTIST_SCRAPER_" + platform.replace("-", "_").upper() + "_" + name


def credential(platform):
    from deploy.scrapers.contract import valid_token
    value = os.environ.get(variable(platform, "TOKEN"), "")
    if not valid_token(value) or any(value == os.environ.get(variable(p, "TOKEN"))
                                     for p in SCRAPER_PLATFORMS if p != platform):
        raise CollectionError("service_unauthorized")
    return value
