#!/usr/bin/env bash
# Optional adapter for containers already running vLLM under Supervisor.
# It never launches a second model server.
set -euo pipefail
umask 077
APP_DIR="${DOC_EXTRACT_APP_DIR:-/workspace/careons-doc-extract}"
REPO_URL="${DOC_EXTRACT_REPO_URL:-https://github.com/halilunsalls/careons-doc-extract.git}"
REPO_REF="${DOC_EXTRACT_REPO_REF:-main}"
: "${DOC_EXTRACT_API_KEY:?Set private runtime DOC_EXTRACT_API_KEY}"
if [[ ! -d "$APP_DIR/.git" ]]; then
    git clone "$REPO_URL" "$APP_DIR"
fi
cd "$APP_DIR"
# Resolve the explicitly configured revision. Prefer immutable commit SHA.
git fetch origin
if [[ "$REPO_REF" == main ]]; then
    git checkout --detach origin/main
else
    git checkout --detach "$REPO_REF"
fi
# Install before Supervisor begins so a failed install is visible.
bash scripts/install-system-deps.sh
PORT="${DOC_EXTRACT_PORT:-18001}"
[[ "$PORT" =~ ^[1-9][0-9]*$ ]] && ((PORT <= 65535)) || exit 1
# APP_DIR is a configuration value, not document input.
[[ "$APP_DIR" =~ ^/[a-zA-Z0-9_./-]+$ ]] || { echo "Invalid application directory"; exit 1; }
mkdir -p /var/log/portal
cat > /etc/supervisor/conf.d/doc-extract.conf <<EOF
[program:doc-extract]
command=/bin/bash $APP_DIR/scripts/start.sh
directory=$APP_DIR
environment=DOC_EXTRACT_PORT="$PORT",DOC_EXTRACT_HOST="127.0.0.1",INSTALL_SYSTEM_DEPS="0"
autostart=true
autorestart=true
stopasgroup=true
killasgroup=true
stdout_logfile=/dev/null
stdout_logfile_maxbytes=0
stderr_logfile=/var/log/portal/doc-extract.log
stderr_logfile_maxbytes=5MB
stderr_logfile_backups=1
EOF
supervisorctl reread
supervisorctl update
supervisorctl restart doc-extract
