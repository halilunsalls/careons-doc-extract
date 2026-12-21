#!/usr/bin/env bash
# Provider-neutral launcher for the existing extraction repository.
# Requires a compatible, already-installed vLLM and Python 3.
set -Eeuo pipefail
umask 077

cd "$(dirname "${BASH_SOURCE[0]}")"
[[ -f scripts/start.sh ]] || { echo "Place deploy.sh in the repository root." >&2; exit 1; }

: "${DOC_EXTRACT_API_KEY:?Set DOC_EXTRACT_API_KEY via private runtime environment}"
(( ${#DOC_EXTRACT_API_KEY} >= 24 )) || { echo "DOC_EXTRACT_API_KEY must be at least 24 characters." >&2; exit 1; }

export VLLM_MODEL="${VLLM_MODEL:-nvidia/Qwen3.8-27B-NVFP4}"
export VLLM_PORT="${VLLM_PORT:-18000}"
export DOC_EXTRACT_PORT="${DOC_EXTRACT_PORT:-8081}"
export DOC_EXTRACT_HOST=127.0.0.1
export VLLM_BASE_URL="http://127.0.0.1:${VLLM_PORT}/v1"
export MAX_CONTEXT_TOKENS="${MAX_CONTEXT_TOKENS:-65536}"
export MAX_PAGES_PER_BATCH="${MAX_PAGES_PER_BATCH:-5}"
export MAX_OUTPUT_TOKENS="${MAX_OUTPUT_TOKENS:-8192}"
export VLLM_NO_USAGE_STATS=1 HF_HUB_DISABLE_TELEMETRY=1 DO_NOT_TRACK=1

VLLM_BIN="${VLLM_BIN:-vllm}"
MAX_NUM_SEQS="${MAX_NUM_SEQS:-1}"
GPU_MEMORY_UTILIZATION="${GPU_MEMORY_UTILIZATION:-0.90}"
TENSOR_PARALLEL_SIZE="${TENSOR_PARALLEL_SIZE:-1}"
VLLM_STARTUP_TIMEOUT="${VLLM_STARTUP_TIMEOUT:-1800}"
EXTRACTOR_STARTUP_TIMEOUT="${EXTRACTOR_STARTUP_TIMEOUT:-600}"
LOG_DIR="${LOG_DIR:-./logs}"

command -v python3 >/dev/null || { echo "Python 3 required." >&2; exit 1; }
command -v "$VLLM_BIN" >/dev/null || { echo "Install a compatible vLLM build or set VLLM_BIN." >&2; exit 1; }
for value in "$VLLM_PORT" "$DOC_EXTRACT_PORT" "$MAX_CONTEXT_TOKENS" "$MAX_PAGES_PER_BATCH" "$MAX_OUTPUT_TOKENS" "$MAX_NUM_SEQS" "$TENSOR_PARALLEL_SIZE" "$VLLM_STARTUP_TIMEOUT" "$EXTRACTOR_STARTUP_TIMEOUT"; do
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || { echo "Expected positive integer config value." >&2; exit 1; }
done
(( VLLM_PORT <= 65535 && DOC_EXTRACT_PORT <= 65535 && VLLM_PORT != DOC_EXTRACT_PORT && MAX_CONTEXT_TOKENS > MAX_OUTPUT_TOKENS )) || { echo "Invalid port or context configuration." >&2; exit 1; }

# Ensure this process owns both ports; do not contact an unrelated server.
python3 - <<'PY'
import os, socket, sys
for name in ("VLLM_PORT", "DOC_EXTRACT_PORT"):
    port = int(os.environ[name])
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            sys.exit(f"Port {port} unavailable")
PY

# Separate ephemeral key if an upstream key was not already provisioned.
if [[ -z "${VLLM_API_KEY:-}" ]]; then
  VLLM_API_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
fi
export VLLM_API_KEY

mkdir -p "$LOG_DIR"
chmod 700 "$LOG_DIR"
VLLM_PID=""
EXTRACTOR_PID=""

cleanup() {
  local rc=$?
  trap - EXIT
  [[ -z "$EXTRACTOR_PID" ]] || kill "$EXTRACTOR_PID" 2>/dev/null || true
  [[ -z "$VLLM_PID" ]] || kill "$VLLM_PID" 2>/dev/null || true
  [[ -z "$EXTRACTOR_PID" ]] || wait "$EXTRACTOR_PID" 2>/dev/null || true
  [[ -z "$VLLM_PID" ]] || wait "$VLLM_PID" 2>/dev/null || true
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

wait_ready() {
  local service="$1" pid="$2" timeout="$3" deadline=$((SECONDS + $3))
  while (( SECONDS < deadline )); do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "$service stopped before readiness; check logs." >&2
      return 1
    fi
    if python3 - "$service" <<'PY'
import json, os, sys, urllib.request
service = sys.argv[1]
if service == "vllm":
    url = os.environ["VLLM_BASE_URL"] + "/models"
    key = os.environ["VLLM_API_KEY"]
else:
    url = f"http://127.0.0.1:{os.environ['DOC_EXTRACT_PORT']}/health"
    key = os.environ["DOC_EXTRACT_API_KEY"]
try:
    # Do not send local secrets through a configured proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
    with opener.open(req, timeout=3) as r:
        body = json.load(r)
    ok = (os.environ["VLLM_MODEL"] in [m["id"] for m in body["data"]]
          if service == "vllm" else body.get("status") == "ready")
    sys.exit(0 if ok else 1)
except Exception:
    sys.exit(1)
PY
    then
      echo "$service ready."
      return 0
    fi
    sleep 2
  done
  echo "$service readiness timed out after ${timeout}s; check logs." >&2
  return 1
}

args=(
  serve "$VLLM_MODEL"
  --host 127.0.0.1
  --port "$VLLM_PORT"
  --max-model-len "$MAX_CONTEXT_TOKENS"
  --max-num-seqs "$MAX_NUM_SEQS"
  --gpu-memory-utilization "$GPU_MEMORY_UTILIZATION"
  --tensor-parallel-size "$TENSOR_PARALLEL_SIZE"
  --limit-mm-per-prompt "{\"image\":${MAX_PAGES_PER_BATCH},\"video\":0}"
  --api-key "$VLLM_API_KEY"
  --disable-log-requests
)
[[ -z "${REASONING_PARSER:-}" ]] || args+=(--reasoning-parser "$REASONING_PARSER")
# Optional, explicit tuning; defaults avoid an untested runtime configuration.
[[ "${ENFORCE_EAGER:-0}" != 1 ]] || args+=(--enforce-eager)
[[ "${TRUST_REMOTE_CODE:-0}" != 1 ]] || args+=(--trust-remote-code)
[[ -z "${KV_CACHE_DTYPE:-}" ]] || args+=(--kv-cache-dtype "$KV_CACHE_DTYPE")
[[ -z "${MODEL_REVISION:-}" ]] || args+=(--revision "$MODEL_REVISION")

echo "Starting vLLM..."
"$VLLM_BIN" "${args[@]}" >"$LOG_DIR/vllm.log" 2>&1 &
VLLM_PID=$!
wait_ready vllm "$VLLM_PID" "$VLLM_STARTUP_TIMEOUT"

echo "Starting extraction API..."
bash scripts/start.sh >"$LOG_DIR/extractor.log" 2>&1 &
EXTRACTOR_PID=$!
wait_ready extractor "$EXTRACTOR_PID" "$EXTRACTOR_STARTUP_TIMEOUT"

echo "Deployment ready: local extraction API on 127.0.0.1:$DOC_EXTRACT_PORT"
echo "Keep this process running. Terminating it stops both services."
# Do not silently leave half of the stack running.
set +e
wait -n "$VLLM_PID" "$EXTRACTOR_PID"
rc=$?
set -e
echo "A service exited; shutting down the stack (exit $rc)." >&2
exit 1
