"""Postgres is authoritative. Only data, never URLs or controls, goes to Redis."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils import timezone
from redis import Redis, RedisError
from redis.backoff import NoBackoff
from redis.retry import Retry

from artists.customer_workspaces import collection_artists
from catalog.brand_library import brand_logo
from portal.access import artists_for
from portal.audio_presentation import artist_audio
from portal.dashboard import dashboard_for
from .models import DashboardSnapshot

VERSION = 1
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
    data = dashboard_for(BUILDER, anchor, portfolio=artist is None)
    for key in ("all_url", "artist_url", "headline_cards"):
        data.pop(key)
    for platform in data["platforms"]:
        for key in ("logo_url", "insights_url", "stale", "display_metrics"):
            platform.pop(key)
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


def refresh_pending():
    failed = 0
    for artist in targets():
        row = DashboardSnapshot.objects.defer("payload").filter(scope=scope(artist)).first()
        if needs_refresh(row):
            try:
                rebuild(artist)
            except Exception:
                failed += 1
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
    from portal.dashboard import HEADLINES, LABELS
    single = read(user, artist)
    audio = single.pop("audio") if single else None
    data = read(user, None) if portfolio else single
    root = reverse("portal:overview")
    links = {"all_url": f"{root}?artist={artist.pk}&metrics_scope=all", "artist_url": f"{root}?artist={artist.pk}"}
    if data and portfolio:
        current = collection_artists().in_bulk()
        if {row["id"] for row in data["artist_summaries"]} != set(current):
            data = None
        else:
            for row in data["artist_summaries"]:
                pk = row.pop("id")
                row.update(artist=current[pk], url=f"{root}?artist={pk}", insights_url=reverse("portal:insights", args=[pk]))
    if not data:
        return dict(links, preparing=True, portfolio=portfolio), audio
    data.update(links, headline_cards=[data["headline"][code] for code in HEADLINES])
    for item in data["platforms"]:
        slug = item["slug"]
        item.update(insights_url=reverse("portal:insights", args=[artist.pk])+"?platform="+slug,
                    logo_url=brand_logo(slug, "social") or brand_logo(slug),
                    stale=bool(item["latest"] and item["latest"] < timezone.now()-timedelta(hours=48)),
                    display_metrics=[item["metrics"][k] for k in LABELS if k in item["metrics"]])
    return data, audio
