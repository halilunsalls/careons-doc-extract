#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
: "${DOC_EXTRACT_API_KEY:?Inject DOC_EXTRACT_API_KEY using private runtime secret configuration}"
export VLLM_NO_USAGE_STATS=1 HF_HUB_DISABLE_TELEMETRY=1 DO_NOT_TRACK=1
if [[ "${INSTALL_SYSTEM_DEPS:-1}" == 1 ]]; then
  bash scripts/install-system-deps.sh
fi
VENV="${DOC_EXTRACT_VENV:-.venv}"
if [[ ! -x "$VENV/bin/python" ]]; then
  python3 -m venv "$VENV"
fi
"$VENV/bin/python" -m pip install --disable-pip-version-check -r requirements.txt
exec "$VENV/bin/python" -m uvicorn app:app --host "${DOC_EXTRACT_HOST:-127.0.0.1}" --port "${DOC_EXTRACT_PORT:-8081}" --workers 1 --no-access-log --log-level warning
