#!/bin/sh
# Start an already-installed n8n on loopback. The database stays in the selected local directory.
set -eu
umask 077
project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
n8n_bin=${CALLPILOT_N8N_BIN:-n8n}
export N8N_USER_FOLDER=${N8N_USER_FOLDER:-"$project_dir/.callpilot/n8n"}
mkdir -p "$N8N_USER_FOLDER"
export N8N_LISTEN_ADDRESS=127.0.0.1 N8N_HOST=localhost N8N_PROTOCOL=http
export N8N_PORT=${CALLPILOT_N8N_PORT:-5678}
broker_port=5679
if [ "$N8N_PORT" = "$broker_port" ]; then
  broker_port=5680
fi
export N8N_RUNNERS_BROKER_PORT=${N8N_RUNNERS_BROKER_PORT:-$broker_port}
export N8N_WEBHOOK_URL="http://127.0.0.1:$N8N_PORT/"
export N8N_DIAGNOSTICS_ENABLED=false N8N_VERSION_NOTIFICATIONS_ENABLED=false
export N8N_TEMPLATES_ENABLED=false N8N_PERSONALIZATION_ENABLED=false
export N8N_COMMUNITY_PACKAGES_ENABLED=false

export N8N_ENFORCE_SETTINGS_FILE_PERMISSIONS=true N8N_BLOCK_ENV_ACCESS_IN_NODE=true
export EXECUTIONS_DATA_SAVE_ON_SUCCESS=none EXECUTIONS_DATA_SAVE_ON_ERROR=none
export EXECUTIONS_DATA_SAVE_MANUAL_EXECUTIONS=false
export NODES_INCLUDE='["n8n-nodes-base.webhook","n8n-nodes-base.httpRequest"]'
if [ "$#" -eq 0 ]; then
  set -- start
fi
exec "$n8n_bin" "$@"
