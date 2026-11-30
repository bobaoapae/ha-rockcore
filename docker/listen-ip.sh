#!/bin/bash
# Secondary IP + redirect for modules diverted by DNS (install.sh --listen-ip).
#
#   listen-ip.sh up|down <ip> <listen_port> [state_dir]
#
# up:   adds <ip>/32 to the interface of the default route (only if no
#       interface has it yet; refused if arping -D sees another host using it)
#       and puts "-d <ip> -p tcp --dport 1883 -j REDIRECT --to-ports <port>"
#       at the top of nat PREROUTING, ahead of Docker's jump (the host
#       mosquitto publishes 0.0.0.0:1883 through Docker). What was set up is
#       recorded in <state_dir>/listen-ip-added ("ip dev port added").
# down: removes what the marker records (not what the arguments say, so a
#       changed --listen-ip still cleans up the old one), then the rule for the
#       arguments if present. The IP is only removed if "up" added it.
# Run by rockcore-proxy-listen.service and every 5 min by its timer; safe to repeat.
set -euo pipefail

action="${1:-}"
addr="${2:-}"
port="${3:-}"
state="${4:-/var/lib/rockcore-proxy}"
marker="$state/listen-ip-added"

usage() { echo "usage: $0 up|down <ipv4> <listen_port> [state_dir]" >&2; exit 2; }
valid_ip() { [[ "$1" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; }
valid_port() { [[ "$1" =~ ^[0-9]{1,5}$ ]]; }

valid_ip "$addr" && valid_port "$port" || usage

rule_for() { echo "-d $1 -p tcp --dport 1883 -j REDIRECT --to-ports $2"; }

remove_rule() {  # remove_rule IP PORT
    local n=0
    # shellcheck disable=SC2046
    while iptables -t nat -C PREROUTING $(rule_for "$1" "$2") >/dev/null 2>&1; do
        iptables -t nat -D PREROUTING $(rule_for "$1" "$2")
        n=$((n + 1))
        [ "$n" -lt 10 ] || { echo "rule for $1 still present after 10 deletions" >&2; exit 1; }
    done
}

has_ip() { ip -o -4 addr show | awk '{print $4}' | cut -d/ -f1 | grep -qxF "$1"; }

case "$action" in
    up)
        dev=$(ip route show default | awk '{for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit }}')
        if [ -z "$dev" ]; then
            echo "no default route" >&2
            exit 1
        fi
        added=0
        if [ -f "$marker" ]; then
            read -r m_addr _ _ m_added < "$marker" || true
            [ "$m_addr" = "$addr" ] && [ "${m_added:-0}" = 1 ] && added=1
        fi
        if ! has_ip "$addr"; then
            if command -v arping >/dev/null 2>&1; then
                if ! arping -D -q -c 2 -w 3 -I "$dev" "$addr"; then
                    echo "$addr is already used by another host on $dev (arping -D); not adding it" >&2
                    exit 1
                fi
            fi
            ip addr add "$addr/32" dev "$dev"
            added=1
            echo "added $addr/32 to $dev"
        fi
        mkdir -p "$state"
        echo "$addr $dev $port $added" > "$marker"
        # Delete and re-insert so the rule is always first, even after Docker re-added its own.
        remove_rule "$addr" "$port"
        # shellcheck disable=SC2046
        iptables -t nat -I PREROUTING 1 $(rule_for "$addr" "$port")
        echo "redirect $addr:1883 -> :$port"
        ;;
    down)
        if [ -f "$marker" ]; then
            read -r m_addr m_dev m_port m_added < "$marker" || true
            if valid_ip "${m_addr:-}" && valid_port "${m_port:-}"; then
                remove_rule "$m_addr" "$m_port"
                if [ "${m_added:-0}" = 1 ] && ip -o -4 addr show dev "$m_dev" | awk '{print $4}' | grep -qxF "$m_addr/32"; then
                    ip addr del "$m_addr/32" dev "$m_dev"
                    echo "removed $m_addr/32 from $m_dev"
                fi
            fi
            rm -f "$marker"
        fi
        remove_rule "$addr" "$port"
        ;;
    *)
        usage
        ;;
esac
