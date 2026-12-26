"""Explicit, replay-resistant staff actions. No inline collection or reporting."""
from django.contrib import messages
from django.core import signing
from django.core.paginator import Paginator
from django.db import transaction
from django.http import HttpResponseBadRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from analytics.health import service_history, status
from analytics.models import DashboardSnapshot
from analytics.snapshots import request_refresh
from artists.customer_workspaces import collection_artists
from provenance.collectors.http import CollectionError
from provenance.collectors.backends import SCRAPER_PLATFORMS
from provenance.collectors.catalog_services import enrichment_platform
from provenance.collectors.checkpoints import CHECKPOINT_ERRORS
from provenance.collectors.cutover import can_resume_instagram, requires_instagram_review
from provenance.collectors.runner import JOB_TYPE, job_profile
from provenance.models import AuditEvent, CollectionBudget, SyncJob, SyncRun
from .operations import operator_required
from .views import context

SALT = "portal.collection.action"


@operator_required
@require_GET
def index(request):
    rows = []
    cooldowns = dict(CollectionBudget.objects.filter(resume_at__gt=timezone.now())
                     .values_list("provider", "resume_at"))
    for artist in collection_artists():
        for row in status(artist,staff=True):
            row["artist"] = artist
            row["cooldown"] = cooldowns.get(row["provider"])
            row["version"] = signing.dumps([str(row["job"]),str(request.user.pk),row["revision"]],salt=SALT)
            rows.append(row)
    services = list(service_history(rows,timezone.now()))
    for service in services:
        versions = sorted([str(row["job"]),row["revision"]] for row in service["jobs"])
        service["version"] = signing.dumps([service["platform"],str(request.user.pk),versions],salt=SALT+".provider")
    selected = request.GET.get("provider")
    if selected in SCRAPER_PLATFORMS:
        rows = [row for row in rows if row["provider"] == selected]
    page = Paginator(rows,25).get_page(request.GET.get("page"))
    return render(request,"portal/collection.html",context(request,page_obj=page,services=services))


@operator_required
@require_POST
@transaction.atomic
def action(request, job_id):
    jobs = SyncJob.objects.select_for_update(of=("self",)).select_related(
        "connection__artist","connection__service").filter(connection__artist__in=collection_artists(),job_type=JOB_TYPE)
    job = get_object_or_404(jobs,pk=job_id)
    artist = job.connection.artist
    if job.connection.organization_id != artist.organization_id:
        return HttpResponseBadRequest()
    try:
        version = signing.loads(request.POST.get("version",""),salt=SALT,max_age=1800)
    except signing.BadSignature:
        return HttpResponseBadRequest()
    if version != [str(job.pk),str(request.user.pk),job.updated_at.isoformat()]:
        return HttpResponse("Already submitted or changed. Reload collection health.",status=409)
    task = request.POST.get("action")
    changes = {"operation":task, "previously_enabled":job.enabled}
    fields = ["updated_at"]
    if task in {"pause","resume"}:
        if job.enabled == (task=="resume"):
            return HttpResponse(status=409)
        if task=="resume":
            try:
                if job.cursor_json.get("enrichment")=="spotify-audio-features":
                    from provenance.collectors.catalog_services import seed_profile
                    valid = seed_profile(job, allow_paused=True)
                else:
                    valid = job_profile(job)
            except (CollectionError,ValueError,AttributeError):
                valid = None
            if not valid:
                return HttpResponse("Verify the active customer profile first.",status=409)
        job.enabled = task=="resume"
        fields.append("enabled")
    elif task in {"retry", "resume_instagram"}:
        run = SyncRun.objects.filter(sync_job=job).order_by("-created_at","-pk").first()
        if (job.cursor_json.get("provider_paused") or not job.enabled or not run or run.status!="failed" or
                (job.lease_until and job.lease_until>timezone.now())):
            return HttpResponse(status=409)
        if task == "resume_instagram":
            if not can_resume_instagram(job, run, timezone.now()):
                return HttpResponse("The original Instagram checkpoint cannot be resumed safely.", status=409)
            job.cursor_json["resume_bundled_instagram"] = job.cursor_json["continuation"]["identity"]
        elif requires_instagram_review(job, run):
            return HttpResponse("Review the original Instagram checkpoint before retrying.", status=409)
        elif run.error_summary in CHECKPOINT_ERRORS:
            job.cursor_json.pop("continuation",None)
        job.cursor_json.pop("blocked",None)
        job.cursor_json.pop("retry_count",None)
        job.next_run_at = timezone.now()
        fields.extend(["next_run_at","cursor_json"])
    elif task in {"backfill","rebuild"}:
        days = 0
        if task=="backfill":
            try:
                days = int(request.POST.get("days",""))
            except ValueError:
                return HttpResponseBadRequest()
            if not 1<=days<=31:
                return HttpResponseBadRequest()
            changes["days"] = days
        snapshot = DashboardSnapshot.objects.select_for_update().get(pk=request_refresh(artist).pk)
        snapshot.history_days = max(days,snapshot.history_days)
        snapshot.dirty = True
        snapshot.build_token = None
        snapshot.save(update_fields=["history_days","dirty","build_token"])
        if task=="rebuild":
            DashboardSnapshot.objects.filter(pk=request_refresh(None).pk).update(dirty=True,build_token=None)
    else:
        return HttpResponseBadRequest()
    changes["enabled"] = job.enabled
    job.save(update_fields=fields)
    AuditEvent.objects.create(organization=artist.organization,user=request.user,
        action="collection."+task,target_label=str(job.pk),change_json=changes)
    messages.success(request,"Collection settings updated. Pending work runs on the next eligible cycle.")
    return redirect("portal:collection-operations")


@operator_required
@require_POST
@transaction.atomic
def provider_action(request, platform):
    task = request.POST.get("action")
    if platform not in SCRAPER_PLATFORMS or task not in {"pause","resume"}:
        return HttpResponseBadRequest()
    try:
        version = signing.loads(request.POST.get("version",""),salt=SALT+".provider",max_age=1800)
    except signing.BadSignature:
        return HttpResponseBadRequest()
    scoped = SyncJob.objects.select_for_update(of=("self",)).select_related(
        "connection__artist","connection__service").filter(job_type=JOB_TYPE,
        connection__artist__in=collection_artists(),connection__service__slug=platform).order_by("pk")
    jobs = [job for job in scoped if enrichment_platform(job)==platform and
            job.connection.organization_id == job.connection.artist.organization_id]
    versions = sorted([str(job.pk), job.updated_at.isoformat()] for job in jobs)
    if not jobs or version != [platform,str(request.user.pk),versions]:
        return HttpResponse(status=409)
    if (task=="resume") != any(job.cursor_json.get("provider_paused") for job in jobs):
        return HttpResponse(status=409)
    for job in jobs:
        # This flag is independent of each operator's enabled/blocked state.
        if task=="pause":
            job.cursor_json["provider_paused"] = True
        else:
            job.cursor_json.pop("provider_paused",None)
        job.save(update_fields=["cursor_json","updated_at"])
        AuditEvent.objects.create(organization=job.connection.organization,user=request.user,
            action="collection.provider_"+task,target_label=str(job.pk),
            change_json={"platform":platform,"enabled":job.enabled})
    messages.success(request,"Provider collection settings updated. Individual pauses are preserved.")
    return redirect("portal:collection-operations")
