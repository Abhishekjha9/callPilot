#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
case "${1:-}" in
  backend) exec .venv/bin/python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 ;;
  agent) export HF_HOME="${HF_HOME:-$PWD/voice-agent/models/huggingface}"
         exec .venv/bin/python voice-agent/agent.py start ;;
  ollama) export OLLAMA_HOST=127.0.0.1:11434 OLLAMA_NO_CLOUD=1
          export OLLAMA_MODELS="${OLLAMA_MODELS:-$PWD/voice-agent/models/ollama}"
          exec ollama serve ;;
  worker) exec .venv/bin/python -m backend.app.worker ;;
  frontend) exec pnpm --dir frontend dev ;;
  *) echo "Usage: bash scripts/run.sh {ollama|backend|agent|worker|frontend}" >&2; exit 2 ;;
esac
