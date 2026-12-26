#!/bin/sh
# Dedicated private transport. Keep the credential out of argv and the AOF volume.
set -eu
case "${REDIS_PASSWORD:-}" in
    ''|*[!a-zA-Z0-9_-]*) echo "Invalid broker password format" >&2; exit 2;;
esac
test "${#REDIS_PASSWORD}" -ge 48 || exit 2
umask 077
config=$(mktemp /tmp/broker.XXXXXX)
cat > "$config" <<'CONFIG'
bind 0.0.0.0 -::
port 6379
protected-mode yes
dir /data
appendonly yes
appendfsync everysec
save ""
maxmemory 384mb
maxmemory-policy noeviction
CONFIG
printf 'requirepass %s\n' "$REDIS_PASSWORD" >> "$config"
unset REDIS_PASSWORD
if [ "$(id -u)" = 0 ]; then
    chown redis:redis "$config"
fi
exec /usr/local/bin/docker-entrypoint.sh redis-server "$config"
