#!/bin/bash
#===============================================================================
#
#          FILE: install.sh
#
#         USAGE: sudo ./install.sh [options]
#
#   DESCRIPTION: Installs the Rockcore MQTT proxy (standalone docker compose),
#                optionally the Home Assistant integration, and optionally
#                points the HF-LPT270 modules at the proxy.
#
#       OPTIONS: -h, --help            Show help
#                -y, --yes             Non-interactive (accept defaults)
#                -d, --dir DIR         Install directory (default /opt/rockcore-proxy)
#                --ha-config DIR       Home Assistant config dir (copies the integration
#                                      unless HACS already manages ha-rockcore)
#                --point-modules       Point discovered modules at the proxy (needed with -y)
#                --broadcast ADDR      Broadcast address for discovery (default 192.168.81.255)
#                --update              Update an existing installation
#                --uninstall           Restore modules, stop the proxy and remove it
#                --force               With --uninstall: remove even if a module revert failed
#
#  REQUIREMENTS: Docker, Docker Compose, git, python3
#
#===============================================================================

set -e

VERSION="1.0.0"
GITHUB_REPO="https://github.com/bobaoapae/ha-rockcore"
DEFAULT_INSTALL_DIR="/opt/rockcore-proxy"
STATE_DIR="/var/lib/rockcore-proxy"
ROLLBACK_FILE="${STATE_DIR}/rollback.json"

INSTALL_DIR=""
HA_CONFIG_DIR=""
NON_INTERACTIVE=false
POINT_MODULES=false
BROADCAST="192.168.81.255"
ACTION="install"
FORCE=false
LISTEN_PORT="${LISTEN_PORT:-1884}"

#-------------------------------------------------------------------------------
# Output
#-------------------------------------------------------------------------------

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
WHITE='\033[1;37m'
NC='\033[0m'

print_header() {
    echo -e "${CYAN}"
    echo "=================================================================="
    echo "            Rockcore MQTT Proxy - installer v${VERSION}"
    echo "=================================================================="
    echo -e "${NC}"
}

print_step() {
    echo -e "\n${BLUE}------------------------------------------------------------------${NC}"
    echo -e "${WHITE}  $1${NC}"
    echo -e "${BLUE}------------------------------------------------------------------${NC}\n"
}

print_success() { echo -e "${GREEN}OK  $1${NC}"; }
print_error()   { echo -e "${RED}ERR $1${NC}"; }
print_warning() { echo -e "${YELLOW}!   $1${NC}"; }
print_info()    { echo -e "${CYAN}i   $1${NC}"; }

#-------------------------------------------------------------------------------
# Utilities
#-------------------------------------------------------------------------------

DOCKER_COMPOSE=""

get_docker_compose_cmd() {
    if docker compose version &> /dev/null; then
        echo "docker compose"
    elif command -v docker-compose &> /dev/null; then
        echo "docker-compose"
    else
        echo ""
    fi
}

get_host_ip() {
    local ip=""
    if command -v ip &> /dev/null; then
        ip=$(ip route get 1.1.1.1 2>/dev/null | awk '/src/ {for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}' | head -1)
    fi
    if [ -z "$ip" ] && command -v hostname &> /dev/null; then
        ip=$(hostname -I 2>/dev/null | awk '{print $1}')
    fi
    [ -z "$ip" ] && ip="127.0.0.1"
    echo "$ip"
}

ask_yes_no() {
    local prompt="$1"
    local default="${2:-y}"
    if [ "$NON_INTERACTIVE" = true ]; then
        [ "$default" = "y" ] && return 0 || return 1
    fi
    local yn_prompt="[y/N]"
    [ "$default" = "y" ] && yn_prompt="[Y/n]"
    while true; do
        read -r -p "$prompt $yn_prompt: " yn
        yn=${yn:-$default}
        case $yn in
            [Yy]* ) return 0;;
            [Nn]* ) return 1;;
            * ) echo "Please answer y or n.";;
        esac
    done
}

# ask_input PROMPT DEFAULT VAR  (non-interactive: keeps DEFAULT)
ask_input() {
    local prompt="$1" default="$2" var_name="$3" input
    if [ "$NON_INTERACTIVE" = true ]; then
        printf -v "$var_name" '%s' "$default"
        return
    fi
    read -r -p "$prompt [$default]: " input
    printf -v "$var_name" '%s' "${input:-$default}"
}

check_root() {
    if [ "$EUID" -ne 0 ]; then
        print_error "Run as root (sudo ./install.sh ...)"
        exit 1
    fi
}

check_prerequisites() {
    print_step "Checking prerequisites"
    local missing=()
    command -v docker &> /dev/null && print_success "Docker" || missing+=("docker")
    DOCKER_COMPOSE=$(get_docker_compose_cmd)
    [ -n "$DOCKER_COMPOSE" ] && print_success "Docker Compose ($DOCKER_COMPOSE)" || missing+=("docker-compose")
    command -v git &> /dev/null && print_success "git" || missing+=("git")
    command -v python3 &> /dev/null && print_success "python3 ($(python3 --version 2>&1))" || missing+=("python3")
    if [ ${#missing[@]} -gt 0 ]; then
        print_error "Missing: ${missing[*]}"
        exit 1
    fi
    if ! docker info &> /dev/null; then
        print_error "Cannot talk to the Docker daemon"
        exit 1
    fi
}

port_listening() {
    ss -tln 2>/dev/null | grep -q ":$1 " || netstat -tln 2>/dev/null | grep -q ":$1 "
}

#-------------------------------------------------------------------------------
# Steps
#-------------------------------------------------------------------------------

fetch_repo() {
    print_step "Fetching ${GITHUB_REPO}"
    if [ -d "$INSTALL_DIR/.git" ]; then
        git -C "$INSTALL_DIR" fetch --depth 1 origin main
        git -C "$INSTALL_DIR" reset --hard origin/main
        print_success "Updated $INSTALL_DIR to origin/main"
    elif [ "$ACTION" = "update" ]; then
        print_error "No installation found in $INSTALL_DIR"
        exit 1
    else
        mkdir -p "$(dirname "$INSTALL_DIR")"
        git clone --depth 1 "$GITHUB_REPO.git" "$INSTALL_DIR"
        print_success "Cloned into $INSTALL_DIR"
    fi
    mkdir -p "$STATE_DIR"
}

write_env() {
    local env_file="$INSTALL_DIR/docker/.env"
    if [ -f "$env_file" ] && [ "$ACTION" = "update" ]; then
        print_info "Keeping existing $env_file"
        return
    fi
    print_step "Proxy configuration"
    local mqtt_host mqtt_port mqtt_user mqtt_password
    ask_input "Local MQTT broker host" "${MQTT_HOST:-127.0.0.1}" mqtt_host
    ask_input "Local MQTT broker port" "${MQTT_PORT:-1883}" mqtt_port
    ask_input "Local MQTT user" "${MQTT_USER:-}" mqtt_user
    if [ "$NON_INTERACTIVE" = true ]; then
        mqtt_password="${MQTT_PASSWORD:-}"
    else
        read -r -s -p "Local MQTT password (empty keeps \$MQTT_PASSWORD): " mqtt_password
        echo ""
        mqtt_password="${mqtt_password:-${MQTT_PASSWORD:-}}"
    fi
    umask 077
    cat > "$env_file" << EOF
LISTEN_PORT=${LISTEN_PORT}
UPSTREAM_HOST=${UPSTREAM_HOST:-www.bra-mq.rc-ess.com}
UPSTREAM_PORT=${UPSTREAM_PORT:-1883}
MQTT_HOST=${mqtt_host}
MQTT_PORT=${mqtt_port}
MQTT_USER=${mqtt_user}
MQTT_PASSWORD=${mqtt_password}
FORCE_LOCAL=${FORCE_LOCAL:-}
ALLOWED_IPS=${ALLOWED_IPS:-}
LOG_LEVEL=${LOG_LEVEL:-info}
EOF
    umask 022
    print_success "Wrote $env_file"
}

start_proxy() {
    print_step "Building and starting the container"
    (cd "$INSTALL_DIR/docker" && $DOCKER_COMPOSE up -d --build)
    local deadline=$((SECONDS + 60))
    while [ $SECONDS -lt $deadline ]; do
        if port_listening "$LISTEN_PORT"; then
            print_success "Proxy listening on port $LISTEN_PORT"
            return
        fi
        sleep 2
    done
    print_error "Port $LISTEN_PORT is not listening after 60 s; check: docker logs rockcore-mqtt-proxy"
    exit 1
}

install_integration() {
    [ -z "$HA_CONFIG_DIR" ] && return
    print_step "Home Assistant integration"
    if [ -f "$HA_CONFIG_DIR/.storage/hacs.repositories" ] && grep -q "ha-rockcore" "$HA_CONFIG_DIR/.storage/hacs.repositories"; then
        print_info "HACS manages ha-rockcore; not copying the integration"
        return
    fi
    mkdir -p "$HA_CONFIG_DIR/custom_components"
    rm -rf "$HA_CONFIG_DIR/custom_components/rockcore"
    cp -r "$INSTALL_DIR/custom_components/rockcore" "$HA_CONFIG_DIR/custom_components/rockcore"
    print_success "Copied custom_components/rockcore (restart Home Assistant to load it)"
}

point_modules() {
    print_step "Discovering modules (broadcast ${BROADCAST})"
    local found
    if ! found=$(python3 "$INSTALL_DIR/tools/hf_at.py" discover --broadcast "$BROADCAST"); then
        print_warning "Discovery failed"
        return
    fi
    local ips
    ips=$(printf '%s' "$found" | python3 -c 'import json,sys; [print(m["ip"]) for m in json.load(sys.stdin)]')
    if [ -z "$ips" ]; then
        print_info "No Rockcore modules found"
        return
    fi
    printf '%s\n' "$found" | python3 -c 'import json,sys; [print("  %s  %s  %s" % (m["ip"], m["mac"], m["MQTOPIC"])) for m in json.load(sys.stdin)]'
    local host_ip
    host_ip=$(get_host_ip)
    if [ "$POINT_MODULES" != true ]; then
        if [ "$NON_INTERACTIVE" = true ]; then
            print_info "Not pointing modules (use --point-modules)"
            return
        fi
        ask_yes_no "Point these modules at ${host_ip}:${LISTEN_PORT}?" "n" || return 0
    fi
    for ip in $ips; do
        if python3 "$INSTALL_DIR/tools/hf_at.py" set-netp "$ip" "$LISTEN_PORT" "$host_ip" --rollback "$ROLLBACK_FILE"; then
            print_success "$ip -> ${host_ip}:${LISTEN_PORT}"
        else
            print_warning "$ip: set-netp failed"
        fi
    done
    print_info "Rollback saved in $ROLLBACK_FILE"
}

# Refuse to delete anything that is not our own checkout.
check_install_dir() {
    local remote
    if [ ! -f "$INSTALL_DIR/rockcore-mqtt-proxy/config.yaml" ] || [ ! -d "$INSTALL_DIR/.git" ]; then
        print_error "$INSTALL_DIR does not look like a ha-rockcore checkout; not removing it"
        return 1
    fi
    remote=$(git -C "$INSTALL_DIR" remote get-url origin 2>/dev/null || true)
    case "$remote" in
        *bobaoapae/ha-rockcore*) return 0 ;;
    esac
    print_error "$INSTALL_DIR origin is '$remote', not bobaoapae/ha-rockcore; not removing it"
    return 1
}

uninstall() {
    print_step "Uninstalling"
    if [ "$NON_INTERACTIVE" != true ]; then
        ask_yes_no "Restore the modules, stop the proxy and remove $INSTALL_DIR?" "n" || exit 0
    fi
    check_install_dir || exit 1
    local failures=0
    if [ -f "$ROLLBACK_FILE" ]; then
        local ips
        ips=$(python3 -c 'import json,sys; [print(k) for k in json.load(open(sys.argv[1]))]' "$ROLLBACK_FILE")
        for ip in $ips; do
            if python3 "$INSTALL_DIR/tools/hf_at.py" revert "$ip" --rollback "$ROLLBACK_FILE"; then
                print_success "$ip restored"
            else
                print_warning "$ip: revert failed (rollback kept in $ROLLBACK_FILE)"
                failures=$((failures + 1))
            fi
        done
    fi
    if [ "$failures" -gt 0 ] && [ "$FORCE" != true ]; then
        print_error "$failures module(s) could not be restored; the proxy stays up so they keep working."
        print_error "Fix them (tools/hf_at.py revert <ip>) and run --uninstall again, or add --force."
        exit 1
    fi
    DOCKER_COMPOSE=$(get_docker_compose_cmd)
    if [ -f "$INSTALL_DIR/docker/docker-compose.yml" ] && [ -n "$DOCKER_COMPOSE" ]; then
        (cd "$INSTALL_DIR/docker" && $DOCKER_COMPOSE down)
    fi
    rm -rf "$INSTALL_DIR"
    print_success "Removed $INSTALL_DIR (rollback file left in $STATE_DIR)"
}

show_help() {
    sed -n '2,26p' "$0" | sed 's/^#//'
}

#-------------------------------------------------------------------------------
# Main
#-------------------------------------------------------------------------------

while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help) show_help; exit 0 ;;
        -y|--yes) NON_INTERACTIVE=true ;;
        -d|--dir) INSTALL_DIR="$2"; shift ;;
        --ha-config) HA_CONFIG_DIR="$2"; shift ;;
        --point-modules) POINT_MODULES=true ;;
        --broadcast) BROADCAST="$2"; shift ;;
        --update) ACTION="update" ;;
        --uninstall) ACTION="uninstall" ;;
        --force) FORCE=true ;;
        *) print_error "Unknown option: $1"; show_help; exit 1 ;;
    esac
    shift
done

INSTALL_DIR="${INSTALL_DIR:-$DEFAULT_INSTALL_DIR}"
print_header
check_root

if [ "$ACTION" = "uninstall" ]; then
    uninstall
    exit 0
fi

check_prerequisites
fetch_repo
write_env
start_proxy
install_integration
if [ "$ACTION" = "install" ] || [ "$POINT_MODULES" = true ]; then
    point_modules
fi

print_step "Done"
print_info "Logs:   docker logs -f rockcore-mqtt-proxy"
print_info "Status: mosquitto_sub -t rockcore/proxy/status -v"
print_info "Undo:   sudo $INSTALL_DIR/install.sh --uninstall"
