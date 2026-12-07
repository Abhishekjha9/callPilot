"""Conversation-side scheduling orchestration for the voice agent.

The language model never calls tools or decides outcomes. For each caller turn this module parses a deterministic
intent, asks the backend to act through authenticated, rate-limited, idempotent endpoints, and returns either
exact sentences to speak. The model never phrases scheduling results: a local 3B model was observed inventing
times and omitting confirmations when asked to. Bookings need the backend's
read-back to finish playing, then an explicit "yes" that the backend itself classifies. Every request has a tight
timeout; any failure yields a note that nothing was booked, so the conversation always continues.
"""
import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx2 as httpx

from intents import parse

log = logging.getLogger("callpilot.tools")
REQUEST_TIMEOUT = 2.5
TURN_BUDGET = 4.0
UNAVAILABLE = ("Sorry, I can't reach our scheduling system right now, so nothing has been booked. "
               "I can have the team follow up with you, or we can try again in a moment.")
OUTCOMES = {
    "declined": "No problem, I haven't booked that. Which other day or time would suit you?",
    "expired": "That time is no longer held, so nothing was booked. Shall I check availability again?",
    "unavailable": "Sorry, that time was just taken, so nothing was booked. Would you like me to find another time?",
    "unclear_limit": "I haven't booked anything. Let's start again: which day and time would you like?",
    "action_closed": "That proposal is no longer open, so nothing new was booked. Shall I check availability again?",
}
INSTRUCTIONS = (
    "You can help callers book appointments. A separate scheduling system checks availability and makes bookings, "
    "and its messages are spoken to the caller directly. Never state available times, and never say an appointment "
    "is booked, reserved, or confirmed yourself: when the caller wants an appointment, ask which day and time they "
    "would like and their name. Never ask for payment details or passwords."
)


@dataclass
class Turn:
    """Exact sentences to speak (never paraphrased by the model), and a proposal to mark presented after playout."""
    lines: list[str] = field(default_factory=list)
    present: str | None = None

    @property
    def speak(self) -> str | None:
        return speakable(" ".join(self.lines)) or None


def idempotency_key(kind: str, message_id: str | None) -> str:
    base = re.sub(r"[^A-Za-z0-9_.:\-]", "", f"{kind}:{message_id or uuid4().hex}")[:120]
    return base if len(base) >= 8 else f"{base}:{uuid4().hex}"[:120]


def spoken_day(day: date) -> str:
    return f"{day:%A}, {day:%B} {day.day}"


def speakable(text: str) -> str:
    """Make clock times and zone names read naturally by text-to-speech ("9:00 AM" -> "9 AM",
    "Asia/Kolkata" -> "Kolkata"). Piper otherwise says "nine zero zero" and "Asia slash Kolkata"."""
    text = re.sub(r"\b(\d{1,2}):00\s?([AP]M)\b", r"\1 \2", text)
    return re.sub(r"\b(?:[A-Z][A-Za-z]+/)+([A-Z][A-Za-z_]+)\b", lambda m: m.group(1).replace("_", " "), text)


def spoken_list(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


class ToolSession:
    """Authenticated client for the backend's per-call tool endpoints."""

    def __init__(self, room: str):
        self.key = os.getenv("CALLPILOT_SERVICE_KEY")
        base = os.getenv("CALLPILOT_API_URL", "http://127.0.0.1:8000").rstrip("/")
        self.url = f"{base}/api/internal/calls/{room}"
        self.token = None
        self.tools: set[str] = set()
        self.scheduling: dict | None = None

    async def claim(self) -> bool:
        if not self.key:
            return False
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                response = await client.post(self.url + "/tool-session", headers={"Authorization": f"Bearer {self.key}"})
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError):
            log.warning("Agent tools are unavailable for this call.")
            return False
        self.token, self.tools, self.scheduling = data["token"], set(data.get("tools") or []), data.get("scheduling")
        return bool(self.tools)

    async def post(self, path: str, key: str, payload: dict | None = None) -> tuple[int, dict]:
        headers = {"Authorization": f"Bearer {self.key}", "X-Call-Token": self.token or "", "Idempotency-Key": key}
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                response = await client.post(self.url + path, headers=headers, json=payload)
                return response.status_code, response.json()
        except (httpx.HTTPError, ValueError):
            log.warning("Tool request %s failed.", path.rsplit("/", 1)[-1])
            return 0, {"ok": False, "code": "unreachable"}


class Scheduler:
    def __init__(self, session: ToolSession):
        self.session = session
        self.pending: dict | None = None
        self.presenting: asyncio.Task | None = None
        self.last_day: date | None = None
        self.contact: dict = {}
        self.caller_words: list[str] = []

    @property
    def tools(self):
        return self.session.tools

    def today(self) -> date:
        name = (self.session.scheduling or {}).get("timezone") or "UTC"
        try:
            return datetime.now(ZoneInfo(name)).date()
        except Exception:
            return datetime.now(timezone.utc).date()

    async def handle(self, text: str, message_id: str | None) -> Turn:
        try:
            return await asyncio.wait_for(self._handle(text, message_id), TURN_BUDGET)
        except TimeoutError:
            log.warning("Scheduling turn exceeded its time budget.")
            return Turn([UNAVAILABLE])

    def presented(self, handle, action_id: str):
        """Mark the proposal as read back only after the exact read-back finished playing uninterrupted."""
        async def mark():
            try:
                await handle.wait_for_playout()
            except Exception:
                return
            if handle.interrupted:
                return
            status, _ = await self.session.post(f"/actions/{action_id}/presented", idempotency_key("present", action_id))
            if status == 200 and self.pending and self.pending["action_id"] == action_id:
                self.pending["presented"] = True
        self.presenting = asyncio.create_task(mark())

    async def _handle(self, text: str, message_id: str | None) -> Turn:
        self.caller_words.append(text)
        evidence = " ".join(self.caller_words[-8:])[-2000:]
        intent = parse(text, self.today())
        self.contact.update(intent.contact)
        lines: list[str] = []

        if self.pending:
            if self.presenting and not self.presenting.done():
                try:
                    await asyncio.wait_for(asyncio.shield(self.presenting), 1.5)
                except TimeoutError:
                    pass
            if not self.pending["presented"]:
                return Turn([self.pending["read_back"]], present=self.pending["action_id"])
            status, body = await self.session.post("/tools/confirm_appointment", idempotency_key("confirm", message_id), {
                "action_id": self.pending["action_id"], "utterance": text[:500], "event_id": message_id})
            result = body.get("result") if status == 200 else body.get("code")
            if result == "confirmed":
                self.pending = None
                return Turn([f"You're booked: {body['summary']}. Is there anything else I can help with?"])
            if result == "ambiguous" and not (intent.at or intent.day):
                return Turn([body["read_back"]])
            if result in OUTCOMES or result == "ambiguous":
                self.pending = None  # a new day or time in an unclear reply replaces the proposal below
                if result != "ambiguous":
                    lines.append(OUTCOMES[result])
                if not (intent.at or intent.day):
                    return Turn(lines or [OUTCOMES["unclear_limit"]])
            else:
                return Turn([UNAVAILABLE])

        if "capture_lead" in self.tools and intent.contact:
            await self.session.post("/tools/capture_lead", idempotency_key("lead", message_id),
                                    {**intent.contact, "evidence": evidence})

        day = intent.day or (self.last_day if intent.at else None)
        engaged = intent.scheduling or intent.availability or self.last_day is not None
        if intent.at and day and "propose_appointment" in self.tools and (intent.booking or engaged):
            payload = {"date": day.isoformat(), "time": intent.at.strftime("%H:%M"), "evidence": evidence,
                       **{k: v for k, v in self.contact.items() if k in ("name", "phone", "email")}}
            status, body = await self.session.post("/tools/propose_appointment", idempotency_key("propose", message_id), payload)
            self.last_day = day
            if status == 200:
                self.pending = {"action_id": body["action_id"], "read_back": body["read_back"], "presented": False}
                return Turn([*lines, body["read_back"]], present=body["action_id"])
            if body.get("code") == "slot_unavailable":
                times = [slot["label"] for slot in body.get("alternatives", [])[:3]]
                lines.append(f"Sorry, that time on {spoken_day(day)} isn't available. "
                             + (f"I could do {spoken_list(times)}. Which works best?" if times
                                else "There are no other free times that day. Would another day work?"))
            elif body.get("code") in {"nonexistent_local_time", "invalid_input", "date_out_of_range"}:
                lines.append("Sorry, I can't book that date or time. Could you suggest another day or time?")
            else:
                lines.append(UNAVAILABLE)
            return Turn(lines)

        if day and "check_availability" in self.tools and engaged:
            status, body = await self.session.post("/tools/check_availability", idempotency_key("availability", message_id),
                                                   {"date": day.isoformat()})
            self.last_day = day
            if status == 200 and body.get("slots"):
                times = [slot["label"] for slot in body["slots"][:3]]
                lines.append(f"On {spoken_day(day)} I have {spoken_list(times)} free, "
                             f"{body['timezone'].replace('_', ' ')} time. Which would you prefer?")
            elif status == 200:
                later = [spoken_day(date.fromisoformat(d)) for d in body.get("next_available_dates", [])[:3]]
                lines.append(f"Sorry, there are no free times on {spoken_day(day)}. "
                             + (f"The next days with openings are {spoken_list(later)}." if later
                                else "I don't see openings soon; I can have the team follow up."))
            elif body.get("code") == "date_out_of_range":
                lines.append(f"Sorry, {spoken_day(day)} is outside our booking window. Could you pick a nearer date?")
            else:
                lines.append(UNAVAILABLE)
        elif intent.scheduling and "check_availability" in self.tools:
            lines.append("Sure, I can help with that. Which day works best for you?")
        return Turn(lines)
