#!/usr/bin/env bash
# Start or stop the two development ComfyUI servers.
#   dev_servers.sh start local   port 8188, extension loaded
#   dev_servers.sh start guest   port 8189, core nodes only; stands in for the rental
#   dev_servers.sh stop  local|guest
set -euo pipefail
DEV="${UKIYO_DEV:-$HOME/Documents/ukiyo-comfyui-dev}"
PY="$DEV/venv/bin/python"; REF="$DEV/ComfyUI"; RUN="$DEV/run"
action="${1:-}"; name="${2:-}"
case "$name" in
  local) port=8188; extra=() ;;
  guest) port=8189; mkdir -p "$DEV/guest/output" "$DEV/guest/input"
         extra=(--disable-all-custom-nodes --output-directory "$DEV/guest/output" --input-directory "$DEV/guest/input") ;;
  *) echo "usage: $0 <start|stop> <local|guest>" >&2; exit 2 ;;
esac
mkdir -p "$RUN"; pidfile="$RUN/$name.pid"; log="$RUN/$name.log"
case "$action" in
  start)
    if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then echo "$name already running"; exit 0; fi
    cd "$REF"
    nohup "$PY" main.py --listen 127.0.0.1 --port "$port" --disable-auto-launch ${extra[@]+"${extra[@]}"} > "$log" 2>&1 &
    echo $! > "$pidfile"
    for _ in $(seq 1 120); do
      if curl -fs "http://127.0.0.1:$port/system_stats" >/dev/null 2>&1; then echo "$name up on $port"; exit 0; fi
      kill -0 "$(cat "$pidfile")" 2>/dev/null || { echo "$name exited; see $log" >&2; exit 1; }
      sleep 1
    done
    echo "$name did not answer; see $log" >&2; exit 1 ;;
  stop)
    if [ -f "$pidfile" ]; then kill "$(cat "$pidfile")" 2>/dev/null || true; rm -f "$pidfile"; fi
    echo "$name stopped" ;;
  *) echo "usage: $0 <start|stop> <local|guest>" >&2; exit 2 ;;
esac
