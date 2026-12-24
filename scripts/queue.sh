#!/bin/sh
set -eu
python -c 'from config.celery import broker_url; broker_url()'
case "$1" in
  collection)
    test "${ARTIST_SCRAPER_MODE:-}" = self_hosted
    python manage.py verify_official_artist_links --apply
    python manage.py configure_artist_sync --apply
    exec celery -A config.celery:app worker -n collection@%h -Q streaming,social,enrichment -c "${COLLECTION_CONCURRENCY:-2}" --prefetch-multiplier=1 --loglevel=WARNING
    ;;
  analytics)
    exec celery -A config.celery:app worker -n analytics@%h -Q analytics,marketing,reporting -c "${ANALYTICS_CONCURRENCY:-1}" --prefetch-multiplier=1 --loglevel=WARNING
    ;;
  beat)
    exec celery -A config.celery:app beat -s /tmp/beat-schedule --loglevel=WARNING
    ;;
  *) exit 2;;
esac
