from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import UUID

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from analytics import marketing as m
from analytics.models import ReportAccount, CampaignLink
from catalog.models import PlatformObject
from portal.dashboard import platform_inputs
from provenance.models import AuditEvent


class Command(BaseCommand):
    help = "Register, map or import private reports. All changes require --apply."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["register","map","file","enable","pause"])
        parser.add_argument("--artist", type=UUID, required=True)
        parser.add_argument("--provider", choices=m.PROVIDERS, required=True)
        parser.add_argument("--account",required=True)
        parser.add_argument("--zone")
        parser.add_argument("--file",type=Path)
        parser.add_argument("--asset",type=UUID)
        parser.add_argument("--ad")
        parser.add_argument("--fanlink",type=UUID)
        parser.add_argument("--creative",default="")
        parser.add_argument("--post",type=UUID)
        parser.add_argument("--utm-campaign",default="")
        parser.add_argument("--apply",action="store_true")

    @transaction.atomic
    def handle(self, **o):
        try:
            artist = m.collection_artists().get(pk=o["artist"])
            action,provider = o["action"],o["provider"]
            external = m.stable(o["account"])
            if action == "register":
                require_zone(o["zone"])
                if o["apply"]:
                    m.configure(artist.pk,provider,external,o["zone"])
            else:
                account = ReportAccount.objects.select_for_update().get(provider=provider,
                    external_id=external,job__connection__artist=artist,job__connection__organization=artist.organization)
                m.require(m.customer(account)==artist)
                if action == "file":
                    m.require(o["file"] and o["file"].stat().st_size <= 32*1024*1024)
                    raw = o["file"].read_bytes()
                    data = json.loads(raw)
                    m.require((data["account"],data["provider"],data["timezone"])==(external,provider,account.timezone))
                    start,end = date.fromisoformat(data["from"]), date.fromisoformat(data["through"])
                    facts = m.normalize(account,start,end,data["rows"],list(m.links(artist)))
                    asset = m.scoped(m.BUILDER,artist,"assets").get(pk=o["asset"]) if o["asset"] else None
                    checksum = sha256(raw).hexdigest()
                    if asset:
                        m.require(asset.sha256 == checksum and asset.visibility=="private")
                    created = m.store(account,start,end,facts,asset=asset,file_hash=checksum) if o["apply"] else 0
                    self.stdout.write(f"windows={len(facts)} saved={created}")
                elif action == "map":
                    m.require(provider=="meta-ads" and re.fullmatch(r"[\w. -]{0,200}",o["utm_campaign"]))
                    link = m.links(artist).get(pk=o["fanlink"])
                    if o["creative"]:
                        m.stable(o["creative"])
                    if o["post"]:
                        PlatformObject.objects.filter(pk__in=platform_inputs([artist])[0].values(
                            "series__platform_object_id"),object_type__in=["post","video"]).get(pk=o["post"])
                    ad = m.stable(o["ad"])
                    if o["apply"]:
                        CampaignLink.objects.update_or_create(account=account,ad_id=ad,defaults=dict(
                            fanlink=link,creative_id=o["creative"],post_id=o["post"],
                            utm_campaign=o["utm_campaign"],approved=True))
                elif o["apply"]:
                    account.job.enabled = action=="enable"
                    account.job.save(update_fields=["enabled","updated_at"])
            if o["apply"]:
                AuditEvent.objects.create(organization=artist.organization,action="reports."+action,
                    target_label=str(artist.pk),change_json={"provider":provider})
            self.stdout.write("Applied" if o["apply"] else "Preview only")
        except (TypeError,KeyError,ValueError,AttributeError,OSError,ValidationError,ObjectDoesNotExist):
            raise CommandError("Invalid or unauthorized report, mapping or account. No changes applied.") from None


def require_zone(zone):
    from zoneinfo import ZoneInfo
    ZoneInfo(zone)
