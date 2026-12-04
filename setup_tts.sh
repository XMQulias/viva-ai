#!/usr/bin/env bash
# One-time setup for text-to-speech (Kokoro).
#   ./setup_tts.sh          full-quality model (~330 MB)   <- default
#   ./setup_tts.sh fp16     half-size model   (~170 MB)
#   ./setup_tts.sh int8     smallest, a bit lower quality (~90-115 MB)
# Creates ./.venv (Arch does not allow system-wide pip installs) and downloads the model
# into ./models/kokoro/. assistant.sh automatically uses ./.venv when it exists.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

VARIANT="${1:-fp32}"
case "$VARIANT" in
  fp32) MODEL="kokoro-v1.0.onnx" ;;
  fp16) MODEL="kokoro-v1.0.fp16.onnx" ;;
  int8) MODEL="kokoro-v1.0.int8.onnx" ;;
  *) echo "Usage: $0 [fp32|fp16|int8]" >&2; exit 1 ;;
esac
BASE="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"

echo "==> Creating virtual environment (.venv) and installing kokoro-onnx"
python3 -m venv .venv
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --upgrade kokoro-onnx

mkdir -p models/kokoro
download() {  # download <file>
  if [ -s "models/kokoro/$1" ]; then echo "==> $1 already present"; return; fi
  echo "==> Downloading $1"
  curl -L --fail --progress-bar -o "models/kokoro/$1.part" "$BASE/$1"
  mv "models/kokoro/$1.part" "models/kokoro/$1"
}
download "$MODEL"
download "voices-v1.0.bin"

# Point config.json at the chosen model file (creates the tts section if missing).
.venv/bin/python - "$MODEL" <<'PY'
import json, sys, pathlib
p = pathlib.Path("config.json")
cfg = json.loads(p.read_text()) if p.exists() else {}
tts = cfg.setdefault("tts", {})
tts["model_path"] = f"models/kokoro/{sys.argv[1]}"
tts["voices_path"] = "models/kokoro/voices-v1.0.bin"
p.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
PY

if ! command -v pw-play >/dev/null && ! command -v paplay >/dev/null && ! command -v aplay >/dev/null; then
  echo "!! No audio player found. On Arch: sudo pacman -S pipewire (pw-play) or libpulse (paplay)"
fi
echo "Done. Start the assistant with ./assistant.sh, then enable speech in Settings (Right Alt + ,)."
