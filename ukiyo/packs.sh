main() {
set -uo pipefail
PY="${UKIYO_PY:-/venv/main/bin/python}"
cd /workspace/ComfyUI 2>/dev/null || cd /root/ComfyUI || exit 2
ROOT="$PWD"
LIST="$(mktemp)"; cat > "$LIST"
BEFORE="$("$PY" -c 'import torch;print(torch.__version__)' < /dev/null)"
while IFS= read -r name; do
  dir="$ROOT/custom_nodes/$name"
  [ -d "$dir" ] || continue
  if [ -f "$dir/requirements.txt" ]; then
    if ! (cd "$dir" && "$PY" -m pip install -q -c /tmp/torch.lock -r requirements.txt) > /tmp/ukiyo-pack.log 2>&1 < /dev/null; then
      echo "UKIYO_PACK_NOTE $name: installing its requirements failed: $(tail -3 /tmp/ukiyo-pack.log | tr '\n' ' ')"
    fi
  fi
  if [ -f "$dir/install.py" ]; then
    if ! (cd "$dir" && "$PY" install.py) > /tmp/ukiyo-pack.log 2>&1 < /dev/null; then
      echo "UKIYO_PACK_NOTE $name: its install script failed: $(tail -3 /tmp/ukiyo-pack.log | tr '\n' ' ')"
    fi
  fi
done < "$LIST"
rm -f "$LIST"
if [ "$BEFORE" != "$("$PY" -c 'import torch;print(torch.__version__)' < /dev/null)" ]; then echo UKIYO_TORCH_CHANGED; exit 6; fi
pkill -f "main.py --listen 127.0.0.1 --port 8188" || true
for i in $(seq 1 30); do curl -fs http://127.0.0.1:8188/system_stats >/dev/null 2>&1 || break; sleep 1; done
nohup "$PY" main.py --listen 127.0.0.1 --port 8188 --offline --disable-metadata > /tmp/comfy.log 2>&1 < /dev/null &
for i in $(seq 1 300); do curl -fs http://127.0.0.1:8188/system_stats >/dev/null 2>&1 && break; sleep 1; done
curl -fs http://127.0.0.1:8188/system_stats >/dev/null || { echo UKIYO_RESTART_FAILED; tail -5 /tmp/comfy.log; exit 7; }
grep -F "(IMPORT FAILED)" /tmp/comfy.log | sed 's/^/UKIYO_PACK_NOTE /' || true
echo UKIYO_PACKS_OK
}
main
