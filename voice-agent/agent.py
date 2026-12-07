import asyncio
import logging
import os

from livekit import api
from livekit.agents import AgentServer, AgentSession, JobContext, JobProcess, SessionConnectOptions, cli, room_io
from livekit.plugins import silero

from config import PIPER_MODEL, validate_livekit
from history import CallHistory
from studio import Studio, StudioAgent, voice_path
from toolkit import Scheduler, ToolSession
from providers.ollama import LLM_CONNECT_OPTIONS, create_llm, verify_ollama
from providers.piper import PiperTTS
from providers.whisper import WhisperSTT

def max_concurrent_calls() -> int:
    try:
        return max(1, int(os.getenv("CALLPILOT_MAX_CONCURRENT_CALLS", "1")))
    except ValueError:
        return 1


def call_load(server: AgentServer) -> float:
    """Load is the share of call slots in use, not momentary CPU.

    The default load measure is system CPU, which on a laptop that also runs Ollama and Whisper crosses the 0.7
    threshold during a single call, so LiveKit refused other calls at random. A fixed slot count, shared with the
    backend's admission control, makes capacity predictable; the backend tells extra callers the line is busy.
    """
    return min(1.0, len(server.active_jobs) / max_concurrent_calls())


# One warm process per call slot. Besides starting a second call faster, this is required for correctness: while no
# job is running, LiveKit estimates a job's load as load_threshold / num_idle_processes. With one idle process and
# two slots, a single reserved request already counted as 0.99, so the second of two simultaneous calls was refused.
server = AgentServer(num_idle_processes=max_concurrent_calls(), initialize_process_timeout=25, host="127.0.0.1",
                     port=0, load_fnc=call_load, load_threshold=0.99)
logger = logging.getLogger("callpilot")


def prewarm(process: JobProcess):
    process.userdata["vad"] = silero.VAD.load(min_silence_duration=0.55)
    process.userdata["stt"] = WhisperSTT()
    process.userdata["tts"] = PiperTTS()


server.setup_fnc = prewarm

METRIC_FIELDS = ("duration", "audio_duration", "ttft", "ttfb", "tokens_per_second", "prompt_tokens",
                 "completion_tokens", "end_of_utterance_delay", "transcription_delay", "cancelled")


def record_metrics(session: AgentSession, room: str, path: str):
    """Benchmark only (CALLPILOT_METRICS_FILE): append latency numbers as JSON lines. No transcript text is written."""
    import json
    import time

    def write(kind, values):
        with open(path, "a") as handle:
            handle.write(json.dumps({"room": room, "kind": kind, "t": time.time(), **values}) + "\n")

    @session.on("metrics_collected")
    def on_metrics(event):
        metric = event.metrics
        write(metric.type, {name: getattr(metric, name) for name in METRIC_FIELDS
                            if isinstance(getattr(metric, name, None), (int, float, bool))})

    @session.on("conversation_item_added")
    def on_item(event):
        report = getattr(event.item, "metrics", None)
        if report:
            write("turn_" + event.item.role, {k: v for k, v in report.items() if isinstance(v, (int, float))})


@server.rtc_session(agent_name="callpilot-alex")
async def entrypoint(ctx: JobContext):
    await ctx.connect()
    history = CallHistory(ctx)
    if history.task and any(p.identity.startswith("caller-") for p in ctx.room.remote_participants.values()):
        history.send("started")
    try:
        await asyncio.to_thread(verify_ollama)
    except RuntimeError:
        history.send("ended", status="failed", reason="local_model_unavailable")
        logger.error("Ollama is unavailable for the requested call.")
        await ctx.room.local_participant.set_attributes({"callpilot.error": "local-model"})
        return

    studio = Studio(ctx.room.name)
    try:
        config = await studio.configure()
        model_path = voice_path(config["voice"])
        speech = ctx.proc.userdata["tts"] if model_path == PIPER_MODEL else await asyncio.to_thread(PiperTTS, model_path)
    except Exception:
        history.send("ended", status="failed", reason="agent_configuration_unavailable")
        logger.warning("Agent configuration or voice could not be loaded.")
        await ctx.room.local_participant.set_attributes({"callpilot.error": "agent-config"})
        return

    scheduler = None
    if config.get("tools"):
        tool_session = ToolSession(ctx.room.name)
        if await tool_session.claim():
            scheduler = Scheduler(tool_session)

    session = AgentSession(
        vad=ctx.proc.userdata["vad"],
        stt=ctx.proc.userdata["stt"],
        llm=create_llm(),
        conn_options=SessionConnectOptions(llm_conn_options=LLM_CONNECT_OPTIONS),
        tts=speech,
        turn_handling={
            "turn_detection": "vad",
            "interruption": {"mode": "vad"},
            "preemptive_generation": {"enabled": not (config["knowledge"] or scheduler)},
        },
    )
    history.bind(session)
    if os.getenv("CALLPILOT_METRICS_FILE"):
        record_metrics(session, ctx.room.name, os.environ["CALLPILOT_METRICS_FILE"])
    provider_failed = asyncio.Event()

    @session.on("error")
    def on_error(event):
        if not getattr(event.error, "recoverable", False):
            logger.error("Voice pipeline error in %s", type(event.error).__name__)
            history.send("ended", status="failed", reason="voice_pipeline_error")
            provider_failed.set()

    async def report_failure():
        await provider_failed.wait()
        await ctx.room.local_participant.set_attributes({"callpilot.error": "local-model"})

    async def enforce_limit():
        await asyncio.sleep(config["max_duration_seconds"])
        history.send("ended", status="completed", reason="max_duration")
        try:
            await ctx.api.room.delete_room(api.DeleteRoomRequest(room=ctx.room.name))
        except Exception:
            logger.warning("Could not close the room at the conversation limit.")
            await session.aclose()
            ctx.shutdown(reason="max_duration")

    reporter = asyncio.create_task(report_failure())
    limiter = asyncio.create_task(enforce_limit())

    async def cleanup():
        reporter.cancel()
        limiter.cancel()
        await asyncio.gather(reporter, limiter, return_exceptions=True)

    ctx.add_shutdown_callback(cleanup)
    await session.start(
        room=ctx.room,
        agent=StudioAgent(studio, config, scheduler),
        room_options=room_io.RoomOptions(text_input=False, close_on_disconnect=True),
    )
    history.ready = True
    history.send("agent_ready")
    session.say(config["greeting"], allow_interruptions=True)


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] in {"start", "dev"}:
        validate_livekit()
        try:
            verify_ollama()
            PiperTTS()
            WhisperSTT()
        except Exception as exc:
            raise SystemExit(f"Local model startup check failed: {exc}") from exc
    cli.run_app(server)
