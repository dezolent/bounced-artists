"""Private read models. Recheck active grants and accepted identities on every read."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from portal.access import artist_for
from portal.dashboard import FIELDS, _measurement, _rank, platform_inputs
from portal.querysets import scoped
from provenance.models import ReviewItem
from .marketing import evidence, links
from .models import DailySummary, MetricObservation, ReportAccount, CampaignLink
from .snapshots import read


def rebuild_days(artist, start, end):
    """Chunk in calendar days. Include one prior day for changes and one next day for corrections."""
    zone = ZoneInfo(artist.timezone or "UTC")
    observations = platform_inputs([artist])[0]
    while start <= end:
        finish = min(end, start+timedelta(days=6))
        with transaction.atomic():
            # Serialize a given artist's inputs and publication, including CLI backfills.
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(1837012033, hashtext(%s))", [str(artist.pk)])
            _build_window(artist, zone, observations, start, finish)
        start = finish+timedelta(days=1)


def _build_window(artist, zone, observations, start, finish):
    rows = observations.filter(observed_at__date__range=(start-timedelta(days=2),finish+timedelta(days=1)))
    values = rows.order_by("series_id","period_start","-revision","-observed_at","-id").distinct(
        "series_id","period_start").values(*FIELDS)
    chosen = {}
    for row in values.iterator():
        day = row["observed_at"].astimezone(zone).date()
        code = _measurement(row)
        if not code or not start-timedelta(days=1) <= day <= finish:
            continue
        key = (day,row["series__platform_object_id"],code)
        if key not in chosen or _rank(row)>_rank(chosen[key]):
            chosen[key] = row
    generated = []
    for (day,obj,metric),row in chosen.items():
        if day < start:
            continue
        prior = chosen.get((day-timedelta(days=1),obj,metric))
        delta, reset = None, False
        if (prior and row["series__metric_definition__aggregation_rule"]=="cumulative"
                and prior["series__metric_definition__aggregation_rule"]=="cumulative"
                and prior["value"] is not None and row["value"] is not None):
            reset = row["value"] < prior["value"]
            if not reset:
                delta = row["value"]-prior["value"]
        generated.append(DailySummary(artist=artist,day=day,platform_object_id=obj,metric=metric,
            observation_id=row["id"],delta=delta,reset=reset))
    with transaction.atomic():
        DailySummary.objects.filter(artist=artist,day__range=(start,finish)).update(current=False)
        DailySummary.objects.bulk_create(generated, batch_size=500, update_conflicts=True,
            unique_fields=["artist","day","platform_object","metric"],
            update_fields=["observation","delta","reset","current","updated_at"])
        ambiguous = scoped_for_review(artist, {r.platform_object_id for r in generated})
        if ambiguous:
            for source in MetricObservation.objects.filter(pk__in=[r.observation_id for r in generated
                    if r.platform_object_id in ambiguous]).order_by("series__platform_object_id","-observed_at").distinct(
                        "series__platform_object_id").values_list("source_record_id",flat=True):
                ReviewItem.objects.get_or_create(source_record_id=source,issue_type="ambiguous_recording_identity")



def matches(user, artist):
    by_object = defaultdict(set)
    for obj,recording in scoped(user,artist,"recording-links").filter(review_status="accepted",
            relationship_type="full_recording").values_list("platform_object_id","recording_id"):
        by_object[obj].add(recording)
    return by_object


def scoped_for_review(artist, objects):
    from .snapshots import BUILDER
    return {k for k,v in matches(BUILDER,artist).items() if k in objects and len(v)>1}


def daily(user, artist, start, end):
    mapping = matches(user,artist)
    zone = ZoneInfo(artist.timezone or "UTC")
    today = timezone.now().astimezone(zone).date()
    source_ids = platform_inputs([artist])[0].values("pk")
    queryset = DailySummary.objects.filter(artist=artist,day__range=(start,end),current=True,
        observation_id__in=source_ids).select_related("observation__series__metric_definition","platform_object__service")
    for item in queryset.order_by("day","pk").iterator():
        obs, obj = item.observation, item.platform_object
        if obj.pk != obs.series.platform_object_id or obs.observed_at.astimezone(zone).date()!=item.day:
            continue
        ids = mapping[obj.pk]
        yield dict(day=item.day, platform=obj.service.slug, kind=obj.object_type, object=obj.pk,
            recording=next(iter(ids)) if len(ids)==1 else None, metric=item.metric, value=obs.value,
            aggregation=obs.series.metric_definition.aggregation_rule, change=item.delta, reset=item.reset,
            quality=obs.quality_status, incomplete=item.day>=today, timezone=str(zone))


def financial(user):
    return user.is_superuser or user.has_perm("analytics.view_financial_reports")


def reports(user, artist, start, end, allowed):
    accounts = ReportAccount.objects.filter(artist=artist,job__connection__artist=artist,
        job__connection__organization=artist.organization, job__connection__status="active")
    can_spend = financial(user)
    authorized_posts = set(platform_inputs([artist])[0].filter(
        series__platform_object_id__in=CampaignLink.objects.filter(account__in=accounts,
            approved=True).values("post_id")).values_list("series__platform_object_id",flat=True).distinct())
    for account in accounts:
        mappings = {link.ad_id:link for link in CampaignLink.objects.filter(
            account=account, approved=True,fanlink_id__in=allowed)}
        rows = evidence(account).filter(payload_json__start__gte=str(start),payload_json__end__lte=str(end)).order_by(
            "external_id","-observed_at","-created_at","-pk").distinct("external_id")
        for row in rows.iterator():
            fact = row.payload_json
            if account.provider=="ga4":
                if fact["fanlink"] not in allowed:
                    continue
                data = {k:fact[k] for k in ("fanlink","start","end","method","viewers","clickers","rate","events")}
                link = allowed[fact["fanlink"]]
                # Original imports predate path selection and always queried the slug.
                data["path"] = fact.get("path", "/stream/" + link.slug)
                data["host"] = fact.get("host", link.website.domain)
            else:
                link = mappings.get(fact["ad"])
                if not link:
                    continue
                data = {k:fact[k] for k in ("ad","campaign","impressions","clicks","start","end")}
                data.update(fanlink=str(link.fanlink_id), creative=link.creative_id, utm_campaign=link.utm_campaign)
                if link.post_id in authorized_posts:
                    data["post"] = link.post_id
                if can_spend:
                    data.update(spend=fact["spend"],currency=fact["currency"])
            yield dict(data, provider=account.provider, account=str(account.pk), timezone=account.timezone,
                incomplete=data["end"]>=str(timezone.now().astimezone(ZoneInfo(account.timezone)).date()))


def release_report(user, artist, release_id, baseline=7):
    release = get_object_or_404(scoped(user,artist,"releases"),pk=release_id)
    tracks = list(scoped(user,artist,"tracks").filter(release=release).order_by("disc_number","track_number")
                  .values("recording_id","recording__title"))
    recordings = {t["recording_id"] for t in tracks}
    allowed = {str(f.pk):f for f in links(artist).filter(Q(release=release)|Q(recording_id__in=recordings))}
    result = dict(title=release.title, release=release.pk, tracks=tracks, baseline=baseline,
                  fanlinks=[dict(id=k,slug=f.slug,path=f.resolved_path,url=f.website_url) for k,f in allowed.items()], milestones=[], campaigns=[], conversions=[])
    if not release.release_date or release.date_precision!="day":
        result.update(unavailable="A day-precision release date is required.")
        return result
    launch = release.release_date
    start, end = launch-timedelta(days=baseline), launch+timedelta(days=27)
    measures = list(reports(user,artist,start,end,allowed))
    result["campaigns"] = [r for r in measures if r["provider"]=="meta-ads"]
    result["conversions"] = [r for r in measures if r["provider"]=="ga4"]
    posts = {r["post"] for r in result["campaigns"] if "post" in r}
    groups = defaultdict(dict)
    for row in daily(user,artist,start,end):
        if row["recording"] in recordings or row["object"] in posts:
            groups[row["platform"],row["object"],row["metric"]][row["day"]] = row
    for (platform,obj,metric),series in groups.items():
        before = [row for day,row in series.items() if day<launch and row["value"] is not None and not row["incomplete"]]
        mean = sum(r["value"] for r in before)/baseline if len(before)==baseline else None
        points = []
        for n in (1,7,28):
            day = launch+timedelta(days=n-1)
            row = series.get(day)
            value = row["value"] if row and not row["incomplete"] else None
            reset = any(r["reset"] for d,r in series.items() if d<=day)
            complete = all(d in series and series[d]["value"] is not None for d in
                           (launch+timedelta(days=i) for i in range(n)))
            points.append(dict(day=n,value=value,reset=reset, incomplete=not complete or value is None,
                vs_baseline=value-mean if value is not None and mean is not None and not reset and complete else None))
        result["milestones"].append(dict(platform=platform,object=obj,metric=metric,baseline=mean,points=points))
    return result


def group_days(rows, key):
    groups = {}
    for row in rows:
        identity = (row["day"],row.get(key),row["platform"],row["metric"],row["aggregation"])
        if key=="recording" and not row["recording"]:
            continue
        # Profiles can overlap. Retain separate profile counts even on one platform.
        if row["kind"] in {"artist","channel","user"}:
            identity += (row["object"],)
        group = groups.setdefault(identity, dict(day=row["day"],platform=row["platform"],metric=row["metric"],
            aggregation=row["aggregation"],timezone=row["timezone"],incomplete=row["incomplete"],
            value=None, objects=0, reset=False, pending=False))
        if key=="recording":
            group[key] = row[key]
        if len(identity)>5:
            group["profile"] = row["object"]
        group["reset"] |= row["reset"]
        group["pending"] |= row["quality"]=="pending"
        if row["value"] is not None:
            group["objects"] += 1
            group["value"] = (group["value"] or Decimal(0))+row["value"]
    return list(groups.values())


def campaigns(rows):
    result = {}
    for row in rows:
        key = (row["account"], row["start"], row["timezone"], row["campaign"], row.get("currency"))
        group = result.setdefault(key, dict(day=row["start"],timezone=row["timezone"],campaign=row["campaign"],
            ads=[],impressions=0,clicks=0,incomplete=row["incomplete"]))
        group["ads"].append(row)
        for field in ("clicks","impressions"):
            group[field] += row[field]
        if "spend" in row:
            group["currency"] = row["currency"]
            group["spend"] = str(Decimal(group.get("spend","0"))+Decimal(row["spend"]))
    return list(result.values())


SECTIONS = ("overview","artists","platforms","recordings","releases","content","campaigns","fanlinks","audiences","royalties","health")


def select(user, artist_id, section, params):
    artist = artist_for(user, artist_id)
    if section not in SECTIONS:
        raise Http404
    if section=="health":
        from .health import status
        return list(status(artist))
    if section=="royalties":
        if not financial(user):
            raise PermissionDenied
        return {"available":False,"reason":"No verified royalty statement format has been configured."}
    if section=="overview":
        data = read(user, artist)
        return {"preparing":not data, "headline":data["headline"] if data else None,
                "through":data["latest"] if data else None}
    if section=="releases":
        if params.get("release"):
            return release_report(user,artist,params["release"],max(1,min(90,int(params.get("baseline",7)))))
        return list(scoped(user,artist,"releases").order_by("-release_date","id").values("id","title","release_date","date_precision"))
    end = date.fromisoformat(params.get("until",str(timezone.localdate())))
    start = date.fromisoformat(params.get("since",str(end-timedelta(days=29))))
    if not 0 <= (end-start).days <= 120:
        raise ValueError
    if section in ("campaigns","fanlinks"):
        allowed = {str(f.pk):f for f in links(artist)}
        provider = "ga4" if section=="fanlinks" else "meta-ads"
        items = [row for row in reports(user,artist,start,end,allowed) if row["provider"]==provider]
        return campaigns(items) if section=="campaigns" else items
    if section in ("artists","platforms","recordings"):
        return group_days(daily(user,artist,start,end),section[:-1])
    result = []
    for row in daily(user,artist,start,end):
        if (section=="recordings" and row["recording"] or section=="content" and row["kind"] in
                {"post","video","usage_video"} or section=="audiences" and row["kind"] in {"artist","user","channel"}):
            result.append(row)
    return result
