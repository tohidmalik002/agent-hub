#!/bin/sh
# Claude Code SessionEnd hook: queue the session for the hub journal (stdin = hook JSON).
# Interpreter: $HUB_PYTHON, else the hub's .venv, else python/python3 on PATH (checked with -c 0).
# Never blocks the harness and always exits 0; a python failure is noted in HUB_HOME/logs/capture.log.
log() {
  d="${HUB_HOME:-$HOME/.agent-hub}/logs"
  mkdir -p "$d" 2>/dev/null
  printf '%s claude-session-end.sh: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" >>"$d/capture.log" 2>/dev/null
}
HUB_ROOT="$(cd "$(dirname "$0")/.." && pwd)" || { log "cannot find hub root"; exit 0; }
PY="$HUB_PYTHON"
for c in "$HUB_ROOT/.venv/bin/python" "$HUB_ROOT/.venv/Scripts/python.exe"; do
  [ -z "$PY" ] && [ -x "$c" ] && PY="$c"
done
for c in python python3; do
  [ -z "$PY" ] && "$c" -c 0 >/dev/null 2>&1 </dev/null && PY="$c"
done
[ -z "$PY" ] && { log "no python found"; exit 0; }
(cd "$HUB_ROOT" && "$PY" -m hub.capture --from claude) >/dev/null 2>&1
rc=$?
[ "$rc" -ne 0 ] && log "$PY exited $rc"
exit 0
