"""Resume public social pages from durable list evidence, never returned URLs."""
import hashlib
import os
from datetime import date, datetime, timedelta, timezone

from provenance.models import SourceRecord, SyncJob
from .backends import scraper_mode
from .http import CollectionError


class Continuation(CollectionError):
    """Normal batch boundary. Must escape optional endpoint handlers."""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def recent_order(items, pending, window):
    """Stable within the logical window. Never discard undated or older content."""
    days = max(0, min(365, int(os.getenv("ARTIST_RECENT_DAYS", "28"))))
    def priority(index):
        row = items[int(index)]
        value = row.get("published_at") or row.get("created_at") or row.get("uploaded_at")
        try:
            if type(value) is int:
                day = datetime.fromtimestamp(value, timezone.utc).date()
            else:
                day = date.fromisoformat(value[:10])
        except (ValueError, TypeError, OverflowError, OSError):
            day = None
        if days and day and 0 <= (window-day).days < days:
            return (0, -day.toordinal(), int(index))
        return (1, 0, int(index))
    return sorted(pending, key=priority)


class Progress:
    def __init__(self, job, fingerprint, now, *, force=False, queued=False):
        self.job = job
        self.fingerprint = fingerprint
        profile = job.cursor_json.get("profile_link_id")
        self.bound = f"{job.pk}:{profile}:{job.connection_id}:{fingerprint}"
        state = job.cursor_json.get("continuation", {})
        if (force or state.get("identity") != self.bound or
                not now.date()-timedelta(days=6) <= date.fromisoformat(state["window"]) <= now.date()):
            state = {"identity": self.bound, "window": now.date().isoformat(), "branches": {}, "processed": 0}
        self.state = state
        self.start = state["processed"]
        self.errors = 0
        self.pages = 0
        self.pages_completed = 0
        self.max_pages = max(1, min(100, int(os.getenv("ARTIST_SYNC_BATCH_PAGES", "5" if queued else "50"))))
        self.max_items = max(1, min(2000, int(os.getenv("ARTIST_SYNC_BATCH_ITEMS", "75" if queued else "750"))))

    @property
    def advanced(self):
        return self.state["processed"] > self.start or self.pages_completed > 0

    def save(self):
        self.job.cursor_json["continuation"] = self.state
        jobs = SyncJob.objects.filter(pk=self.job.pk, lease_token=self.job.lease_token, enabled=True)
        if self.job.lease_token:
            from django.utils import timezone
            jobs = jobs.filter(lease_until__gt=timezone.now())
        if not jobs.update(cursor_json=self.job.cursor_json):
            raise Continuation("job_paused")

    def check(self):
        if self.state["processed"] - self.start >= self.max_items:
            raise Continuation("batch_limit")

    def items(self, branch, items):
        # The outer generator requests another item only after all yielded rows
        # for this one have committed. Interrupted writes therefore replay safely.
        for index in recent_order(items, branch["pending"], date.fromisoformat(self.state["window"])):
            self.check()
            errors = self.errors
            yield items[int(index)]
            if self.errors == errors:
                del branch["pending"][index]
                self.state["processed"] += 1
                if self.state["processed"] % 10 == 0:
                    self.save()

    def discover(self, fetch, endpoint, path, locator, key, params):
        branch = self.state["branches"].setdefault(f"{endpoint}:{locator}", {"page":1, "seen":[]})
        while not branch.get("done"):
            self.check()
            if self.pages >= self.max_pages:
                raise Continuation("batch_limit")
            self.pages += 1
            page = branch["page"]
            if page > 1000:
                raise CollectionError("pagination_limit")
            token = branch.get("cursor")
            if "pending" in branch:
                response = SourceRecord.objects.filter(sync_run__sync_job=self.job,
                    sync_run__counts_json__profile_fingerprint=self.fingerprint,
                    organization_id=self.job.connection.organization_id, service_id=self.job.connection.service_id,
                    collector="omkar", object_type=endpoint, external_id=f"{locator}:{page}",
                    payload_hash=branch["hash"]).values_list("payload_json", flat=True).first()
                if response is None:
                    raise CollectionError("missing_page_evidence")
            else:
                try:
                    response = fetch(path, **params, **({"cursor": token} if token else {}))
                except CollectionError as exc:
                    if token and str(exc) in {"http_400", "http_404", "http_410"}:
                        raise CollectionError("expired_pagination_cursor") from None
                    raise
            items = response.get(key) if isinstance(response, dict) else None
            if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
                raise CollectionError("invalid_collection_shape")
            # Validation by the provider adapter precedes the list receipt.
            signature = digest("|".join(str(item.get("id")) for item in items))
            if items and signature == branch.get("previous"):
                raise CollectionError("non_advancing_page")
            yield page, response, self._pending(branch, items)
            if branch.get("pending"):
                return  # A failed detail stays pending. Other endpoints may proceed.
            next_token = response.get("next_cursor")
            # The pinned Instagram web Reels tab exposes the first page only.
            # Keep its counters and report limited coverage across later retries.
            if (endpoint == "users-reels" and page == 1 and items and
                    response.get("has_more") is True and "next_cursor" in response and
                    next_token is None and not response.get("next") and scraper_mode() == "self_hosted"):
                self.state.setdefault("provider_limits", {})[endpoint] = {
                    "returned": len(items), "reported_total": None,
                }
            elif not next_token and (response.get("has_more") or response.get("next")):
                raise CollectionError("missing_pagination_cursor")
            total = response.get("total_count")
            if not next_token and type(total) is int and total > branch.get("returned",0)+len(items):
                raise CollectionError("missing_pagination_cursor")
            if next_token:
                if not isinstance(next_token, str) or not next_token.strip() or len(next_token) > 2048 or digest(next_token) in branch["seen"]:
                    raise CollectionError("repeated_pagination_cursor")
                if not items:
                    raise CollectionError("non_advancing_page")
                branch["seen"].append(digest(next_token))
            branch.pop("pending", None)
            branch.pop("hash", None)
            branch.update(page=page+1, cursor=next_token, done=not next_token,
                          previous=signature, returned=branch.get("returned",0)+len(items))
            self.save()
            self.pages_completed += 1

    def _pending(self, branch, items):
        if "pending" not in branch:
            branch.update(hash=self.last_hash, pending={str(i):str(row.get("id", ""))[:255]
                                                        for i,row in enumerate(items)})
            self.save()
        yield from self.items(branch, items)

    def music(self, identifiers):
        completed = self.state.setdefault("completed_music", [])
        for music_id in identifiers:
            if music_id in completed:
                continue
            self.check()
            errors = self.errors
            yield music_id
            if errors == self.errors:
                completed.append(music_id)
                self.state["processed"] += 1
                self.save()


def social_pages(fetch, endpoint, path, locator, key, params):
    from .providers import pages
    progress = getattr(fetch, "progress", None)
    if isinstance(progress, Progress):
        yield from progress.discover(fetch, endpoint, path, locator, key, params)
    else:
        yield from pages(lambda **p: fetch(path, **p), key, cursor=True, **params)
