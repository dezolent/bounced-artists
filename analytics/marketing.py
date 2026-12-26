"""Private, bounded report ingestion. Only aggregate facts reach evidence."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
import re
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from artists.customer_workspaces import collection_artists
from artists.models import Service
from portal.querysets import scoped
from provenance.collectors.http import Budget, JsonClient
from provenance.models import Connection, ReviewItem, SourceRecord, SyncJob, SyncRun
from .models import ReportAccount, ReportImport, CampaignLink
from .snapshots import BUILDER

EVENTS = ("page_view", "streaming_service_click", "stream_click", "artist_profile_click",
          "fanlink_play", "free_download_click")
CLICK = EVENTS[1]
PROVIDERS = {"ga4":"Google Analytics 4", "meta-ads":"Meta Ads"}


def require(valid):
    if not valid:
        raise ValueError("Invalid account, reporting window, identity or provider response")


def stable(value):
    require(isinstance(value, str) and re.fullmatch("[0-9]{1,64}", value))
    return value


def canonical(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def customer(account):
    conn = account.job.connection
    require(account.artist_id == conn.artist_id and account.job.job_type == "private_report" and conn.service.slug == account.provider
            and conn.status == "active" and account.provider in PROVIDERS)
    stable(account.external_id)
    return collection_artists().get(pk=conn.artist_id, organization_id=conn.organization_id)


@transaction.atomic
def configure(artist_id, provider, external_id, zone):
    stable(external_id)
    ZoneInfo(zone)
    artist = collection_artists().get(pk=artist_id)
    existing = ReportAccount.objects.filter(provider=provider, external_id=external_id).first()
    if existing:
        require(customer(existing) == artist and existing.timezone == zone)
        return existing
    service, _ = Service.objects.get_or_create(slug=provider, defaults={"name":PROVIDERS[provider]})
    conn = Connection.objects.create(organization=artist.organization, artist=artist, service=service,
                                     auth_type="oauth", status="active")
    job = SyncJob.objects.create(connection=conn, job_type="private_report", enabled=False)
    return ReportAccount.objects.create(artist=artist,job=job, provider=provider, external_id=external_id, timezone=zone)


def links(artist):
    return scoped(BUILDER, artist, "fanlinks").filter(status__in=["approved","published"]).select_related("website")


def ga_window(rows, start, end, fanlink):
    """Exact first-party overlap, or GA4 event-level estimates for a single window."""
    path = fanlink.resolved_path
    users = defaultdict(set)
    counts = {}
    for row in rows:
        if row["pagePath"] != path or row["hostName"] != fanlink.website.domain or row["eventName"] not in EVENTS:
            continue
        event = row["eventName"]
        if "visitor" in row:
            if start <= date.fromisoformat(row["date"]) <= end:
                require(isinstance(row["visitor"], str) and 0 < len(row["visitor"]) <= 256)
                users[event].add(row["visitor"])
        elif row["from"] == start.isoformat() and row["through"] == end.isoformat():
            require(str(row["totalUsers"]).isdigit() and event not in counts)
            counts[event] = int(row["totalUsers"])
    require(not (counts and users))
    if not counts and not users:
        return None
    overlap = bool(users)
    if overlap:
        counts = {name:len(users[name]) for name in EVENTS}
    viewers = counts.get("page_view")
    clickers = len(users["page_view"] & users[CLICK]) if overlap else counts.get(CLICK)
    return dict(fanlink=str(fanlink.pk), path=path, host=fanlink.website.domain, start=str(start), end=str(end), viewers=viewers, clickers=clickers,
                method="viewer intersection" if overlap else "event Total users estimate",
                events=counts, rate=str(Decimal(clickers)/viewers) if viewers and clickers is not None else None)


def meta_row(row, account, start, end):
    day = date.fromisoformat(row["date_start"])
    require(row["account_id"] == account.external_id and start <= day <= end and
            row["date_start"] == row["date_stop"] and re.fullmatch("[A-Z]{3}", row["account_currency"]))
    try:
        spend = Decimal(row["spend"])
        require(spend.is_finite() and 0 <= spend < 10**18 and spend.as_tuple().exponent >= -6)
    except InvalidOperation:
        raise ValueError("Invalid spend") from None
    require(str(row["impressions"]).isdigit() and str(row["clicks"]).isdigit())
    return dict(start=str(day), end=str(day), campaign=stable(row["campaign_id"]), ad=stable(row["ad_id"]),
                currency=row["account_currency"], spend=str(spend), impressions=int(row["impressions"]),
                clicks=int(row["clicks"]))


def windows(start, end):
    if start != end:
        yield start, end
    for n in range((end-start).days+1):
        day = start+timedelta(days=n)
        yield day, day


def live_rows(account, start, end, fanlinks):
    """Never follow provider URLs or accept arbitrary hosts, paths or tokens in jobs."""
    require(account.job.enabled and os.getenv("REPORT_INGEST_ENABLED") == "1")
    provider = account.provider
    token = os.environ.get("GA4_READ_TOKEN" if provider == "ga4" else "META_ADS_READ_TOKEN")
    require(token)
    headers = {"Authorization":"Bearer "+token}
    budget = Budget(150, seconds=240)
    if provider == "ga4":
        client = JsonClient("https://analyticsdata.googleapis.com", {**headers, "Content-Type":"application/json"}, budget)
        fields = ("hostName","pagePath","eventName")
        for link in fanlinks:
            for first, last in windows(start,end):
                exact = {"hostName":link.website.domain, "pagePath":link.resolved_path}
                filters = [{"filter":{"fieldName":k,"stringFilter":{"matchType":"EXACT","caseSensitive":True,
                           "value":v}}} for k,v in exact.items()]
                offset = 0
                while True:
                    body = {"dateRanges":[{"startDate":str(first),"endDate":str(last)}],
                            "dimensions":[{"name":v} for v in fields],"metrics":[{"name":"totalUsers"}],
                            "dimensionFilter":{"andGroup":{"expressions":filters}},
                            "orderBys":[{"dimension":{"dimensionName":"eventName"}}],
                            "offset":str(offset),"limit":"1000"}
                    result = client.request(f"/v1beta/properties/{account.external_id}:runReport",
                        data=json.dumps(body).encode())
                    metadata = result.get("metadata",{})
                    require(not metadata.get("subjectToThresholding") and not metadata.get("dataLossFromOtherRow")
                            and metadata.get("timeZone",account.timezone) == account.timezone)
                    rows = result.get("rows",[])
                    for raw in rows:
                        row = dict(zip(fields,[d["value"] for d in raw["dimensionValues"]],strict=True))
                        require(all(row[k] == v for k,v in exact.items()))
                        yield {**row, "totalUsers":raw["metricValues"][0]["value"], "from":str(first), "through":str(last)}
                    offset += len(rows)
                    if offset == result.get("rowCount",0):
                        break
                    require(rows and offset < result["rowCount"])
    else:
        version = os.environ.get("META_GRAPH_VERSION","")
        require(re.fullmatch(r"v[0-9]{1,3}\.0",version))
        client = JsonClient("https://graph.facebook.com",headers,budget)
        params = {"fields":"account_id,campaign_id,ad_id,account_currency,spend,impressions,clicks,date_start,date_stop",
                  "time_range":json.dumps({"since":str(start),"until":str(end)}),
                  "time_increment":"1","level":"ad","limit":"250"}
        seen = set()
        while True:
            result = client.get(f"/{version}/act_{account.external_id}/insights", **params)
            require(isinstance(result["data"],list))
            yield from result["data"]
            paging = result.get("paging",{})
            if not paging.get("next"):
                break
            after = paging["cursors"]["after"]
            require(isinstance(after, str) and 0 < len(after) <= 2048 and after not in seen)
            seen.add(after)
            params["after"] = after


def normalize(account, start, end, rows, fanlinks):
    require(0 <= (end-start).days < 93 and isinstance(rows,list))
    facts = {}
    if account.provider == "ga4":
        require(all(isinstance(r,dict) and isinstance(r.get("eventName"),str) for r in rows))
        require(len({"visitor" in r for r in rows})<=1)
        for link in fanlinks:
            for first,last in windows(start,end):
                fact = ga_window(rows,first,last,link)
                if fact:
                    facts[f"{link.pk}:{first}:{last}"] = fact
    else:
        for raw in rows:
            fact = meta_row(raw, account,start,end)
            key = f'{fact["ad"]}:{fact["start"]}'
            require(key not in facts or facts[key] == fact)
            facts[key] = fact
    return facts


@transaction.atomic
def store(account, start, end, facts, *, asset=None, file_hash="", live=False, token=None):
    job = SyncJob.objects.select_for_update().get(pk=account.job_id)
    account = ReportAccount.objects.get(job=job)
    artist = customer(account)
    require(not live or (job.enabled and token and job.lease_token==token and job.lease_until>timezone.now()))
    service = job.connection.service
    if asset:
        require(asset.sha256 == file_hash and asset.visibility == "private" and
                scoped(BUILDER,artist,"assets").filter(pk=asset.pk).exists())
        report, _ = ReportImport.objects.get_or_create(artist=artist,service=service,file_hash=file_hash,
            defaults=dict(asset=asset, report_type=account.provider, coverage_start=start, coverage_end=end, status="accepted"))
        require(report.status == "accepted" and report.asset_id == asset.pk)
    now = timezone.now()
    run = SyncRun.objects.create(sync_job=job,started_at=now,status="running")
    saved = 0
    valid = links(artist)
    linked = set(CampaignLink.objects.filter(account=account,approved=True,fanlink__in=valid).values_list("ad_id",flat=True))
    for identity, fact in facts.items():
        if "fanlink" in fact:
            link = valid.select_for_update(of=("self",)).filter(pk=fact["fanlink"]).first()
            require(link is not None and fact["path"] == link.resolved_path and fact["host"] == link.website.domain)
        digest = canonical(fact)
        latest = evidence(account).filter(external_id=identity).order_by("-observed_at","-created_at").first()
        if latest and latest.payload_hash == digest:
            continue
        source = SourceRecord.objects.create(sync_run=run, organization=artist.organization, service=service,
            collector=account.provider, collection_method="api" if live else "report_import", parser_version="report-v1",
            object_type="report-window", external_id=identity, observed_at=now,
            payload_hash=digest,payload_json=fact,private_asset=asset)
        saved += 1
        if "ad" in fact and fact["ad"] not in linked:
            ReviewItem.objects.create(source_record=source,issue_type="unassigned_campaign")
    run.status = "succeeded"
    run.counts_json = {"created":saved, "start":str(start), "through":str(end), "coverage":"reported rows only",
                       "file_hash":file_hash}
    run.finished_at = timezone.now()
    run.save()
    if live:
        job.cursor_json["through"] = str(end)
        job.next_run_at = now+timedelta(hours=24)
        job.save(update_fields=["next_run_at","cursor_json"])
    return saved


def evidence(account):
    artist = customer(account)
    return SourceRecord.objects.filter(sync_run__sync_job_id=account.job_id,organization=artist.organization,
        service=account.job.connection.service,collector=account.provider,object_type="report-window",
        parser_version="report-v1")


def pull(account, token):
    artist = customer(account)
    end = timezone.now().astimezone(ZoneInfo(account.timezone)).date()-timedelta(days=1)
    last = date.fromisoformat(account.job.cursor_json.get("through",str(end)))
    start = min(last,end)-timedelta(days=2)
    end = min(end,start+timedelta(days=6))
    allowed = list(links(artist))
    rows = list(live_rows(account,start,end,allowed))
    return store(account,start,end,normalize(account,start,end,rows,allowed),live=True,token=token)
