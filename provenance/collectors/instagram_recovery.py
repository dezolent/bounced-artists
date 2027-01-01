"""One staff-reviewed cron attempt for a stalled original Instagram window."""
from dataclasses import dataclass
from datetime import date, timedelta
import os
from uuid import UUID

from provenance.models import AuditEvent, SourceRecord, SyncRun
from .backends import topology
from .checkpoints import content_hash, digest
from .cutover import original_instagram
from .http import CollectionError
from .policy import CONTINUE, is_throttled

ACTION = "collection.recover_expired_instagram"
VALID_FOR = timedelta(hours=48)
CONFIG_ERRORS = {"invalid_scraper_backend", "unsafe_backend_switch", "invalid_scraper_url", "missing_scraper_url"}
RETRYABLE = CONTINUE | {"provider_upstream_error", "provider_startup_unavailable", "interrupted", "http_429"}


def expired_window(job, now):
    """Only the blocked or previously reviewed flow needs this exception."""
    cursor = job.cursor_json
    if (job.connection.service.slug != "instagram" or not isinstance(cursor, dict)
            or not (cursor.get("blocked") or "resume_bundled_instagram" in cursor
                    or "expired_instagram_review" in cursor)):
        return None
    state = cursor.get("continuation")
    try:
        window = date.fromisoformat(state["window"])
    except (KeyError, TypeError, ValueError):
        return None
    return window.isoformat() if (now.date() - window).days >= 7 else None


@dataclass(frozen=True)
class Review:
    window: str
    status: str
    reason: str = ""
    key: str = ""
    receipt: str = ""
    locator: str = ""
    failure: str = ""
    pending_items: int = 0
    pending_branches: int = 0

    def report(self):
        result = {"checkpoint_window":self.window, "expired_recovery":self.status,
                  "recovery_hold":self.reason}
        if self.receipt:
            result.update(recovery_run_id=self.receipt, recovery_error=self.failure,
                          saved_pending_items=self.pending_items, saved_pending_branches=self.pending_branches)
        return result


def _receipt(job, expected):
    """Walk past only proven zero-I/O startup failures, never past provider work."""
    runs = SyncRun.objects.filter(sync_job=job).order_by("-created_at", "-pk")
    latest = runs.values_list("pk", flat=True).first()
    # Use a subquery so a long series of configuration failures does not
    # require a query per day. Missing or ambiguous metadata never qualifies.
    startup = runs.filter(status="failed", error_summary__in=CONFIG_ERRORS,
        counts_json__outcome="configuration", counts_json__requests=0,
        counts_json__advanced=False, counts_json__backend_identity__isnull=True,
        sourcerecord__isnull=True).order_by()
    run = runs.exclude(pk__in=startup.values("pk")).first()
    if not run or run.status != "failed" or not isinstance(run.counts_json, dict):
        raise CollectionError("receipt_mismatch")
    counts = run.counts_json
    if (run.error_summary not in RETRYABLE or any(counts.get(k) != v for k,v in expected.items())
            or (run.error_summary != "provider_upstream_error" and not counts.get("expired_review_id"))):
        raise CollectionError("receipt_mismatch")
    return str(latest), str(run.pk), run.error_summary


def _payload(sources, endpoint, external_id):
    row = sources.filter(object_type=endpoint, external_id=external_id).order_by(
        "-observed_at", "-created_at", "-pk").values_list("payload_hash", "payload_json").first()
    if not row or not isinstance(row[1], dict) or content_hash(row[1]) != row[0]:
        raise CollectionError("missing_page_evidence")
    return row[1]


def _evidence(job, state, expected):
    branches = state["branches"]
    locators = {name.partition(":")[2] for name in branches}
    if (len(locators) != 1 or state.get("legacy_receipts") or state.get("sounds")
            or state.get("completed_music")):
        raise CollectionError("invalid_checkpoint")
    locator = locators.pop()
    if set(branches) != {f"users-posts:{locator}", f"users-reels:{locator}"} or ":" in locator:
        raise CollectionError("invalid_checkpoint")
    sources = SourceRecord.objects.filter(sync_run__sync_job=job, service_id=job.connection.service_id,
        organization_id=job.connection.organization_id, collector="omkar", parser_version="omkar-public-v1",
        **{"sync_run__counts_json__"+k:v for k,v in expected.items()})
    profile = _payload(sources, "user-profile", locator)
    if str(profile.get("id")) != locator or profile.get("is_private"):
        raise CollectionError("profile_identity_mismatch")
    for name, branch in branches.items():
        endpoint = name.partition(":")[0]
        key = endpoint.removeprefix("users-")
        page = branch["page"]
        if page > 1:
            body = _payload(sources, endpoint, f"{locator}:{page-1}")
            items = body.get(key)
            if (not isinstance(items, list) or digest("|".join(str(i.get("id")) for i in items)) != branch.get("previous")
                    or body.get("next_cursor") != branch.get("cursor")):
                raise CollectionError("checkpoint_evidence_mismatch")
        if "pending" in branch:
            if "source_id" not in branch:
                raise CollectionError("missing_page_evidence")
            body = _payload(sources.filter(pk=branch["source_id"], payload_hash=branch["hash"]),
                            endpoint, f"{locator}:{page}")
            items = body.get(key)
            if not isinstance(items, list):
                raise CollectionError("checkpoint_evidence_mismatch")
            ids = {str(i):str(item.get("id",""))[:255] for i,item in enumerate(items)}
            if any(ids.get(i) != value or i not in ids for i,value in branch["pending"].items()):
                raise CollectionError("checkpoint_evidence_mismatch")
    return locator


def review_expired(job, now, *, link=None):
    """Read-only. Repeat on signed POST under lock and before starting a provider."""
    from .runner import eligible_job, job_profile
    window = expired_window(job, now)
    if not window:
        return None
    cursor = job.cursor_json
    state = cursor["continuation"]
    if os.getenv("ARTIST_SYNC_MODE", "cron") != "cron":
        return Review(window, "hold", "cron_required")
    if (job.lease_token or job.claimed_at or job.lease_until or job.queue_binding
            or SyncRun.objects.filter(sync_job=job, status="running").exists()):
        return Review(window, "hold", "active_claim")
    if is_throttled("instagram") or not eligible_job(job.pk, inventory=True, review_blocked=True):
        return Review(window, "hold", "ineligible_or_cooldown")
    try:
        if os.environ.get("ARTIST_HOSTED_FALLBACK") and "instagram" in topology()[1]:
            return Review(window, "hold", "fallback_enabled")
        link = link or job_profile(job)
        target, _ = original_instagram(job, now, link=link)
        conn = job.connection
        expected = dict(backend_identity=target.identity, scraper_revision=target.revision,
                        profile_fingerprint=state["identity"].rsplit(":", 1)[1], window=window,
                        profile_binding=content_hash([str(v) for v in
                            (link.pk, conn.organization_id, conn.artist_id, conn.service_id)]))
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if SourceRecord.objects.filter(sync_run__sync_job=job, observed_at__gte=midnight,
                observed_at__lt=midnight+timedelta(days=1), sync_run__counts_json__backend_identity__isnull=True).exists():
            return Review(window, "hold", "ambiguous_backend")
        latest, receipt, failure = _receipt(job, expected)
        locator = _evidence(job, state, expected)
        key = content_hash([str(job.pk), state["checksum"], latest, receipt])
    except CollectionError as exc:
        return Review(window, "hold", str(exc))
    except (ValueError, KeyError, AttributeError, TypeError, IndexError):
        return Review(window, "hold", "invalid_checkpoint")
    status = "review_required"
    if "expired_instagram_review" in cursor:
        try:
            event = UUID(str(cursor["expired_instagram_review"]))
        except ValueError:
            return Review(window, "hold", "invalid_review")
        if (not cursor.get("blocked") and cursor.get("resume_bundled_instagram") == state["identity"]
                and not SyncRun.objects.filter(sync_job=job, counts_json__expired_review_id=str(event)).exists()
                and AuditEvent.objects.filter(pk=event, target_label=str(job.pk), action=ACTION,
                    organization_id=job.connection.organization_id, user__is_staff=True, user__is_active=True,
                    change_json__review_key=key, created_at__range=(now-VALID_FOR,now)).exists()):
            status = "approved"
    branches = state["branches"].values()
    return Review(window, status, key=key, receipt=receipt, locator=locator, failure=failure,
                  pending_items=sum(len(b.get("pending", {})) for b in branches),
                  pending_branches=sum(not b.get("done") for b in branches))
