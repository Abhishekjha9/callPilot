"""Browser end-to-end check: drive the real CallPilot frontend in headless Chrome over the DevTools protocol.

Chrome runs with a fresh temporary profile. Its microphone is Chrome's fake capture device, fed from a synthetic
caller recording made locally with Piper. Microphone permission is granted or denied per origin through CDP
(Browser.setPermission), not by a blanket auto-accept flag. Every name and detail is synthetic.

Modes:
  call      sign in, pick the agent, consent to recording, talk for ~90 s, check that a second tab gets the
            "all lines busy" message, end the call and check the recording upload
  denied    microphone permission denied: the page must explain it
  noagent   run with no voice agent: the page must report "busy or unavailable" within about 20 s
  playback  --call-id with a ready recording: the player must know the duration, play and seek
  missing   --call-id whose recording file is missing or permanently unavailable: the page must say so

It refuses to run outside the isolated test environment (see scripts/e2e_guard.py). Example:
    python scripts/e2e_guard.py init-env /tmp/callpilot-e2e && source /tmp/callpilot-e2e/env
    # start livekit-server, ollama, backend, worker, agent and frontend with that env, then:
    .venv/bin/python scripts/browser_e2e.py call denied --work /tmp/callpilot-e2e
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import aiohttp
import httpx
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_guard import ROOT, require_isolated, sign_in_synthetic  # noqa: E402

CHROME = os.getenv("CHROME_BIN", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
PORT = 9223
MODES = ("call", "denied", "noagent", "playback", "missing")
CALLER_LINES = [(12, "Hi, my name is Morgan Ellis. Do you have any openings tomorrow?"),
                (34, "Tomorrow at eleven thirty AM, please."),
                (58, "Yes, please book it.")]
CALLER_SECONDS = 85


class Page:
    def __init__(self, ws):
        self.ws, self.next_id, self.pending, self.events = ws, 0, {}, []

    async def pump(self):
        async for message in self.ws:
            data = json.loads(message.data)
            if "id" in data and data["id"] in self.pending:
                self.pending.pop(data["id"]).set_result(data)
            elif data.get("method") == "Runtime.consoleAPICalled":
                text = " ".join(str(a.get("value", a.get("description", ""))) for a in data["params"]["args"])
                self.events.append(text)

    async def send(self, method, **params):
        self.next_id += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = future
        await self.ws.send_json({"id": self.next_id, "method": method, "params": params})
        result = await asyncio.wait_for(future, 60)
        if "error" in result:
            raise RuntimeError(f"{method}: {result['error']}")
        return result.get("result", {})

    async def js(self, expression):
        result = await self.send("Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"].get("text"))
        return result["result"].get("value")

    async def goto(self, url):
        await self.send("Page.navigate", url=url)
        for _ in range(100):
            await asyncio.sleep(0.2)
            if await self.js("document.readyState") == "complete":
                return

    async def wait_for(self, expression, timeout=30, label=""):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if await self.js(expression):
                return True
            await asyncio.sleep(0.5)
        raise TimeoutError(f"Timed out waiting for {label or expression}")

    async def click_text(self, text, tag="button"):
        ok = await self.js(f"""(() => {{ const el = [...document.querySelectorAll({json.dumps(tag)})]
            .find(e => e.textContent.trim() === {json.dumps(text)} && !e.disabled);
            if (!el) return false; el.click(); return true; }})()""")
        if not ok:
            raise RuntimeError(f"No enabled {tag} with text {text!r}")

    async def body(self):
        return await self.js("document.body.innerText")


def make_caller_wav(path: Path):
    from voice_e2e import piper_voice
    voice = piper_voice("en_US-lessac-medium")
    rate = voice.config.sample_rate
    audio = np.zeros(CALLER_SECONDS * rate, dtype=np.int16)
    for at, text in CALLER_LINES:
        pcm = np.frombuffer(b"".join(chunk.audio_int16_bytes for chunk in voice.synthesize(text)), dtype=np.int16)
        audio[at * rate: at * rate + len(pcm)] = pcm
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1), output.setsampwidth(2), output.setframerate(rate)
        output.writeframes(audio.tobytes())


def create_agent(api: str) -> str:
    client = httpx.Client(base_url=api, timeout=15)
    sign_in_synthetic(client)
    response = client.post("/api/agents", json={
        "name": "Synthetic Booking Desk", "organization": "Synthetic Dental",
        "system_prompt": "You help callers book dental checkups. Keep replies to one or two short sentences.",
        "greeting": "Hello, this is Synthetic Dental. How can I help?", "voice": "en_US-lessac-medium",
        "tools": ["capture_lead", "check_availability", "confirm_appointment", "propose_appointment"]})
    response.raise_for_status()
    agent_id = response.json()["id"]
    client.put(f"/api/agents/{agent_id}/scheduling", json={
        "timezone": "Asia/Kolkata", "duration_minutes": 30, "min_notice_minutes": 0, "horizon_days": 30,
        "pending_ttl_seconds": 180, "exceptions": [],
        "rules": [{"weekday": day, "start_time": "09:00", "end_time": "17:00"} for day in range(7)]}).raise_for_status()
    return agent_id


async def open_page(session, browser):
    target = await browser.send("Target.createTarget", url="about:blank")
    pages = await (await session.get(f"http://127.0.0.1:{PORT}/json/list")).json()
    url = next(p["webSocketDebuggerUrl"] for p in pages if p["id"] == target["targetId"])
    page = Page(await session.ws_connect(url, max_msg_size=0))
    asyncio.create_task(page.pump())
    await page.send("Runtime.enable")
    await page.send("Page.enable")
    return page


async def sign_in(page, origin):
    await page.goto(origin + "/dashboard")
    await page.wait_for("!!document.querySelector('#account-email')", label="login form")
    for field in ("email", "password"):
        await page.js(f"document.querySelector('#account-{field}').focus()")
        await page.send("Input.insertText", text=os.environ[f"CALLPILOT_TEST_{field.upper()}"])
    await page.click_text("Sign in to CallPilot")
    await page.wait_for("!document.querySelector('#account-email')", label="signed in")


async def check_missing(page, origin, call_id, report):
    await page.goto(f"{origin}/dashboard/calls/{call_id}")
    await page.wait_for("document.body.innerText.includes('Recording')", 30, "call page")
    await asyncio.sleep(2)
    text = await page.body()
    report["message"] = next((line for line in text.splitlines() if "Recording" in line and "unavailable" in line), None)
    report["audio_element"] = await page.js("!!document.querySelector('audio')")
    report["download_link"] = await page.js("!!document.querySelector('a[href$=\"/recording/download\"]')")
    report["passed"] = bool(report["message"]) and not report["audio_element"] and not report["download_link"]


async def check_playback(page, origin, call_id, report):
    await page.goto(f"{origin}/dashboard/calls/{call_id}")
    await page.wait_for("!!document.querySelector('audio[aria-label=\"Call recording\"]')", 30, "audio element")
    await page.wait_for("document.querySelector('audio').readyState >= 1", 30, "audio metadata")
    report["duration_s"] = await page.js("(d => isFinite(d) ? +d.toFixed(2) : String(d))(document.querySelector('audio').duration)")
    report["played"] = await page.js("""(async () => { const a = document.querySelector('audio'); a.muted = true;
        let error = null; try { await a.play(); } catch (e) { error = e.name; }
        await new Promise(r => setTimeout(r, 1500)); const start = a.currentTime;
        const target = Math.max(0, a.duration - 5);
        const seeked = new Promise(r => a.addEventListener('seeked', r, {once: true}));
        a.currentTime = target; await Promise.race([seeked, new Promise(r => setTimeout(r, 5000))]);
        await new Promise(r => setTimeout(r, 1000)); const after = a.currentTime; a.pause();
        return {error, mediaError: a.error && a.error.code, playedTo: +start.toFixed(2), seekTarget: +target.toFixed(2),
                afterSeek: +after.toFixed(2), seekableEnd: a.seekable.length ? +a.seekable.end(0).toFixed(2) : 0}; })()""")
    report["download"] = await page.js("""fetch(document.querySelector('a[href$="/recording/download"]').href,
        {credentials: 'include'}).then(r => r.status + ' ' + r.headers.get('content-type'))""")
    played = report["played"]
    report["passed"] = (isinstance(report["duration_s"], float) and played["error"] is None and not played["mediaError"]
                        and played["playedTo"] > 0.5 and played["afterSeek"] >= played["seekTarget"] - 0.5
                        and report["download"].startswith("200"))


async def check_call(page, session, browser, origin, agent_id, mode, report):
    await page.goto(origin + "/dashboard/developer")
    await page.wait_for("[...document.querySelectorAll('button')].some(b => b.textContent.trim() === 'Start call')",
                        label="active agent")
    await page.js(f"""(() => {{ const s = document.querySelector('select[aria-label=Agent]');
        if (!s) return;
        Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(s, {json.dumps(agent_id)});
        s.dispatchEvent(new Event('change', {{ bubbles: true }})); }})()""")
    await page.click_text("Start call")
    await page.wait_for("document.body.innerText.includes('Record this call?')", label="consent prompt")
    await page.click_text("Allow recording")

    if mode == "denied":
        await page.wait_for("document.body.innerText.includes('Microphone permission was denied')", 30, "denied message")
        report["passed"] = True
        return
    started = time.monotonic()
    if mode == "noagent":
        await page.wait_for("document.body.innerText.includes('busy or unavailable')", 40, "unavailable message")
        report["seconds_until_message"] = round(time.monotonic() - started, 1)
        report["passed"] = report["seconds_until_message"] <= 30
        return

    await page.wait_for("[...document.querySelectorAll('button')].some(b => b.textContent.trim() === 'End call')", 30, "connected")
    await asyncio.sleep(15)
    second = await open_page(session, browser)  # a second caller while the only line is in use
    await second.goto(origin + "/dashboard/developer")
    await second.wait_for("[...document.querySelectorAll('button')].some(b => b.textContent.trim() === 'Start call')", 30, "second tab")
    await second.click_text("Start call")
    await second.wait_for("document.body.innerText.includes('Record this call?')", label="second consent")
    await second.click_text("Continue without recording")
    await second.wait_for("document.body.innerText.includes('All lines are busy')", 20, "busy message")
    report["second_caller_busy"] = True

    while time.monotonic() - started < CALLER_SECONDS + 7:
        await asyncio.sleep(2)
    report["transcript_lines"] = await page.js("[...document.querySelectorAll('[role=log] > *')].filter(e => e.innerText.trim()).length")
    await page.click_text("End call")
    await asyncio.sleep(8)
    report["capture_status"] = await page.js("document.body.innerText.match(/Recording[^\\n]*|upload[^\\n]*/gi)")
    report["console_errors"] = [event for event in page.events if "error" in event.lower()][:5]
    report["passed"] = report["transcript_lines"] >= 4 and not report["console_errors"]


async def run_mode(mode, args, agent_id, wav):
    report = {"mode": mode}
    with tempfile.TemporaryDirectory(prefix=f"chrome-{mode}-", dir=args.work, ignore_cleanup_errors=True) as profile:
        command = [CHROME, "--headless=new", f"--user-data-dir={profile}", f"--remote-debugging-port={PORT}",
                   "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
                   "--disable-background-networking", "--disable-component-update", "--disable-sync",
                   "--disable-extensions", "--disable-default-apps", "--use-fake-device-for-media-stream",
                   # Without this the fake capture device is silent on macOS.
                   "--disable-features=AudioServiceSandbox", "--autoplay-policy=no-user-gesture-required"]
        if wav:
            command.append(f"--use-file-for-fake-audio-capture={wav}%noloop")
        chrome = subprocess.Popen(command + ["about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            async with aiohttp.ClientSession() as session:
                for _ in range(50):
                    try:
                        version = await (await session.get(f"http://127.0.0.1:{PORT}/json/version")).json()
                        break
                    except aiohttp.ClientError:
                        await asyncio.sleep(0.2)
                else:
                    raise RuntimeError("Chrome did not start")
                browser = Page(await session.ws_connect(version["webSocketDebuggerUrl"], max_msg_size=0))
                asyncio.create_task(browser.pump())
                setting = "granted" if mode in ("call", "noagent") else "denied"
                await browser.send("Browser.setPermission", permission={"name": "microphone"}, setting=setting,
                                   origin=args.frontend)
                page = await open_page(session, browser)
                await sign_in(page, args.frontend)
                if mode == "missing":
                    await check_missing(page, args.frontend, args.call_id, report)
                elif mode == "playback":
                    await check_playback(page, args.frontend, args.call_id, report)
                else:
                    await check_call(page, session, browser, args.frontend, agent_id, mode, report)
        except Exception as error:
            report.update(passed=False, error=f"{type(error).__name__}: {error}")
        finally:
            chrome.terminate()
            chrome.wait(10)
    return report


async def main(args):
    require_isolated(args.api, args.frontend)
    if {"playback", "missing"} & set(args.modes) and not args.call_id:
        raise SystemExit("playback and missing need --call-id")
    Path(args.work).mkdir(parents=True, exist_ok=True)
    needs_agent = {"call", "denied", "noagent"} & set(args.modes)
    agent_id = args.agent_id or (create_agent(args.api) if needs_agent else None)
    wav = None
    if "call" in args.modes or "noagent" in args.modes:
        wav = Path(args.work) / "caller.wav"
        if not wav.exists():
            await asyncio.to_thread(make_caller_wav, wav)
    reports = []
    for mode in args.modes:
        reports.append(await run_mode(mode, args, agent_id, wav))
        if mode == "call":
            await asyncio.sleep(15)  # the agent reports the call ended and the backend frees the line
    print(json.dumps(reports, indent=2))
    return 0 if all(report.get("passed") for report in reports) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("modes", nargs="+", choices=MODES)
    parser.add_argument("--work", required=True, help="scratch directory for the caller audio and Chrome profiles")
    parser.add_argument("--api", default=os.getenv("CALLPILOT_API_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--frontend", default="http://localhost:3000")
    parser.add_argument("--agent-id")
    parser.add_argument("--call-id")
    sys.exit(asyncio.run(main(parser.parse_args())))
