#!/usr/bin/env bash
# One-time setup for the shared vLLM environment & Hugging Face cache on NFS.
# Run on a GPU node (e.g. bf65 or augustine) — installs into ~/llm_agents/venv
# using uv (no root / sudo / docker required), immediately usable on all 7 nodes.
#
# Usage:
#   bash scripts/setup_vllm_env.sh            # install vllm venv only
#   bash scripts/setup_vllm_env.sh --prefetch # also pre-download all 3 model weights

set -euo pipefail

BASE="${LLM_AGENTS_DIR:-$HOME/llm_agents}"
VENV="${VLLM_VENV:-$BASE/venv}"
HF_DIR="${HF_HOME:-$BASE/hf_cache}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_JSON="${SCRIPT_DIR}/../agents_config.json"

mkdir -p "$BASE" "$HF_DIR"

if ! command -v uv >/dev/null 2>&1; then
    echo "uv not found in PATH — installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi

echo "==> Creating Python 3.12 virtualenv at ${VENV}"
uv venv --python 3.12 "$VENV"

echo "==> Installing vLLM (auto PyTorch CUDA backend) + huggingface_hub + hf_transfer"
uv pip install --python "${VENV}/bin/python" --upgrade \
    vllm \
    huggingface_hub \
    hf_transfer

echo "==> Installed vLLM version:"
"${VENV}/bin/vllm" --version

if [[ "${1:-}" == "--prefetch" ]]; then
    echo "==> Pre-downloading model weights from ${CONFIG_JSON} into ${HF_DIR}"
    export HF_HOME="$HF_DIR"
    export HF_HUB_ENABLE_HF_TRANSFER=1
    "${VENV}/bin/python" - "$CONFIG_JSON" <<'PY'
import json, sys
from huggingface_hub import snapshot_download

cfg = json.load(open(sys.argv[1]))
for a in cfg.get("agents", []):
    mid = a["model_id"]
    print(f"\n--- Downloading {a['id']}: {mid} ---", flush=True)
    snapshot_download(repo_id=mid, resume_download=True)
print("\nAll models cached!", flush=True)
PY
fi

echo "==> Done! Ready to serve coding agents."
