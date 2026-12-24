#!/usr/bin/env bash
# Starts Gemma 4 12B on the GPU with llama.cpp, for the invoice API only. Listens on 127.0.0.1.
#   docker stop invoice-model    stops it; the GPU is free again
set -euo pipefail

NAME=invoice-model
PORT="${1:-8110}"
PARALLEL="${2:-4}"
IMAGE="${LLAMACPP_IMAGE:-ghcr.io/ggml-org/llama.cpp:server-cuda}"
BLOBS="${OLLAMA_BLOBS:-${OLLAMA_MODELS:-/home/ollama/models}/blobs}"   # the model files, read in place
MODEL="${INVOICE_MODEL:-sha256-bb722270d54346adc198f213851dbe0207e87c3ecf2a0aff4d92262726215391}"
VISION="${INVOICE_MMPROJ:-sha256-0cb0cd0a5c499d92942caa22fe5abb98f6e8874868d590e2b094ece4ac8e6d28}"
NEEDS_MB=$((9000 + PARALLEL * 400))

for file in "$MODEL" "$VISION"; do
  [ -r "$BLOBS/$file" ] || { echo "Missing or unreadable: $BLOBS/$file (set OLLAMA_BLOBS, INVOICE_MODEL, INVOICE_MMPROJ)" >&2; exit 1; }
done
docker rm -f "$NAME" >/dev/null 2>&1 || true

if command -v nvidia-smi >/dev/null; then
  free="$(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits | head -1)"
  if [ "$free" -lt "$NEEDS_MB" ]; then
    echo "The GPU has $free MB free and the model needs about $NEEDS_MB MB. In use now:" >&2
    nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader >&2 || true
    echo >&2
    echo "Use the web app's model instead: ./start.sh (without --own)" >&2
    exit 1
  fi
fi

# image-max-tokens: llama.cpp shrinks a page to 280 tokens unless told otherwise, too small for the print on a bill.
# image-min-tokens: a small WhatsApp photo is enlarged, so its digits are read right.
# ubatch-size: a picture has to fit in one batch, or it is shrunk again.
docker run -d --name "$NAME" --gpus all --restart unless-stopped \
  -p "127.0.0.1:$PORT:8080" -v "$BLOBS:/models:ro" "$IMAGE" \
  --model "/models/$MODEL" --mmproj "/models/$VISION" --alias gemma4:12b \
  --host 0.0.0.0 --port 8080 --no-webui \
  --n-gpu-layers 99 --flash-attn on --cache-type-k q8_0 --cache-type-v q8_0 \
  --parallel "$PARALLEL" --kv-unified --ctx-size "$((PARALLEL * 10240))" \
  --batch-size 2048 --ubatch-size 2048 --image-min-tokens 1000 --image-max-tokens 1120 >/dev/null
