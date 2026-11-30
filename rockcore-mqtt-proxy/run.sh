#!/usr/bin/env bash
# ==============================================================================
# Rockcore MQTT Proxy
# Add-on mode (/data/options.json present): options via bashio, and the
# Supervisor MQTT service when mqtt_host is empty.
# Standalone mode: configuration comes from environment variables.
# ==============================================================================
set -e

if [ -f /data/options.json ] && [ -f /usr/lib/bashio/bashio.sh ]; then
    # shellcheck disable=SC1091
    source /usr/lib/bashio/bashio.sh
    export LISTEN_PORT="$(bashio::config 'listen_port')"
    export UPSTREAM_HOST="$(bashio::config 'upstream_host')"
    export UPSTREAM_PORT="$(bashio::config 'upstream_port')"
    export FORCE_LOCAL="$(bashio::config 'force_local' '')"
    export ALLOWED_IPS="$(bashio::config 'allowed_ips' '')"
    export LOG_LEVEL="$(bashio::config 'log_level')"
    export KEEP_NETP="$(bashio::config 'keep_netp' '')"
    export KEEP_NETP_HOST="$(bashio::config 'keep_netp_host' '')"
    export KEEP_NETP_PORT="$(bashio::config 'keep_netp_port' '0')"
    export KEEP_NETP_INTERVAL="$(bashio::config 'keep_netp_interval' '60')"
    export KEEP_NETP_STABLE="$(bashio::config 'keep_netp_stable' '180')"
    export KEEP_NETP_PROBE="$(bashio::config 'keep_netp_probe' '10')"
    export KEEP_NETP_CONFIRM="$(bashio::config 'keep_netp_confirm' '600')"
    MQTT_HOST="$(bashio::config 'mqtt_host' '')"
    if [ -z "$MQTT_HOST" ] && bashio::services.available "mqtt"; then
        bashio::log.info "Using the MQTT broker from the Supervisor"
        export MQTT_HOST="$(bashio::services mqtt 'host')"
        export MQTT_PORT="$(bashio::services mqtt 'port')"
        export MQTT_USER="$(bashio::services mqtt 'username')"
        export MQTT_PASSWORD="$(bashio::services mqtt 'password')"
    else
        export MQTT_HOST
        export MQTT_PORT="$(bashio::config 'mqtt_port')"
        export MQTT_USER="$(bashio::config 'mqtt_user' '')"
        export MQTT_PASSWORD="$(bashio::config 'mqtt_password' '')"
    fi
fi

echo "Rockcore MQTT Proxy: listen :${LISTEN_PORT:-1884}, upstream ${UPSTREAM_HOST:-www.bra-mq.rc-ess.com}:${UPSTREAM_PORT:-1883}, mirror ${MQTT_HOST:-<disabled>}:${MQTT_PORT:-1883}, keep_netp ${KEEP_NETP:-<off>}"

cd /app
exec python3 -m app
