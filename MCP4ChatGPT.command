#!/bin/sh
set -eu

ROOT="$(cd "$(dirname "$0")" && pwd)"
MCP_BIND_HOST="${MCP_BIND_HOST:-127.0.0.1}"
MCP_BIND_PORT="${MCP_BIND_PORT:-8766}"
MCP_PUBLIC_BASE_URL="${MCP_PUBLIC_BASE_URL:-http://127.0.0.1:${MCP_BIND_PORT}}"
MCP_EXTERNAL_TUNNEL="${MCP_EXTERNAL_TUNNEL:-0}"
MCP_HEALTH_HOST="${MCP_HEALTH_HOST:-127.0.0.1}"
MCP_COMPUTER_MODE="${MCP_COMPUTER_MODE:-off}"
MCP_COMPUTER_ALLOWED_APPS="${MCP_COMPUTER_ALLOWED_APPS:-}"
MCP_COMPUTER_BACKEND="${MCP_COMPUTER_BACKEND:-auto}"
MCP_PERSONAL_FULL_ACCESS="${MCP_PERSONAL_FULL_ACCESS:-0}"
export MCP_BIND_HOST MCP_BIND_PORT MCP_PUBLIC_BASE_URL MCP_EXTERNAL_TUNNEL MCP_HEALTH_HOST
export MCP_COMPUTER_MODE MCP_COMPUTER_ALLOWED_APPS MCP_COMPUTER_BACKEND MCP_PERSONAL_FULL_ACCESS
LOCAL_HEALTH=""
PUBLIC_HEALTH="${MCP_PUBLIC_BASE_URL%/}/health"
CONNECTOR_URL="${MCP_PUBLIC_BASE_URL%/}/mcp"
SERVICE_PID_FILE="$ROOT/tmp.service.pid"
TUNNEL_PID_FILE="$ROOT/tmp.cloudflared.pid"
SERVICE_PATTERN="[m]cp4chatgpt.runtime"
TUNNEL_PATTERN="[c]loudflared tunnel --config .*cloudflared-mcp4chatgpt.yml run mcp4chatgpt"

health_host() {
  if [ -n "$MCP_HEALTH_HOST" ]; then
    echo "$MCP_HEALTH_HOST"
    return 0
  fi
  case "$MCP_BIND_HOST" in
    0.0.0.0|::) echo "127.0.0.1" ;;
    *) echo "$MCP_BIND_HOST" ;;
  esac
}

external_tunnel_enabled() {
  case "$MCP_EXTERNAL_TUNNEL" in
    1|true|TRUE|yes|YES|on|ON) return 0 ;;
    *) return 1 ;;
  esac
}

LOCAL_HEALTH="http://$(health_host):${MCP_BIND_PORT}/health"

usage() {
  cat <<EOF
MCP4ChatGPT control

Usage:
  ./MCP4ChatGPT.command start       Start with safe local defaults
  ./MCP4ChatGPT.command start-public
                                    Start/restart safe public OAuth profile
  ./MCP4ChatGPT.command start-full  Start explicit full-access self-use profile
  ./MCP4ChatGPT.command stop        Stop MCP service and optional Cloudflare Tunnel
  ./MCP4ChatGPT.command restart     Restart with safe local defaults
  ./MCP4ChatGPT.command restart-public
                                    Restart safe public OAuth profile
  ./MCP4ChatGPT.command restart-full
                                    Restart explicit full-access self-use profile
  ./MCP4ChatGPT.command clean-restart
                                    Stop, clean Codex/co-te helpers, then start
  ./MCP4ChatGPT.command status      Show process and health status
  ./MCP4ChatGPT.command check       Run public/local health checks
  ./MCP4ChatGPT.command logs        Open log directory in Finder
  ./MCP4ChatGPT.command tail        Tail service/tunnel/audit logs
  ./MCP4ChatGPT.command rotate-logs Rotate/compress old logs
  ./MCP4ChatGPT.command cleanup     Audit Codex/co-te helper process residue
  ./MCP4ChatGPT.command url         Print ChatGPT Connector URL

Double-clicking this .command file opens an interactive menu.
EOF
}

rotate_logs() {
  "$ROOT/scripts/rotate_logs.sh"
}

service_pid() {
  if [ -f "$SERVICE_PID_FILE" ]; then
    pid="$(cat "$SERVICE_PID_FILE" 2>/dev/null || true)"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      echo "$pid"
      return 0
    fi
    rm -f "$SERVICE_PID_FILE"
  fi

  # Foreground starts from Terminal/Codex do not write tmp.service.pid.
  pgrep -f "$SERVICE_PATTERN" | head -n 1 || true
}

tunnel_pid() {
  if [ -f "$TUNNEL_PID_FILE" ]; then
    pid="$(cat "$TUNNEL_PID_FILE" 2>/dev/null || true)"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      echo "$pid"
      return 0
    fi
    rm -f "$TUNNEL_PID_FILE"
  fi

  # The match is restricted to this project's named tunnel config.
  pgrep -f "$TUNNEL_PATTERN" | head -n 1 || true
}

local_ok() {
  curl -fsS --connect-timeout 5 --max-time 8 "$LOCAL_HEALTH" >/dev/null 2>&1
}

public_ok() {
  curl -fsS --connect-timeout 10 --max-time 15 "$PUBLIC_HEALTH" >/dev/null 2>&1
}

# Discover the running service without modifying the selected startup profile.
runtime_connector() {
  curl -fsS --connect-timeout 3 --max-time 5 "${LOCAL_HEALTH%/health}/.well-known/oauth-protected-resource/mcp" 2>/dev/null | python3 -c '
import json, sys
from urllib.parse import urlsplit
url = json.load(sys.stdin)["resource"]
parts = urlsplit(url)
if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None or parts.password is not None or parts.query or parts.fragment or not parts.path.endswith("/mcp"):
    raise ValueError("Invalid MCP resource URL")
print(url)
' 2>/dev/null
}

is_local_endpoint() {
  python3 - "$1" <<'PYHOST'
import ipaddress
import socket
import sys
from urllib.parse import urlsplit

host = (urlsplit(sys.argv[1]).hostname or "").rstrip(".").lower()
try:
    ip = ipaddress.ip_address(host)
except ValueError:
    try:
        ip = ipaddress.ip_address(socket.inet_aton(host))
    except OSError:
        sys.exit(0 if host == "localhost" or host.endswith(".localhost") else 1)
sys.exit(0 if not ip.is_global else 1)
PYHOST
}

select_health_endpoint() {
  if external_tunnel_enabled && ! is_local_endpoint "$PUBLIC_HEALTH"; then
    return 0
  fi
  if [ -n "$1" ] && ! is_local_endpoint "$1"; then
    PUBLIC_HEALTH="${1%/mcp}/health"
  elif external_tunnel_enabled && is_local_endpoint "$PUBLIC_HEALTH"; then
    echo "External tunnel requires a public health URL." >&2
    return 1
  fi
}

curl_with_retries() {
  url="$1"
  attempts="${2:-3}"
  i=1
  while [ "$i" -le "$attempts" ]; do
    if curl -fsS --connect-timeout 10 --max-time 15 "$url"; then
      return 0
    fi
    if [ "$i" -lt "$attempts" ]; then
      echo "Attempt $i failed; retrying..." >&2
      sleep 2
    fi
    i=$((i + 1))
  done
  return 1
}

status() (
  rotate_logs >/dev/null 2>&1 || true
  spid="$(service_pid)"
  tpid="$(tunnel_pid)"

  if [ -n "$spid" ]; then
    echo "MCP service: running pid=$spid"
  else
    echo "MCP service: stopped"
  fi

  actual_connector=""
  if local_ok; then
    echo "Local health: ok ($LOCAL_HEALTH)"
    actual_connector=$(runtime_connector) || actual_connector=""
  else
    echo "Local health: unavailable ($LOCAL_HEALTH)"
  fi

  if external_tunnel_enabled; then
    echo "Cloudflare Tunnel: external"
  elif [ -n "$tpid" ]; then
    echo "Cloudflare Tunnel: running pid=$tpid"
  elif [ -n "$actual_connector" ] && [ "$actual_connector" != "${LOCAL_HEALTH%/health}/mcp" ]; then
    echo "Cloudflare Tunnel: not tracked locally (external management possible)"
  else
    echo "Cloudflare Tunnel: stopped"
  fi

  if select_health_endpoint "$actual_connector" && public_ok; then
    echo "Public health: ok ($PUBLIC_HEALTH)"
  else
    echo "Public health: unavailable ($PUBLIC_HEALTH)"
  fi

  echo "Running Connector URL: ${actual_connector:-unknown}"
  echo "Selected profile Connector URL: $CONNECTOR_URL"
  echo "Selected profile bind host: $MCP_BIND_HOST"
)

enable_public_profile() {
  MCP_TOOL_EXPOSURE="${MCP_PUBLIC_TOOL_EXPOSURE:-compact}"
  export MCP_TOOL_EXPOSURE
  MCP_BIND_HOST="${MCP_PUBLIC_BIND_HOST:-0.0.0.0}"
  MCP_PUBLIC_BASE_URL="${MCP_PUBLIC_PROFILE_BASE_URL:-https://mcp.runzhe.uk}"
  MCP_EXTERNAL_TUNNEL="${MCP_PUBLIC_EXTERNAL_TUNNEL:-1}"
  MCP_COMPUTER_MODE="off"
  MCP_COMPUTER_ALLOWED_APPS=""
  MCP_COMPUTER_BACKEND="auto"
  MCP_PERSONAL_FULL_ACCESS="0"
  export MCP_BIND_HOST MCP_PUBLIC_BASE_URL MCP_EXTERNAL_TUNNEL
  export MCP_COMPUTER_MODE MCP_COMPUTER_ALLOWED_APPS MCP_COMPUTER_BACKEND MCP_PERSONAL_FULL_ACCESS
  LOCAL_HEALTH="http://$(health_host):${MCP_BIND_PORT}/health"
  PUBLIC_HEALTH="${MCP_PUBLIC_BASE_URL%/}/health"
  CONNECTOR_URL="${MCP_PUBLIC_BASE_URL%/}/mcp"
}

restart_public_profile() {
  enable_public_profile
  stop_all
  start_all
}

enable_full_access_profile() {
  MCP_BIND_HOST="${MCP_FULL_BIND_HOST:-0.0.0.0}"
  MCP_PUBLIC_BASE_URL="${MCP_FULL_PUBLIC_BASE_URL:-https://mcp.runzhe.uk}"
  MCP_EXTERNAL_TUNNEL="${MCP_FULL_EXTERNAL_TUNNEL:-1}"
  MCP_COMPUTER_MODE="${MCP_FULL_COMPUTER_MODE:-interact}"
  MCP_COMPUTER_ALLOWED_APPS="${MCP_FULL_COMPUTER_ALLOWED_APPS:-*}"
  MCP_COMPUTER_BACKEND="${MCP_FULL_COMPUTER_BACKEND:-auto}"
  MCP_PERSONAL_FULL_ACCESS="${MCP_FULL_PERSONAL_FULL_ACCESS:-1}"
  MCP_TOOL_EXPOSURE="${MCP_FULL_TOOL_EXPOSURE:-compact}"
  export MCP_BIND_HOST MCP_PUBLIC_BASE_URL MCP_EXTERNAL_TUNNEL MCP_TOOL_EXPOSURE
  export MCP_COMPUTER_MODE MCP_COMPUTER_ALLOWED_APPS MCP_COMPUTER_BACKEND MCP_PERSONAL_FULL_ACCESS
  LOCAL_HEALTH="http://$(health_host):${MCP_BIND_PORT}/health"
  PUBLIC_HEALTH="${MCP_PUBLIC_BASE_URL%/}/health"
  CONNECTOR_URL="${MCP_PUBLIC_BASE_URL%/}/mcp"
}

start_full_access() {
  enable_full_access_profile
  start_all
}

restart_full_access() {
  enable_full_access_profile
  stop_all
  start_all
}

start_all() (
  mkdir -p "$ROOT/logs" "$ROOT/data" || return 1
  rotate_logs || return 1

  if local_ok; then
    spid="$(service_pid)"
    echo "MCP service already healthy${spid:+: pid=$spid}"
  else
    echo "Starting MCP service..."
    "$ROOT/scripts/start.sh" || return 1
  fi

  if ! local_ok; then
    echo "MCP service did not become healthy." >&2
    return 1
  fi

  if external_tunnel_enabled; then
    status
    return 0
  fi

  actual_connector=$(runtime_connector) || actual_connector=""
  select_health_endpoint "$actual_connector" || return 1
  if public_ok; then
    tpid="$(tunnel_pid)"
    echo "Cloudflare Tunnel already healthy${tpid:+: pid=$tpid}"
  else
    if [ -n "$(tunnel_pid)" ]; then
      echo "Cloudflare Tunnel process exists but public health is not ready."
      echo "Check logs with: ./MCP4ChatGPT.command tail"
      return 1
    fi
    echo "Starting Cloudflare Tunnel..."
    MCP_TUNNEL_HEALTH_URL="$PUBLIC_HEALTH" "$ROOT/scripts/start_tunnel.sh" || return 1
  fi

  echo
  status
)

stop_pid() {
  label="$1"
  pid="$2"
  pid_file="$3"

  if [ -z "$pid" ]; then
    echo "$label: not running"
    [ -n "$pid_file" ] && rm -f "$pid_file"
    return 0
  fi

  echo "Stopping $label: pid=$pid"
  kill "$pid" 2>/dev/null || true
  for _ in 1 2 3 4 5; do
    if ! kill -0 "$pid" 2>/dev/null; then
      [ -n "$pid_file" ] && rm -f "$pid_file"
      echo "$label stopped"
      return 0
    fi
    sleep 1
  done

  echo "$label did not exit cleanly; force stopping"
  kill -9 "$pid" 2>/dev/null || true
  [ -n "$pid_file" ] && rm -f "$pid_file"
}

stop_all() {
  if external_tunnel_enabled; then
    echo "Cloudflare Tunnel: managed externally"
  else
    stop_pid "Cloudflare Tunnel" "$(tunnel_pid)" "$TUNNEL_PID_FILE"
  fi
  stop_pid "MCP service" "$(service_pid)" "$SERVICE_PID_FILE"
}

restart_all() {
  stop_all
  start_all
}

check_all() (
  rotate_logs >/dev/null 2>&1 || true
  echo "Checking local health..."
  curl_with_retries "$LOCAL_HEALTH" 3 || return 1
  echo
  actual_connector=$(runtime_connector) || {
    echo "Unable to discover the running MCP resource URL." >&2
    return 1
  }
  select_health_endpoint "$actual_connector" || return 1
  actual_base="${PUBLIC_HEALTH%/health}"
  echo "Checking public health..."
  curl_with_retries "$actual_base/health" 3 || return 1
  echo
  echo "Checking OAuth discovery..."
  resource=$(curl_with_retries "$actual_base/.well-known/oauth-protected-resource/mcp" 3) || return 1
  metadata_url=$(printf '%s' "$resource" | python3 -c '
import json, sys
from urllib.parse import urlsplit
issuer = urlsplit(json.load(sys.stdin)["authorization_servers"][0])
print(issuer._replace(path="/.well-known/oauth-authorization-server" + issuer.path.rstrip("/"), query="", fragment="").geturl())
') || return 1
  metadata=$(curl_with_retries "$metadata_url" 3) || return 1
  printf '%s\n' "$metadata" | python3 -m json.tool
)

open_logs() {
  mkdir -p "$ROOT/logs"
  open "$ROOT/logs"
}

tail_logs() {
  mkdir -p "$ROOT/logs"
  touch "$ROOT/logs/service.out.log" "$ROOT/logs/service.err.log" \
    "$ROOT/logs/cloudflared.out.log" "$ROOT/logs/cloudflared.err.log" \
    "$ROOT/logs/audit.jsonl"
  tail -n 80 -f \
    "$ROOT/logs/service.out.log" \
    "$ROOT/logs/service.err.log" \
    "$ROOT/logs/cloudflared.out.log" \
    "$ROOT/logs/cloudflared.err.log" \
    "$ROOT/logs/audit.jsonl"
}

cleanup_helpers() {
  "$ROOT/scripts/cleanup_codex_co_te.sh" --dry-run
}

clean_restart_all() {
  echo "Stopping MCP service and Cloudflare Tunnel..."
  stop_all
  echo
  echo "Cleaning known Codex/co-te helper residue..."
  "$ROOT/scripts/cleanup_codex_co_te.sh" --kill --min-age-sec 0
  sleep 2
  echo
  echo "Remaining helper audit:"
  "$ROOT/scripts/cleanup_codex_co_te.sh" --dry-run
  echo
  echo "Starting MCP service and Cloudflare Tunnel..."
  start_all
}

interactive_menu() {
  while true; do
    clear 2>/dev/null || true
    status
    cat <<EOF

Choose an action:
  1) Start current profile (fresh menu defaults to LOCAL ONLY)
  2) Stop
  3) Restart current profile (fresh menu defaults to LOCAL ONLY)
  4) Check health
  5) Tail logs
  6) Open logs folder
  7) Rotate/compress old logs
  8) Audit Codex/co-te helpers
  9) Clean-restart MCP and helpers
  10) Print Connector URL
  11) Start personal full-access PUBLIC profile
  12) Restart personal full-access PUBLIC profile (ChatGPT / 4GPT)
  13) Start/restart safe public OAuth profile
  q) Quit
EOF
    printf "> "
    read choice || exit 0
    set +e
    case "$choice" in
      1) start_all; action_status=$? ;;
      2) stop_all; action_status=$? ;;
      3) restart_all; action_status=$? ;;
      4) check_all; action_status=$? ;;
      5) tail_logs; action_status=$? ;;
      6) open_logs; action_status=$? ;;
      7) rotate_logs; action_status=$? ;;
      8) cleanup_helpers; action_status=$? ;;
      9) clean_restart_all; action_status=$? ;;
      10) echo "$CONNECTOR_URL"; action_status=$? ;;
      11) start_full_access; action_status=$? ;;
      12) restart_full_access; action_status=$? ;;
      13) restart_public_profile; action_status=$? ;;
      q|Q) exit 0 ;;
      *) echo "Unknown choice: $choice"; action_status=2 ;;
    esac
    set -e
    if [ "$action_status" -ne 0 ]; then
      echo
      echo "Action exited with status $action_status."
    fi
    echo
    printf "Press Enter to continue..."
    read _ || exit 0
  done
}

cmd="${1:-menu}"
case "$cmd" in
  start) start_all ;;
  start-public|public-start) restart_public_profile ;;
  start-full|full-start) start_full_access ;;
  stop) stop_all ;;
  restart) restart_all ;;
  restart-public|public-restart) restart_public_profile ;;
  restart-full|full-restart) restart_full_access ;;
  clean-restart|restart-clean) clean_restart_all ;;
  status) status ;;
  check) check_all ;;
  logs) open_logs ;;
  tail) tail_logs ;;
  rotate-logs) rotate_logs ;;
  cleanup) cleanup_helpers ;;
  url) echo "$CONNECTOR_URL" ;;
  menu) interactive_menu ;;
  -h|--help|help) usage ;;
  *)
    echo "Unknown command: $cmd"
    echo
    usage
    exit 2
    ;;
esac
