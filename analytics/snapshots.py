"""Postgres is authoritative. Only data, never URLs or controls, goes to Redis."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
import json
import logging
from types import SimpleNamespace
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from redis import Redis, RedisError
from redis.backoff import NoBackoff
from redis.retry import Retry

from artists.customer_workspaces import collection_artists
from portal.access import artists_for
from portal.audio_presentation import artist_audio
from portal.dashboard import dashboard_data, present_dashboard
from .models import DashboardSnapshot

VERSION = 1
logger = logging.getLogger(__name__)
# Internal computation uses only the same artist-granted read paths as the portal.
BUILDER = SimpleNamespace(is_staff=True, is_active=True, is_authenticated=True)


def scope(artist):
    return f"{artist.organization_id}:{artist.pk}" if artist else "bounced-studio:portfolio"


def encode(value):
    if isinstance(value, (datetime, date, UUID, Decimal)):
        return {"$"+type(value).__name__: str(value)}
    raise TypeError(type(value).__name__)


def decode(obj):
    if len(obj) == 1:
        key = next(iter(obj))
        converter = {"$Decimal": Decimal, "$UUID": UUID, "$date": date.fromisoformat,
                     "$datetime": datetime.fromisoformat}.get(key)
        if converter:
            return converter(obj[key])
    return obj


def project(artist):
    anchor = artist or collection_artists().first()
    if not anchor:
        raise ValueError("No active portfolio")
    data = dashboard_data(BUILDER, anchor, portfolio=artist is None)
    for platform in data["platforms"]:
        # The template only needs available metrics.
        platform["metrics"] = {k:v for k,v in platform["metrics"].items() if v["value"] is not None}
    data["artist_summaries"] = [{"id": row["artist"].pk, "metrics": row["metrics"]}
                                for row in data["artist_summaries"]]
    if artist:
        data["audio"] = artist_audio(BUILDER, artist)
    return json.loads(json.dumps(data, default=encode, sort_keys=True, allow_nan=False))


def request_refresh(artist):
    row, _ = DashboardSnapshot.objects.get_or_create(scope=scope(artist))
    return row


def rebuild(artist):
    from django.db import transaction
    token = uuid4()
    with transaction.atomic():
        row = DashboardSnapshot.objects.select_for_update().get(pk=request_refresh(artist).pk)
        DashboardSnapshot.objects.filter(pk=row.pk).update(build_token=token, dirty=True)
    if artist and row.history_days:
        from .reporting import rebuild_days
        last = timezone.localdate()
        rebuild_days(artist, last-timedelta(days=min(31, row.history_days)-1), last)
    data = project(artist)
    # A new builder or a committed input change fences this publication.
    return DashboardSnapshot.objects.filter(pk=row.pk, build_token=token).update(
        payload=data, version=VERSION, published_at=timezone.now(),
        dirty=False, revoked=False, build_token=None, history_days=0)


def needs_refresh(row):
    return (not row or row.version != VERSION or row.dirty or not row.published_at
            or row.published_at.date() < timezone.now().date())


def targets():
    yield from artists_for(BUILDER).order_by("pk").iterator(chunk_size=25)
    if collection_artists().exists():
        yield None


def refresh_pending(*, stats=None):
    failed = published = 0
    for artist in targets():
        row = DashboardSnapshot.objects.defer("payload").filter(scope=scope(artist)).first()
        if needs_refresh(row):
            try:
                if rebuild(artist):
                    published += 1
                else:
                    logger.warning("Dashboard changed during refresh for %s", scope(artist))
                    failed += 1
            except Exception as exc:
                logger.error("Dashboard refresh failed for %s (%s)", scope(artist), type(exc).__name__)
                failed += 1
    if stats is not None:
        stats["snapshot_refreshes"] = published
    return failed


@lru_cache(maxsize=2)
def cache(url):
    return Redis.from_url(url, socket_timeout=.035, socket_connect_timeout=.035,
                          retry=Retry(NoBackoff(), 0), decode_responses=True)


def read(user, artist):
    if artist:
        if not artists_for(user).filter(pk=artist.pk, organization_id=artist.organization_id).exists():
            raise PermissionDenied
    elif not (user.is_authenticated and user.is_active and user.is_staff):
        raise PermissionDenied
    row = DashboardSnapshot.objects.defer("payload").filter(scope=scope(artist)).first()
    if not row:
        request_refresh(artist)
        return None
    if row.revoked or row.version != VERSION or not row.published_at:
        return None
    key = f"ba:dash:{VERSION}:{row.scope}:{row.pk}:{row.published_at.isoformat()}"
    url = settings.DASHBOARD_CACHE_URL
    raw = None
    if url:
        try:
            raw = cache(url).get(key)
            if raw:
                data = json.loads(raw, object_hook=decode)
        except (RedisError, OSError, ValueError, TypeError):
            raw = url = None
    if not raw:
        payload = DashboardSnapshot.objects.filter(pk=row.pk, published_at=row.published_at,
            revoked=False, version=VERSION).values_list("payload",flat=True).first()
        if not payload:
            return None
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        data = json.loads(raw, object_hook=decode)
        if url:
            try:
                cache(url).setex(key, 120, raw)
            except (RedisError, OSError, ValueError):
                pass
    data["dirty"] = needs_refresh(row)
    return data


def presentation(user, artist, portfolio):
    single = read(user, artist)
    audio = single.pop("audio") if single else None
    data = read(user, None) if portfolio else single
    if data and portfolio:
        current = collection_artists().in_bulk()
        if {row["id"] for row in data["artist_summaries"]} != set(current):
            data = None
        else:
            for row in data["artist_summaries"]:
                row["artist"] = current[row.pop("id")]
    return present_dashboard(data, artist, portfolio=portfolio), audio
