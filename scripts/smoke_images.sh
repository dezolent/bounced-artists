#!/bin/sh
set -eu
smoke_compose() {
    docker compose --env-file /dev/null -p "bounced-smoke-$$" -f deploy/smoke/compose.yaml "$@"
}
trap 'smoke_compose down --timeout 75' EXIT
smoke_compose run --rm setup
smoke_compose up -d collection analytics beat
smoke_compose run --rm check
smoke_compose stop beat analytics collection
smoke_compose run --rm cron
smoke_compose run --rm check python /smoke/check.py verify
