#!/bin/sh
set -eu
python -c 'from config.celery import broker_url; broker_url()'
test "${ARTIST_SYNC_MODE:-cron}" = queue
test -z "${ARTIST_HOSTED_FALLBACK:-}"
export ARTIST_QUEUE_ROLE="$1"
case "$1" in
  collection)
    test "${ARTIST_SCRAPER_MODE:-}" = self_hosted
    python manage.py verify_official_artist_links --apply
    python manage.py configure_artist_sync --apply
    exec celery --quiet -A config.celery:app worker -n collection@%h -Q streaming,social,enrichment -c "${COLLECTION_CONCURRENCY:-2}" --prefetch-multiplier=1 --loglevel=WARNING
    ;;
  analytics)
    test "${ARTIST_SCRAPER_MODE:-}" = self_hosted
    exec celery --quiet -A config.celery:app worker -n analytics@%h -Q analytics,marketing,reporting -c "${ANALYTICS_CONCURRENCY:-1}" --prefetch-multiplier=1 --loglevel=WARNING
    ;;
  beat)
    exec celery --quiet -A config.celery:app beat --loglevel=WARNING
    ;;
  *) exit 2;;
esac
