#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p voice-agent/models
voice="${PIPER_VOICE:-en_US-lessac-medium}"
whisper="${WHISPER_MODEL:-base.en}"
.venv/bin/python -m piper_tts.download_voices --download-dir voice-agent/models "$voice"
HF_HOME="${HF_HOME:-$PWD/voice-agent/models/huggingface}" .venv/bin/python - "$whisper" <<'PY'
import sys
from faster_whisper.utils import download_model
download_model(sys.argv[1])
PY
ollama pull "${OLLAMA_MODEL:-llama3.2:3b}"
