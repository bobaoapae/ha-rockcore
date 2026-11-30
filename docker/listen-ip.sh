#!/bin/bash
# Secondary IP + redirect for modules diverted by DNS (install.sh --listen-ip).
#
#   listen-ip.sh up|down <ip> <listen_port> [state_dir]
#
# up:   adds <ip>/32 to the interface of the default route (only if no
#       interface has it yet; remembered in <state_dir>/listen-ip-added) and
#       puts "-d <ip> -p tcp --dport 1883 -j REDIRECT --to-ports <listen_port>"
#       at the top of nat PREROUTING, ahead of Docker's jump (the host
#       mosquitto publishes 0.0.0.0:1883 through Docker).
# down: removes the rule and, if "up" added it, the IP.
# Run by rockcore-proxy-listen.service; safe to run repeatedly.
set -euo pipefail

action="${1:-}"
addr="${2:-}"
port="${3:-}"
state="${4:-/var/lib/rockcore-proxy}"
marker="$state/listen-ip-added"

if [[ ! "$addr" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || [[ ! "$port" =~ ^[0-9]{1,5}$ ]]; then
    echo "usage: $0 up|down <ipv4> <listen_port> [state_dir]" >&2
    exit 2
fi
rule=(-d "$addr" -p tcp --dport 1883 -j REDIRECT --to-ports "$port")

rule_present() { iptables -t nat -C PREROUTING "${rule[@]}" >/dev/null 2>&1; }

remove_rule() {
    local n=0
    while rule_present; do
        iptables -t nat -D PREROUTING "${rule[@]}"
        n=$((n + 1))
        [ "$n" -lt 10 ] || { echo "rule still present after 10 deletions" >&2; exit 1; }
    done
}

case "$action" in
    up)
        dev=$(ip route show default | awk '{for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit }}')
        if [ -z "$dev" ]; then
            echo "no default route" >&2
            exit 1
        fi
        if ! ip -o -4 addr show | awk '{print $4}' | cut -d/ -f1 | grep -qxF "$addr"; then
            ip addr add "$addr/32" dev "$dev"
            mkdir -p "$state"
            echo "$addr $dev" > "$marker"
            echo "added $addr/32 to $dev"
        fi
        # Delete and re-insert so the rule is always first, even after Docker re-added its own.
        remove_rule
        iptables -t nat -I PREROUTING 1 "${rule[@]}"
        echo "redirect $addr:1883 -> :$port"
        ;;
    down)
        remove_rule
        if [ -f "$marker" ]; then
            read -r m_addr m_dev < "$marker"
            if [ "$m_addr" = "$addr" ] && ip -o -4 addr show dev "$m_dev" | awk '{print $4}' | grep -qxF "$addr/32"; then
                ip addr del "$addr/32" dev "$m_dev"
                echo "removed $addr/32 from $m_dev"
            fi
            rm -f "$marker"
        fi
        ;;
    *)
        echo "usage: $0 up|down <ipv4> <listen_port> [state_dir]" >&2
        exit 2
        ;;
esac
