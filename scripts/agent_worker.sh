#!/usr/bin/env bash
# Remote vLLM worker lifecycle helper executed on GPU nodes over SSH.
#
# Usage:
#   AGENT_ID=coder-h200 AGENT_GPU_INDEX=3 AGENT_PORT=18403 \
#   AGENT_MODEL=Qwen/Qwen3-Coder-Next-FP8 AGENT_SERVED_NAME=coder-h200 \
#     bash scripts/agent_worker.sh start -- --trust-remote-code ...
#
#   AGENT_ID=coder-h200 bash scripts/agent_worker.sh stop
#   AGENT_ID=coder-h200 bash scripts/agent_worker.sh status
#   AGENT_ID=coder-h200 bash scripts/agent_worker.sh logs [lines]

set -euo pipefail

ACTION="${1:-status}"
shift || true

AGENT_ID="${AGENT_ID:?AGENT_ID is required}"
RUN_DIR="/tmp/olab-agents-${USER}"
mkdir -p "$RUN_DIR"

PID_FILE="${RUN_DIR}/${AGENT_ID}.pid"
LOG_FILE="${RUN_DIR}/${AGENT_ID}.log"
CACHE_DIR="${RUN_DIR}/cache-${AGENT_ID}"

is_running() {
    if [[ -f "$PID_FILE" ]]; then
        local pid
        pid="$(cat "$PID_FILE" 2>/dev/null || true)"
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
            return 0
        fi
    fi
    return 1
}

stop_worker() {
    if [[ ! -f "$PID_FILE" ]]; then
        echo "STOPPED"
        return 0
    fi
    local pid
    pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    rm -f "$PID_FILE"
    if [[ -z "$pid" ]]; then
        echo "STOPPED"
        return 0
    fi

    # Kill the entire process group (vLLM spawns EngineCore / worker children)
    kill -TERM -- "-${pid}" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 16); do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "STOPPED"
            return 0
        fi
        sleep 0.5
    done
    kill -KILL -- "-${pid}" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
    sleep 0.5
    echo "STOPPED"
}

case "$ACTION" in
    start)
        if [[ "${1:-}" == "--" ]]; then
            shift
        fi
        if is_running; then
            stop_worker >/dev/null
        fi

        AGENT_GPU_INDEX="${AGENT_GPU_INDEX:?AGENT_GPU_INDEX required}"
        AGENT_PORT="${AGENT_PORT:?AGENT_PORT required}"
        AGENT_MODEL="${AGENT_MODEL:?AGENT_MODEL required}"
        AGENT_SERVED_NAME="${AGENT_SERVED_NAME:-$AGENT_ID}"
        AGENT_MAX_MODEL_LEN="${AGENT_MAX_MODEL_LEN:-65536}"
        AGENT_GPU_MEM_UTIL="${AGENT_GPU_MEM_UTIL:-0.90}"
        HF_HOME="${HF_HOME:-$HOME/llm_agents/hf_cache}"
        VLLM_VENV="${VLLM_VENV:-$HOME/llm_agents/venv}"

        mkdir -p "$HF_HOME" "$CACHE_DIR/tmp" "$CACHE_DIR/vllm" "$CACHE_DIR/triton" "$CACHE_DIR/inductor" "$CACHE_DIR/flashinfer"

        if [[ -x "${VLLM_VENV}/bin/vllm" ]]; then
            VLLM_BIN="${VLLM_VENV}/bin/vllm"
            export PATH="${VLLM_VENV}/bin:${PATH}"
        elif command -v vllm >/dev/null 2>&1; then
            VLLM_BIN="$(command -v vllm)"
        else
            echo "ERROR: vllm not found at ${VLLM_VENV}/bin/vllm. Run scripts/setup_vllm_env.sh first." >&2
            exit 127
        fi

        export CUDA_DEVICE_ORDER=PCI_BUS_ID
        export CUDA_VISIBLE_DEVICES="$AGENT_GPU_INDEX"
        export HF_HOME="$HF_HOME"
        export TMPDIR="$CACHE_DIR/tmp"
        export VLLM_CACHE_ROOT="$CACHE_DIR/vllm"
        export TRITON_CACHE_DIR="$CACHE_DIR/triton"
        export TORCHINDUCTOR_CACHE_DIR="$CACHE_DIR/inductor"
        export FLASHINFER_WORKSPACE_BASE="$CACHE_DIR/flashinfer"
        export VLLM_NO_USAGE_STATS=1
        export DO_NOT_TRACK=1

        {
            echo "================================================================="
            echo "[$(date -Iseconds)] Starting ${AGENT_ID} on $(hostname -s) GPU ${AGENT_GPU_INDEX}"
            echo "Model: ${AGENT_MODEL} (served as ${AGENT_SERVED_NAME}) on 127.0.0.1:${AGENT_PORT}"
            echo "================================================================="
        } > "$LOG_FILE"

        # Start in its own session/process-group so stop kills all CUDA children cleanly
        setsid nohup "$VLLM_BIN" serve "$AGENT_MODEL" \
            --host 127.0.0.1 \
            --port "$AGENT_PORT" \
            --served-model-name "$AGENT_SERVED_NAME" \
            --max-model-len "$AGENT_MAX_MODEL_LEN" \
            --gpu-memory-utilization "$AGENT_GPU_MEM_UTIL" \
            "$@" \
            >> "$LOG_FILE" 2>&1 < /dev/null &

        WPID=$!
        echo "$WPID" > "$PID_FILE"
        echo "PID=${WPID}"
        ;;

    stop)
        stop_worker
        ;;

    status)
        if is_running; then
            echo "RUNNING PID=$(cat "$PID_FILE")"
        else
            echo "STOPPED"
        fi
        ;;

    logs)
        LINES="${1:-80}"
        if [[ -f "$LOG_FILE" ]]; then
            tail -n "$LINES" "$LOG_FILE"
        else
            echo "(no log file at ${LOG_FILE})"
        fi
        ;;

    *)
        echo "Usage: $0 {start|stop|status|logs}" >&2
        exit 2
        ;;
esac
