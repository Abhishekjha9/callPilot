FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    CALLPILOT_INFERENCE_MODE=cloud \
    OMP_NUM_THREADS=1
WORKDIR /app
COPY voice-agent/requirements-cloud.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && useradd --system --create-home callpilot
COPY backend/app/inference.py backend/app/inference.py
COPY voice-agent/*.py voice-agent/
COPY voice-agent/providers/*.py voice-agent/providers/
USER callpilot
CMD ["python", "voice-agent/agent.py", "start"]
