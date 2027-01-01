"""Resume public social pages from durable list evidence, never returned URLs."""
import hashlib
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from django.db.models import Q

from provenance.models import SourceRecord, SyncJob
from .backends import scraper_mode
from .http import CollectionError


class Continuation(CollectionError):
    """Normal batch boundary. Must escape optional endpoint handlers."""


CHECKPOINT_ERRORS = {"invalid_checkpoint", "checkpoint_evidence_mismatch", "missing_page_evidence",
                     "expired_pagination_cursor", "repeated_pagination_cursor", "missing_pagination_cursor",
                     "non_advancing_page", "pagination_limit"}


def content_hash(payload):
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return digest(encoded)


def profile_scope(job):
    if not getattr(job, "_profile_binding", None):
        return Q()
    scope = Q(sync_run__counts_json__profile_binding=job._profile_binding)
    if job._legacy_window:
        # Only the validated pre-upgrade continuation can reuse unbound receipts.
        scope |= Q(sync_run__counts_json__profile_binding__isnull=True,
                   sync_run__counts_json__window=job._legacy_window)
    return scope


def validate_state(state):
    """Check the original unversioned shape as well as newly sealed checkpoints."""
    try:
        if not isinstance(state, dict) or not isinstance(state["identity"], str):
            raise ValueError
        if "owner" in state or "checksum" in state:
            if not state.get("owner") or state.get("checksum") != content_hash(
                    {k:v for k,v in state.items() if k != "checksum"}):
                raise ValueError
        if type(state["processed"]) is not int or state["processed"] < 0 or not isinstance(state["branches"], dict):
            raise ValueError
        for key in ("sounds", "completed_music"):
            values = state.get(key, [])
            if not isinstance(values, list) or any(not isinstance(v, str) or not v or len(v)>255 for v in values):
                raise ValueError
        if not isinstance(state.get("provider_limits", {}), dict):
            raise ValueError
        for name, branch in state["branches"].items():
            if not isinstance(branch, dict) or not all(name.partition(":")[::2]):
                raise ValueError
            page = branch["page"]
            if type(page) is not int or not 1 <= page <= 1001 or not isinstance(branch["seen"], list):
                raise ValueError
            if any(not re.fullmatch("[a-f0-9]{64}", value) for value in branch["seen"]):
                raise ValueError
            if type(branch.get("done", False)) is not bool or type(branch.get("returned", 0)) is not int:
                raise ValueError
            if branch.get("done"):
                if page == 1 or "pending" in branch or branch.get("cursor"):
                    raise ValueError
            elif page > 1:
                token = branch.get("cursor")
                if (not isinstance(token, str) or not token.strip() or len(token)>2048 or
                        len(branch["seen"]) != page-1 or digest(token) != branch["seen"][-1]):
                    raise ValueError
            elif branch.get("cursor") or branch["seen"]:
                raise ValueError
            if "pending" in branch or "hash" in branch:
                if not isinstance(branch["pending"], dict) or not re.fullmatch("[a-f0-9]{64}", branch["hash"]):
                    raise ValueError
            if "source_id" in branch:
                if "pending" not in branch or not isinstance(branch["source_id"], str):
                    raise ValueError
                UUID(branch["source_id"])
        return date.fromisoformat(state["window"])
    except (TypeError, ValueError, KeyError, IndexError):
        raise CollectionError("invalid_checkpoint") from None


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
    def __init__(self, job, fingerprint, now, *, force=False, queued=False, reviewed_checksum=None):
        self.job = job
        self.fingerprint = fingerprint
        self.self_hosted = scraper_mode() == "self_hosted"
        profile = job.cursor_json.get("profile_link_id")
        self.bound = f"{job.pk}:{profile}:{job.connection_id}:{fingerprint}"
        conn = job.connection
        self.owner = f"{conn.organization_id}:{conn.artist_id}:{conn.service_id}"
        self.state = {"identity":self.bound, "window":now.date().isoformat(), "branches":{}, "processed":0}
        self.invalid = False
        self.legacy_window = None
        if not force and "continuation" in job.cursor_json:
            prior = job.cursor_json["continuation"]
            try:
                window = validate_state(prior)
            except CollectionError:
                self.invalid = True
            else:
                if (prior["identity"] == self.bound and prior.get("owner", self.owner) == self.owner
                        and (now.date()-timedelta(days=6) <= window <= now.date()
                             or (reviewed_checksum and not queued and conn.service.slug == "instagram"
                                 and window < now.date() and prior.get("owner") == self.owner
                                 and reviewed_checksum == prior.get("checksum")))):
                    self.state = prior
                    if "owner" not in prior:
                        prior["legacy_receipts"] = True
                    if prior.get("legacy_receipts") is True:
                        self.legacy_window = prior["window"]
        if reviewed_checksum and self.state is not job.cursor_json.get("continuation"):
            self.invalid = True  # A reviewed attempt can never start a fresh window.
        self.start = self.state["processed"]
        self.page_to_save = None
        self.page_key = None
        self.replaying = False
        self.music_ids = set()
        self.errors = 0
        self.pages = 0
        self.pages_completed = 0
        self.pages_saved = 0
        self.max_pages = max(1, min(100, int(os.getenv("ARTIST_SYNC_BATCH_PAGES", "5" if queued else "50"))))
        self.max_items = max(1, min(2000, int(os.getenv("ARTIST_SYNC_BATCH_ITEMS", "75" if queued else "750"))))

    @property
    def advanced(self):
        return self.state["processed"] > self.start or self.pages_completed > 0 or self.pages_saved > 0

    def seal(self):
        if self.invalid:
            return
        self.state["owner"] = self.owner
        self.state.pop("checksum", None)
        self.state["checksum"] = content_hash(self.state)
        self.job.cursor_json["continuation"] = self.state

    def save(self):
        from django.db import transaction
        from provenance.leases import fence
        self.seal()
        with transaction.atomic():
            fence(self.job)
            SyncJob.objects.filter(pk=self.job.pk).update(cursor_json=self.job.cursor_json)

    def page_committed(self, payload_hash, source_id):
        """Called inside the evidence transaction, before the first detail request."""
        branch, items = self.page_to_save
        branch.update(hash=payload_hash, source_id=str(source_id),
                      pending={str(i):str(item.get("id", ""))[:255] for i,item in enumerate(items)})
        try:
            self.save()
        except Exception:
            # The enclosing source transaction will roll back.
            branch.pop("hash", None)
            branch.pop("source_id", None)
            branch.pop("pending", None)
            raise
        self.pages_saved += 1
        self.page_to_save = None

    def remaining(self):
        branches = self.state["branches"]
        return {
            "pending_items":sum(len(branch.get("pending", {})) for branch in branches.values()),
            "pending_branches":sum(not branch.get("done") for branch in branches.values()),
            "pending_music":len((self.music_ids | set(self.state.get("sounds", []))) -
                                set(self.state.get("completed_music", []))),
        }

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
        name = f"{endpoint}:{locator}"
        if endpoint not in {"tiktok-playlists-videos", "tiktok-music-videos"} and any(
                other.startswith(endpoint+":") and other != name for other in self.state["branches"]):
            raise CollectionError("checkpoint_evidence_mismatch")
        branch = self.state["branches"].setdefault(name, {"page":1, "seen":[]})
        while not branch.get("done"):
            self.check()
            page = branch["page"]
            if page > 1000:
                raise CollectionError("pagination_limit")
            token = branch.get("cursor")
            if "pending" in branch:
                # A page first observed today by yesterday's continuation can
                # be reused today. Bind the exact receipt to this window when
                # saving it. Older checkpoints instead identify the run window.
                evidence = (Q(pk=branch["source_id"]) if "source_id" in branch
                            else Q(sync_run__counts_json__window=self.state["window"]))
                response = SourceRecord.objects.filter(evidence, profile_scope(self.job), sync_run__sync_job=self.job,
                    sync_run__counts_json__profile_fingerprint=self.fingerprint,
                    organization_id=self.job.connection.organization_id, service_id=self.job.connection.service_id,
                    collector="omkar", parser_version="omkar-public-v1", object_type=endpoint, external_id=f"{locator}:{page}",
                    payload_hash=branch["hash"]).values_list("payload_json", flat=True).first()
                if response is None:
                    raise CollectionError("missing_page_evidence")
                if content_hash(response) != branch["hash"]:
                    raise CollectionError("checkpoint_evidence_mismatch")
            else:
                if self.pages >= self.max_pages:
                    raise Continuation("batch_limit")
                self.pages += 1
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
            self.replaying = "pending" in branch
            if self.replaying:
                expected = {str(i):str(item.get("id",""))[:255] for i,item in enumerate(items)}
                if any(index not in expected or expected[index] != value for index,value in branch["pending"].items()):
                    raise CollectionError("checkpoint_evidence_mismatch")
            else:
                self.page_to_save = (branch, items)
            self.page_key = (endpoint, f"{locator}:{page}")
            yield page, response, self.items(branch, items)
            if branch.get("pending"):
                return  # A failed detail stays pending. Other endpoints may proceed.
            next_token = response.get("next_cursor")
            # The pinned Instagram web Reels tab exposes the first page only.
            # Keep its counters and report limited coverage across later retries.
            if (endpoint == "users-reels" and page == 1 and items and
                    response.get("has_more") is True and "next_cursor" in response and
                    next_token is None and not response.get("next") and self.self_hosted):
                self.state.setdefault("provider_limits", {})[endpoint] = {
                    "returned": len(items), "reported_total": None,
                }
            elif not next_token and (response.get("has_more") or response.get("next")):
                raise CollectionError("missing_pagination_cursor")
            total = response.get("total_count")
            if not next_token and type(total) is int and total > branch.get("returned",0)+len(items):
                raise CollectionError("missing_pagination_cursor")
            if next_token:
                if not items:
                    raise CollectionError("non_advancing_page")
                if not isinstance(next_token, str) or not next_token.strip() or len(next_token) > 2048 or digest(next_token) in branch["seen"]:
                    raise CollectionError("repeated_pagination_cursor")
                branch["seen"].append(digest(next_token))
            branch.pop("pending", None)
            branch.pop("hash", None)
            branch.pop("source_id", None)
            branch.update(page=page+1, cursor=next_token, done=not next_token,
                          previous=signature, returned=branch.get("returned",0)+len(items))
            self.save()
            self.pages_completed += 1

    def music(self, identifiers):
        self.music_ids.update(identifiers)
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
