#!/bin/sh
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PID_FILE="$ROOT/tmp.service.pid"
OUT_LOG="$ROOT/logs/service.out.log"
ERR_LOG="$ROOT/logs/service.err.log"
LAUNCHD_LABEL="com.vickers.mcp4chatgpt"
LAUNCHD_PLIST="$ROOT/deploy/$LAUNCHD_LABEL.plist"
LAUNCHD_SERVICE="gui/$(id -u)/$LAUNCHD_LABEL"
TMUX_SESSION="mcp4chatgpt"
SERVICE_PATTERN="[m]cp4chatgpt.runtime"
MCP_BIND_HOST="${MCP_BIND_HOST:-127.0.0.1}"
MCP_BIND_PORT="${MCP_BIND_PORT:-8766}"
MCP_HEALTH_HOST="${MCP_HEALTH_HOST:-127.0.0.1}"
MCP_PUBLIC_BASE_URL="${MCP_PUBLIC_BASE_URL:-http://127.0.0.1:${MCP_BIND_PORT}}"
MCP_EXTERNAL_TUNNEL="${MCP_EXTERNAL_TUNNEL:-0}"
MCP_COMPUTER_MODE="${MCP_COMPUTER_MODE:-off}"
MCP_COMPUTER_ALLOWED_APPS="${MCP_COMPUTER_ALLOWED_APPS:-}"
MCP_COMPUTER_BACKEND="${MCP_COMPUTER_BACKEND:-auto}"
MCP_PERSONAL_FULL_ACCESS="${MCP_PERSONAL_FULL_ACCESS:-0}"
export MCP_BIND_HOST MCP_BIND_PORT MCP_HEALTH_HOST MCP_PUBLIC_BASE_URL MCP_EXTERNAL_TUNNEL
export MCP_COMPUTER_MODE MCP_COMPUTER_ALLOWED_APPS MCP_COMPUTER_BACKEND MCP_PERSONAL_FULL_ACCESS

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

LOCAL_HEALTH="http://$(health_host):${MCP_BIND_PORT}/health"

mkdir -p "$ROOT/logs" "$ROOT/data"

if command -v tmux >/dev/null 2>&1 && [ "${MCP_USE_LAUNCHD:-0}" != "1" ]; then
  if tmux has-session -t "$TMUX_SESSION" 2>/dev/null; then
    detected_pid="$(pgrep -f "$SERVICE_PATTERN" | head -n 1 || true)"
    if [ -n "$detected_pid" ]; then
      echo "$detected_pid" > "$PID_FILE"
      echo "MCP4ChatGPT is already running in tmux: pid=$detected_pid"
      exit 0
    fi
    tmux kill-session -t "$TMUX_SESSION" 2>/dev/null || true
  fi

  # Explicit profile settings must reach new panes even in an existing tmux server.
  set --
  if [ -n "${MCP_TOOL_EXPOSURE:-}" ]; then
    set -- "$@" -e "MCP_TOOL_EXPOSURE=$MCP_TOOL_EXPOSURE"
  fi
  if [ -n "${MCP_PROJECT_ROOT:-}" ]; then
    set -- "$@" -e "MCP_PROJECT_ROOT=$MCP_PROJECT_ROOT"
  fi
  if [ -n "${PYTHON_BIN:-}" ]; then
    set -- "$@" -e "PYTHON_BIN=$PYTHON_BIN"
  fi
  tmux new-session -d "$@" \
    -e "MCP_BIND_HOST=$MCP_BIND_HOST" \
    -e "MCP_BIND_PORT=$MCP_BIND_PORT" \
    -e "MCP_HEALTH_HOST=$MCP_HEALTH_HOST" \
    -e "MCP_PUBLIC_BASE_URL=$MCP_PUBLIC_BASE_URL" \
    -e "MCP_EXTERNAL_TUNNEL=$MCP_EXTERNAL_TUNNEL" \
    -e "MCP_COMPUTER_MODE=$MCP_COMPUTER_MODE" \
    -e "MCP_COMPUTER_ALLOWED_APPS=$MCP_COMPUTER_ALLOWED_APPS" \
    -e "MCP_COMPUTER_BACKEND=$MCP_COMPUTER_BACKEND" \
    -e "MCP_PERSONAL_FULL_ACCESS=$MCP_PERSONAL_FULL_ACCESS" \
    -s "$TMUX_SESSION" -c "$ROOT" "$ROOT/scripts/dev.sh > '$OUT_LOG' 2> '$ERR_LOG'"
  ok=0
  # Downstream stdio servers can take longer than five seconds to initialize.
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do
    sleep 1
    if curl -fsS "$LOCAL_HEALTH" >/dev/null 2>&1; then
      ok=1
      break
    fi
  done

  if [ "$ok" = "1" ]; then
    detected_pid="$(pgrep -f "$SERVICE_PATTERN" | head -n 1 || true)"
    if [ -n "$detected_pid" ]; then
      echo "$detected_pid" > "$PID_FILE"
      echo "MCP4ChatGPT started in tmux: pid=$detected_pid"
    else
      rm -f "$PID_FILE"
      echo "MCP4ChatGPT started in tmux"
    fi
    echo "Local health: $LOCAL_HEALTH"
    exit 0
  fi

  echo "MCP4ChatGPT failed to start in tmux. Cleaning up."
  tmux kill-session -t "$TMUX_SESSION" 2>/dev/null || true
  rm -f "$PID_FILE"
  echo "--- stderr (last 120 lines) ---"
  sed -n '1,120p' "$ERR_LOG" 2>/dev/null || true
  exit 1
fi

if [ "${MCP_USE_LAUNCHD:-0}" = "1" ] && [ "$(uname -s)" = "Darwin" ] && command -v launchctl >/dev/null 2>&1 && [ -f "$LAUNCHD_PLIST" ]; then
  if ! launchctl print "$LAUNCHD_SERVICE" >/dev/null 2>&1; then
    launchctl bootstrap "gui/$(id -u)" "$LAUNCHD_PLIST"
  fi
  launchctl kickstart -k "$LAUNCHD_SERVICE"

  ok=0
  for _ in 1 2 3 4 5; do
    sleep 1
    if curl -fsS "$LOCAL_HEALTH" >/dev/null 2>&1; then
      ok=1
      break
    fi
  done

  if [ "$ok" = "1" ]; then
    detected_pid="$(pgrep -f "$SERVICE_PATTERN" | head -n 1 || true)"
    if [ -n "$detected_pid" ]; then
      echo "$detected_pid" > "$PID_FILE"
      echo "MCP4ChatGPT started with launchd: pid=$detected_pid"
    else
      rm -f "$PID_FILE"
      echo "MCP4ChatGPT started with launchd"
    fi
    echo "Local health: $LOCAL_HEALTH"
    exit 0
  fi

  echo "MCP4ChatGPT failed to start with launchd."
  echo "--- launchd status ---"
  launchctl print "$LAUNCHD_SERVICE" 2>/dev/null || true
  echo "--- stderr (last 120 lines) ---"
  sed -n '1,120p' "$ERR_LOG" 2>/dev/null || true
  exit 1
fi

if [ -f "$PID_FILE" ]; then
  old_pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null; then
    echo "MCP4ChatGPT is already running: pid=$old_pid"
    exit 0
  fi
fi

cd "$ROOT"
nohup "$ROOT/scripts/dev.sh" </dev/null > "$OUT_LOG" 2> "$ERR_LOG" &
pid="$!"
echo "$pid" > "$PID_FILE"

# Wait up to 5 seconds (1 s intervals) for the health endpoint to respond.
ok=0
for i in 1 2 3 4 5; do
  sleep 1
  if kill -0 "$pid" 2>/dev/null && curl -fsS "$LOCAL_HEALTH" >/dev/null 2>&1; then
    ok=1
    break
  fi
done

if [ "$ok" = "1" ]; then
  echo "MCP4ChatGPT started: pid=$pid"
  echo "Local health: $LOCAL_HEALTH"
  exit 0
fi

# Startup failed — kill the orphaned process and remove the PID file so the
# next invocation of start.sh does not mistakenly report "already running".
echo "MCP4ChatGPT failed to start. Cleaning up."
kill "$pid" 2>/dev/null || true
rm -f "$PID_FILE"
echo "--- stderr (last 120 lines) ---"
sed -n '1,120p' "$ERR_LOG" 2>/dev/null || true
exit 1
