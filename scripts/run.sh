#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
case "${1:-}" in
  backend) exec .venv/bin/python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 ;;
  agent) export HF_HOME="${HF_HOME:-$PWD/voice-agent/models/huggingface}"
         exec .venv/bin/python -m scripts.agents ;;
  cloud-agent) export HF_HOME="${HF_HOME:-$PWD/voice-agent/models/huggingface}"
         exec .venv/bin/python voice-agent/agent.py start ;;
  sip-cloud-check) exec .venv/bin/python -m scripts.sip_cloud_check ;;
  ollama) export OLLAMA_HOST=127.0.0.1:11434 OLLAMA_NO_CLOUD=1
          export OLLAMA_MODELS="${OLLAMA_MODELS:-$PWD/voice-agent/models/ollama}"
          exec ollama serve ;;
  vobiz-rtc) exec .venv/bin/python -m scripts.vobiz_rtc ;;
  vobiz-gateway)
    exec .venv/bin/python -m uvicorn backend.app.vobiz_gateway:app --host 127.0.0.1 --port 8910 --no-access-log --log-level warning --ws-max-size 8192 ;;
  teler-agent|vobiz-agent)
    exec .venv/bin/python -m scripts.vobiz_agent ;;
  worker) exec .venv/bin/python -m backend.app.worker ;;
  frontend) exec pnpm --dir frontend exec next dev --hostname 127.0.0.1 ;;
  *) echo "Usage: bash scripts/run.sh {ollama|backend|agent|cloud-agent|teler-agent|worker|frontend|sip-cloud-check|vobiz-rtc|vobiz-gateway}" >&2; exit 2 ;;
esac
