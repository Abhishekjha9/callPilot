"""Voice latency and resource benchmark: one call, then two simultaneous calls, against the local stack.

Each synthetic caller (LiveKit participant, Piper voice) runs the same mix of turns: two general questions that
only need the LLM, and three scheduling turns that also use the agent's tools. It measures:

* caller-side response latency: end of the caller's speech to the first audible agent reply,
* agent-side per-stage latency (STT, end of turn, LLM time to first token and total, TTS time to first byte),
  read from the agent's metrics file (start the agent with CALLPILOT_METRICS_FILE set),
* CPU and resident memory of each service process group and of the whole machine, sampled every 0.5 s.

The caller does not transcribe the agent's replies, so the harness adds almost no CPU load of its own.

Run it in the isolated test environment only (it refuses otherwise). Two simultaneous calls need the backend and
agent started with CALLPILOT_MAX_CONCURRENT_CALLS=2 for the benchmark; the product default stays 1.
    .venv/bin/python scripts/voice_benchmark.py --metrics-file "$CALLPILOT_METRICS_FILE" --out bench.json
"""
import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path

import httpx
import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_guard import require_isolated  # noqa: E402
from browser_e2e import create_agent  # noqa: E402
import voice_e2e  # noqa: E402
from voice_e2e import API, RATE, open_call, piper_voice, synthesize  # noqa: E402

CALLERS = [("Jordan Lee", "ten AM"), ("Riley Park", "two PM")]


def turns(name, slot):
    return [("general", "Hi there. What kind of services does your clinic offer?"),
            ("general", "What should I bring to my first checkup?"),
            ("scheduling", "Do you have any openings tomorrow?"),
            ("scheduling", f"My name is {name}. Tomorrow at {slot}, please."),
            ("scheduling", "No, thank you. That is all.")]


class NoTranscription:
    """Stands in for the caller's speech-to-text: replies are timed, not transcribed."""

    @staticmethod
    def transcribe(audio, **_):
        return [], None


GROUPS = {
    "agent": lambda cmd: "voice-agent/agent.py" in cmd,
    "ollama": lambda cmd: "ollama" in cmd,
    "livekit": lambda cmd: "livekit-server" in cmd,
    "backend": lambda cmd: "backend.app.main" in cmd,
    "worker": lambda cmd: "backend.app.worker" in cmd,
}


class Sampler:
    def __init__(self):
        self.samples, self.processes, self.task = [], {}, None
        psutil.cpu_percent()

    def _group_roots(self):
        roots = {}
        for process in psutil.process_iter(["cmdline"]):
            command = " ".join(process.info["cmdline"] or [])
            for group, match in GROUPS.items():
                if match(command) and "voice_benchmark" not in command:
                    roots.setdefault(group, []).append(process)
        return roots

    def snapshot(self):
        sample = {"t": time.monotonic(), "system_cpu": psutil.cpu_percent(),
                  "system_used_mb": psutil.virtual_memory().used / 2**20, "groups": {}}
        for group, roots in self._group_roots().items():
            members = {p.pid: p for root in roots for p in [root, *root.children(recursive=True)]}
            cpu = rss = 0.0
            for pid, process in members.items():
                cached = self.processes.setdefault(pid, process)
                try:
                    cpu += cached.cpu_percent()
                    rss += cached.memory_info().rss
                except psutil.Error:
                    continue
            sample["groups"][group] = {"cpu": cpu, "rss_mb": rss / 2**20}
        return sample

    async def run(self):
        while True:
            self.samples.append(await asyncio.to_thread(self.snapshot))
            await asyncio.sleep(0.5)

    def start(self):
        self.samples = []
        self.task = asyncio.create_task(self.run())

    async def stop(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        return summarize_resources(self.samples[1:])  # the first sample primes the per-process CPU counters


def summarize_resources(samples):
    if not samples:
        return {}
    out = {"system_cpu_percent": stats([s["system_cpu"] for s in samples]),
           "system_used_mb_peak": round(max(s["system_used_mb"] for s in samples))}
    for group in GROUPS:
        cpu = [s["groups"][group]["cpu"] for s in samples if group in s["groups"]]
        rss = [s["groups"][group]["rss_mb"] for s in samples if group in s["groups"]]
        if cpu:
            out[group] = {"cpu_percent_mean": round(statistics.fmean(cpu)), "cpu_percent_peak": round(max(cpu)),
                          "rss_mb_peak": round(max(rss))}
    return out


def stats(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    ordered = sorted(values)
    return {"n": len(values), "mean": round(statistics.fmean(values), 3), "median": round(statistics.median(values), 3),
            "p90": round(ordered[min(len(ordered) - 1, int(0.9 * len(ordered)))], 3), "max": round(max(values), 3)}


async def say_timed(caller, text):
    samples = await asyncio.to_thread(synthesize, caller.voice, text)
    caller.note("caller", text)
    await caller.queue.put(samples)
    return time.monotonic() + len(samples) / RATE  # the pump plays queued speech in real time


async def one_call(client, agent_id, voice, name, slot):
    started = time.monotonic()
    call_id, caller, tasks = await open_call(client, agent_id, voice, NoTranscription())
    result = {"call_id": call_id, "room": caller.room.name, "turns": []}
    try:
        await caller.wait_reply(90)
        result["greeting_s"] = round(caller.heard[0].started - started, 3)
        for kind, text in turns(name, slot):
            count = len(caller.heard)
            spoken_end = await say_timed(caller, text)
            await caller.wait_reply(60)
            reply = next((u for u in caller.heard[count:] if u.started > spoken_end), None)
            result["turns"].append({"kind": kind, "response_s": round(reply.started - spoken_end, 3) if reply else None})
    except Exception as error:
        result["error"] = f"{type(error).__name__}: {error}"
    finally:
        await asyncio.sleep(1)
        await caller.room.disconnect()
        for task in tasks:
            task.cancel()
    return result


def agent_metrics(path: Path, rooms: set[str]):
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []
    rows = [row for row in rows if row.get("room") in rooms]
    pick = lambda kind, key: [r[key] for r in rows if r["kind"] == kind and key in r and not r.get("cancelled")]
    return {
        "stt_duration_s": stats(pick("stt_metrics", "duration")),
        "stt_transcription_delay_s": stats(pick("turn_user", "transcription_delay")),
        "end_of_turn_delay_s": stats(pick("turn_user", "end_of_turn_delay")),
        "llm_ttft_s": stats(pick("llm_metrics", "ttft")),
        "llm_duration_s": stats(pick("llm_metrics", "duration")),
        "llm_tokens_per_second": stats(pick("llm_metrics", "tokens_per_second")),
        "tts_ttfb_s": stats(pick("tts_metrics", "ttfb")),
        "tts_duration_s": stats(pick("tts_metrics", "duration")),
    }


async def phase(label, count, client, agent_id, voice, sampler, metrics_file):
    print(f"\n=== {label}: {count} simultaneous call(s) ===", flush=True)
    sampler.start()
    await asyncio.sleep(5)
    idle = summarize_resources(sampler.samples[1:])
    sampler.samples = sampler.samples[-1:]
    calls = await asyncio.gather(*(one_call(client, agent_id, voice, *CALLERS[i]) for i in range(count)))
    resources = await sampler.stop()
    responses = [t["response_s"] for c in calls for t in c["turns"]]
    by_kind = {kind: stats([t["response_s"] for c in calls for t in c["turns"] if t["kind"] == kind])
               for kind in ("general", "scheduling")}
    await asyncio.sleep(3)  # let the agent flush its last metrics lines
    return {"label": label, "simultaneous_calls": count, "calls": calls,
            "caller_response_latency_s": stats(responses), "caller_response_latency_by_kind_s": by_kind,
            "greeting_s": stats([c.get("greeting_s") for c in calls]),
            "agent": agent_metrics(metrics_file, {c["room"] for c in calls}),
            "resources_idle_before": idle, "resources_during": resources}


async def main(args):
    require_isolated(API, os.getenv("LIVEKIT_URL", "ws://127.0.0.1:7880"))
    client = httpx.Client(base_url=API, timeout=15)
    client.post("/api/dashboard/login", json={"key": os.environ["DASHBOARD_KEY"]}).raise_for_status()
    agent_id = args.agent_id or create_agent(API)
    voice = await asyncio.to_thread(piper_voice, "en_US-amy-low")
    sampler = Sampler()
    results = {"machine": {"cpus": psutil.cpu_count(), "ram_gb": round(psutil.virtual_memory().total / 2**30, 1)},
               "phases": []}
    for count in args.calls:
        results["phases"].append(await phase(f"{count} call(s)", count, client, agent_id, voice, sampler,
                                             Path(args.metrics_file)))
        await asyncio.sleep(args.pause)  # the agent ends the job and the backend releases the line
    Path(args.out).write_text(json.dumps(results, indent=2))
    print(f"\nwrote {args.out}")
    failed = [c for p in results["phases"] for c in p["calls"] if c.get("error")]
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--metrics-file", required=True, help="the agent's CALLPILOT_METRICS_FILE")
    parser.add_argument("--calls", nargs="+", type=int, default=[1, 2], choices=[1, 2])
    parser.add_argument("--agent-id")
    parser.add_argument("--pause", type=float, default=20)
    parser.add_argument("--out", default="voice-benchmark.json")
    sys.exit(asyncio.run(main(parser.parse_args())))
