import asyncio
import logging
import os

from livekit import api
from livekit.agents import Agent, AgentServer, AgentSession, JobContext, JobProcess, SessionConnectOptions, cli, room_io
from livekit.agents import StopResponse
from livekit.plugins import silero

from config import PIPER_MODEL, validate_livekit
from backend.app.inference import Inference
from backend.app.sip_outbound import VOICE_PREFIX
from history import CallHistory
from studio import Studio, StudioAgent, voice_path
from toolkit import Scheduler, ToolSession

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


def local_speech_models():
    from providers.piper import PiperTTS
    from providers.whisper import WhisperSTT

    return WhisperSTT(), PiperTTS()


def validate_inference(inference):
    if inference.mode == "cloud":
        inference.require_cloud_keys()
        from providers import cloud  # noqa: F401 - verify the deployment has the plugin
    else:
        from providers.ollama import verify_ollama

        verify_ollama()
        local_speech_models()


def prewarm(process: JobProcess):
    process.userdata["vad"] = silero.VAD.load(min_silence_duration=0.55)
    if Inference.from_env().mode == "local":
        process.userdata["stt"], process.userdata["tts"] = local_speech_models()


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


class ThreeExchangeAgent(StudioAgent):
    def __init__(self, studio, config, scheduler):
        super().__init__(studio, config, scheduler)
        self.exchanges = 0

    async def on_user_turn_completed(self, turn_ctx, new_message):
        if self.exchanges >= 3:
            raise StopResponse()
        if new_message.text_content:
            self.exchanges += 1
            if self.exchanges == 3:
                turn_ctx.add_message(role="system", content=(
                    "This is the final exchange. Answer briefly, say goodbye, and ask no follow-up questions."
                ), created_at=0)
        await super().on_user_turn_completed(turn_ctx, new_message)


class TelerTestAgent(Agent):
    """The temporary telephone test has no scheduling or model-callable tools."""

    def __init__(self, config):
        super().__init__(instructions=config["system_prompt"])
        self.exchanges = 0

    async def on_user_turn_completed(self, turn_ctx, new_message):
        if self.exchanges >= 3:
            raise StopResponse()
        if new_message.text_content:
            self.exchanges += 1
            if self.exchanges == 3:
                turn_ctx.add_message(role="system", content=(
                    "This is the final reply. Answer in 15 words or fewer, say goodbye, and ask no question."
                ), created_at=0)


PHONE_LLM_FALLBACK = "Sorry, I missed that. I'm here. Please say it again."


def recover_phone_llm_error(session, error):
    if getattr(error, "type", "") != "llm_error" or getattr(error, "recoverable", False):
        return False
    try:
        session.say(PHONE_LLM_FALLBACK, allow_interruptions=True)
        return True
    except RuntimeError:
        return False


@server.rtc_session(agent_name="callpilot-alex")
async def entrypoint(ctx: JobContext):
    await ctx.connect()
    history = CallHistory(ctx)
    if history.task and any(p.identity.startswith("caller-") for p in ctx.room.remote_participants.values()):
        history.send("started")
    inference = Inference.from_env()
    try:
        if inference.mode == "local":
            from providers.ollama import verify_ollama

            await asyncio.to_thread(verify_ollama)
    except RuntimeError:
        history.send("ended", status="failed", reason="local_model_unavailable")
        logger.error("Ollama is unavailable for the requested call.")
        await ctx.room.local_participant.set_attributes({"callpilot.error": "local-model"})
        return

    studio = Studio(ctx.room.name)
    try:
        config = await studio.configure()
        if inference.mode == "local":
            from providers.piper import PiperTTS

            model_path = voice_path(config["voice"])
            speech = (ctx.proc.userdata["tts"] if model_path == PIPER_MODEL
                      else await asyncio.to_thread(PiperTTS, model_path))
    except Exception:
        history.send("ended", status="failed", reason="agent_configuration_unavailable")
        logger.warning("Agent configuration or voice could not be loaded.")
        await ctx.room.local_participant.set_attributes({"callpilot.error": "agent-config"})
        return

    voice_call = ctx.room.name.startswith(VOICE_PREFIX)
    teler_call = ctx.room.name.startswith(VOICE_PREFIX + "teler-")
    scheduler = None
    if not teler_call and config.get("tools"):
        tool_session = ToolSession(ctx.room.name)
        if await tool_session.claim():
            scheduler = Scheduler(tool_session)

    if inference.mode == "cloud":
        from providers.cloud import CONNECT_OPTIONS, PHONE_CONNECT_OPTIONS, create_models

        recognizer, model, speech = create_models(inference, phone_test=teler_call)
        options = PHONE_CONNECT_OPTIONS if teler_call else CONNECT_OPTIONS
    else:
        from providers.ollama import LLM_CONNECT_OPTIONS, create_llm

        recognizer, model = ctx.proc.userdata["stt"], create_llm()
        options = SessionConnectOptions(llm_conn_options=LLM_CONNECT_OPTIONS)

    agent = (TelerTestAgent(config) if teler_call else
             ThreeExchangeAgent(studio, config, scheduler) if voice_call else
             StudioAgent(studio, config, scheduler))
    session = AgentSession(
        vad=ctx.proc.userdata["vad"],
        stt=recognizer,
        llm=model,
        conn_options=options,
        tts=speech,
        turn_handling={
            "turn_detection": "vad",
            "interruption": {"mode": "vad"},
            "preemptive_generation": {"enabled": not (voice_call or config["knowledge"] or scheduler)},
        },
    )
    history.bind(session)
    if os.getenv("CALLPILOT_METRICS_FILE"):
        record_metrics(session, ctx.room.name, os.environ["CALLPILOT_METRICS_FILE"])
    provider_failed = asyncio.Event()

    @session.on("error")
    def on_error(event):
        if not getattr(event.error, "recoverable", False):
            if teler_call and recover_phone_llm_error(session, event.error):
                logger.warning("Telephone LLM response failed; keeping speech recognition active.")
                return
            logger.error("Voice pipeline error in %s", type(event.error).__name__)
            history.send("ended", status="failed", reason="voice_pipeline_error")
            provider_failed.set()

    async def report_failure():
        await provider_failed.wait()
        is_cloud = inference.mode == "cloud"
        try:
            await ctx.room.local_participant.set_attributes(
                {"callpilot.error": "inference-provider" if is_cloud else "local-model"})
        finally:
            if is_cloud:
                ctx.shutdown(reason="voice_pipeline_error")

    async def close_conversation(reason):
        history.send("ended", status="completed", reason=reason)
        try:
            await ctx.api.room.delete_room(api.DeleteRoomRequest(room=ctx.room.name))
        except Exception:
            logger.warning("Could not close the room at the conversation limit.")
            await session.aclose()
            ctx.shutdown(reason=reason)

    exchange_complete = asyncio.Event()
    if voice_call:
        @session.on("conversation_item_added")
        def on_item(event):
            if agent.exchanges == 3 and event.item.role == "assistant":
                exchange_complete.set()

    async def enforce_limit():
        try:
            await asyncio.wait_for(exchange_complete.wait(), config["max_duration_seconds"])
        except TimeoutError:
            await close_conversation("max_duration")
        else:
            await close_conversation("exchange_limit")

    reporter = asyncio.create_task(report_failure())
    limiter = asyncio.create_task(enforce_limit())

    async def cleanup():
        reporter.cancel()
        limiter.cancel()
        await asyncio.gather(reporter, limiter, return_exceptions=True)
        if inference.mode == "cloud":
            try:
                await session.aclose()
            finally:
                await asyncio.gather(recognizer.aclose(), model.aclose(), speech.aclose(), return_exceptions=True)

    ctx.add_shutdown_callback(cleanup)
    await session.start(
        room=ctx.room,
        agent=agent,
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
            validate_inference(Inference.from_env())
        except Exception as exc:
            raise SystemExit(f"Inference startup check failed: {exc}") from exc
    cli.run_app(server)
