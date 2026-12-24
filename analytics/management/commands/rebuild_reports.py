from datetime import date, timedelta
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from analytics.reporting import rebuild_days
from artists.customer_workspaces import collection_artists


class Command(BaseCommand):
    help = "Rebuild selected artist days in weekly chunks, plus the following day's delta."

    def add_arguments(self, parser):
        parser.add_argument("--artist", type=UUID)
        parser.add_argument("--since", type=date.fromisoformat, required=True)
        parser.add_argument("--until", type=date.fromisoformat, required=True)
        parser.add_argument("--apply", action="store_true")

    def handle(self, **o):
        artists = collection_artists()
        if o["artist"]:
            artists = artists.filter(pk=o["artist"])
        if not artists.exists() or o["until"]<o["since"]:
            raise CommandError("No matching workspace or invalid dates")
        for artist in artists:
            if o["apply"]:
                rebuild_days(artist,o["since"],o["until"]+timedelta(days=1))
            self.stdout.write(f"{artist.pk} {'rebuilt' if o['apply'] else 'preview'}")
