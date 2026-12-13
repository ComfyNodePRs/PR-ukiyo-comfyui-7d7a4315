set -euo pipefail
PY="${UKIYO_PY:-/venv/main/bin/python}"
cd /workspace 2>/dev/null || cd /root
[ -d ComfyUI ] || git clone --depth 1 --branch v0.48.0 https://github.com/Comfy-Org/ComfyUI
cd ComfyUI && [ "$(git rev-parse HEAD)" = "96489a738aa2b10cf8505d63348543d5d9e0595a" ]
BEFORE="$("$PY" -c 'import torch;print(torch.__version__)')"
"$PY" -m pip freeze | grep -E '^(torch|torchvision|torchaudio)==' > /tmp/torch.lock
"$PY" -m pip install -q -c /tmp/torch.lock -r requirements.txt
[ "$BEFORE" = "$("$PY" -c 'import torch;print(torch.__version__)')" ]
"$PY" -c "import torch; assert torch.cuda.is_available()"
if ! curl -fs http://127.0.0.1:8188/system_stats >/dev/null 2>&1; then
  nohup "$PY" main.py --listen 127.0.0.1 --port 8188 --disable-all-custom-nodes \
    --offline --disable-metadata > /tmp/comfy.log 2>&1 &
  for i in $(seq 1 120); do curl -fs http://127.0.0.1:8188/system_stats >/dev/null 2>&1 && break; sleep 1; done
fi
curl -fs http://127.0.0.1:8188/system_stats >/dev/null && echo UKIYO_BOOT_OK "$PWD" "$(df -B1 --output=avail . | tail -1)"
