"""Read only the configured customer's public sitemap on an editor's request."""
from http.client import HTTPException, HTTPSConnection
import re
import time
from urllib.parse import urlsplit
from xml.etree import ElementTree

from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

from artists.customer_workspaces import WORKSPACE_WEBSITES, collection_artists
from publishing.models import Website
from .access import artist_for, require_editor
from .querysets import scoped


MAX_BYTES = 1_048_576
TIMEOUT = 5
STREAM_PATH = re.compile(r"/stream/(?:albums/)?[a-zA-Z0-9_-]{1,200}/?")
NAMESPACE = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


class DiscoveryError(Exception):
    """Only static, actionable errors are shown to the editor."""


def discovery_site(artist):
    origin = WORKSPACE_WEBSITES.get(artist.bootstrap_key)
    if not origin:
        return None
    return Website.objects.filter(
        artist=artist, organization_id=artist.organization_id, archived_at__isnull=True,
        artist__in=collection_artists(), domain=urlsplit(origin).hostname,
    ).only("pk", "domain").first()


def parse_paths(data, origin):
    try:
        xml = data.decode("utf-8-sig")
        if "<!DOCTYPE" in xml or "<!ENTITY" in xml or "\x00" in xml:
            raise ValueError
        root = ElementTree.fromstring(xml)
    except (ValueError, ElementTree.ParseError):
        raise DiscoveryError("The website returned an invalid sitemap.") from None
    if root.tag not in {"urlset", NAMESPACE + "urlset"}:
        raise DiscoveryError("The website did not return a list of page URLs.")
    ns = NAMESPACE if root.tag.startswith("{") else ""
    paths = set()
    for loc in root.iterfind(f"{ns}url/{ns}loc"):
        url = (loc.text or "").strip()
        if not url.startswith(origin):
            continue
        path = "/" + url[len(origin):]
        if STREAM_PATH.fullmatch(path):
            paths.add(path)
    if not paths:
        raise DiscoveryError("No song or album fanlinks were found in the website sitemap.")
    return sorted(paths)


def website_paths(workspace_key):
    # Never connect to a submitted domain/path, a redirect, or a sitemap entry.
    origin = WORKSPACE_WEBSITES[workspace_key]
    connection = HTTPSConnection(urlsplit(origin).hostname, timeout=TIMEOUT)
    deadline = time.monotonic() + TIMEOUT
    try:
        connection.request("GET", "/sitemap.xml", headers={
            "User-Agent": "BouncedArtists/1.0 (fanlink discovery)",
            "Accept": "application/xml,text/xml",
        })
        with connection.getresponse() as response:
            if response.status != 200:
                raise DiscoveryError(f"The website returned HTTP {response.status} for its sitemap.")
            data = bytearray()
            while len(data) <= MAX_BYTES:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                part = response.read1(min(65536, MAX_BYTES + 1 - len(data)))
                if not part:
                    break
                data.extend(part)
            if len(data) > MAX_BYTES:
                raise DiscoveryError("The sitemap exceeds the 1 MiB limit.")
            if response.length:
                raise DiscoveryError("The website returned an incomplete sitemap.")
    except (OSError, HTTPException):
        raise DiscoveryError("The website sitemap could not be reached. Try again later.") from None
    finally:
        connection.close()
    return parse_paths(data, origin)


@login_required
@require_POST
def discover(request, artist_id):
    from .views import context

    artist = artist_for(request.user, artist_id)
    require_editor(request.user, artist)
    site = discovery_site(artist)
    if not site or request.POST.get("website") != str(site.pk):
        raise Http404
    picker = request.headers.get("Accept") == "application/json"
    try:
        paths = website_paths(artist.bootstrap_key)
    except DiscoveryError as error:
        if picker:
            return JsonResponse({"error": str(error)}, status=502)
        return render(request, "portal/fanlink_paths.html", context(
            request, artist, resource_name="fanlinks", site=site, error=str(error),
        ), status=502)
    if picker:
        return JsonResponse({"paths": paths})

    links = scoped(request.user, artist, "fanlinks", write=True).filter(website=site).select_related("website")
    current = {link.resolved_path: link for link in links.order_by("title", "pk")}
    matched = [current[path] for path in paths if path in current]
    available = [path for path in paths if path not in current]
    found = set(paths)
    missing = [link for path, link in current.items() if path not in found]
    return render(request, "portal/fanlink_paths.html", context(
        request, artist, resource_name="fanlinks", site=site, matched=matched,
        missing=missing, available=available, total=len(paths),
    ))
