from datetime import date
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from analytics import snapshots
from analytics.models import DashboardSnapshot
from provenance.models import SourceRecord


class Command(BaseCommand):
    help = "Refresh whole current projections. Date bounds select affected workspaces only."

    def add_arguments(self, parser):
        parser.add_argument("--artist", type=UUID)
        parser.add_argument("--since", type=date.fromisoformat)
        parser.add_argument("--until", type=date.fromisoformat)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--resume", action="store_true")
        parser.add_argument("--compare", action="store_true")

    def handle(self, **options):
        selected = options["artist"]
        if options["since"] or options["until"]:
            sources = SourceRecord.objects.all()
            for field, bound in (("gte", "since"), ("lte", "until")):
                if options[bound]:
                    sources = sources.filter(**{"observed_at__date__"+field:options[bound]})
            changed = set(sources.values_list("sync_run__sync_job__connection__artist_id", flat=True).distinct())
        else:
            changed = None
        failed = count = 0
        for artist in snapshots.targets():
            if artist and ((selected and artist.pk != selected) or (changed is not None and artist.pk not in changed)):
                continue
            if not artist and (selected or changed is not None) and not count:
                continue
            count += 1
            scope = snapshots.scope(artist)
            row = DashboardSnapshot.objects.filter(scope=scope).first()
            state = "pending" if snapshots.needs_refresh(row) else "current"
            if options["apply"] and (state == "pending" or not options["resume"]):
                if not snapshots.rebuild(artist):
                    raise CommandError(f"{scope} changed during build, resume")
                state = "published"
            if options["compare"]:
                row = DashboardSnapshot.objects.filter(scope=scope).first()
                match = row and not row.revoked and row.version == snapshots.VERSION and row.payload == snapshots.project(artist)
                failed += int(not match)
                state += " equal" if match else " mismatch"
            self.stdout.write(f"{scope} {state}")
        if failed or (selected and not count):
            raise CommandError(f"{failed} mismatches in {count} scopes")
