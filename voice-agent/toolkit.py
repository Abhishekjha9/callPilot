"""Conversation-side scheduling orchestration for the voice agent.

The language model never calls tools or decides outcomes. For each caller turn this module parses a deterministic
intent, asks the backend to act through authenticated, rate-limited, idempotent endpoints, and returns either
system notes for the model to phrase or an exact read-back sentence to speak. Bookings need the backend's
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
PREFIX = "SCHEDULING SYSTEM:"
UNAVAILABLE = (f"{PREFIX} The scheduling system did not respond, so nothing was checked or booked. Do not claim any "
               "booking. Offer to have the team follow up, or to try again in a moment.")
OUTCOMES = {
    "declined": f"{PREFIX} The caller declined that time, so nothing was booked. Ask which other day or time they prefer.",
    "expired": f"{PREFIX} The proposal expired before it was confirmed, so nothing was booked. Offer to check availability again.",
    "unavailable": f"{PREFIX} That time was just taken, so nothing was booked. Apologize and offer to find another time.",
    "unclear_limit": f"{PREFIX} The answer stayed unclear, so nothing was booked. Offer to start over with a day and time.",
    "action_closed": f"{PREFIX} That proposal is no longer open, so nothing new was booked. Offer to check availability again.",
}
INSTRUCTIONS = (
    "You can help callers book appointments. A separate scheduling system checks availability and makes bookings; "
    f"its results appear in notes that start with '{PREFIX}'. Only offer times listed in those notes, at most three "
    "at a time. Never say an appointment is booked, reserved, or confirmed unless a note says BOOKING CONFIRMED. "
    "To book, ask for the caller's name and their preferred day and time. Never ask for payment details or passwords."
)


@dataclass
class Turn:
    notes: list[str] = field(default_factory=list)
    speak: str | None = None
    present: str | None = None


def idempotency_key(kind: str, message_id: str | None) -> str:
    base = re.sub(r"[^A-Za-z0-9_.:\-]", "", f"{kind}:{message_id or uuid4().hex}")[:120]
    return base if len(base) >= 8 else f"{base}:{uuid4().hex}"[:120]


def spoken_day(day: date) -> str:
    return f"{day:%A}, {day:%B} {day.day}"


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
        notes: list[str] = []

        if self.pending:
            if self.presenting and not self.presenting.done():
                try:
                    await asyncio.wait_for(asyncio.shield(self.presenting), 1.5)
                except TimeoutError:
                    pass
            if not self.pending["presented"]:
                return Turn(speak=self.pending["read_back"], present=self.pending["action_id"])
            status, body = await self.session.post("/tools/confirm_appointment", idempotency_key("confirm", message_id), {
                "action_id": self.pending["action_id"], "utterance": text[:500], "event_id": message_id})
            result = body.get("result") if status == 200 else body.get("code")
            if result == "confirmed":
                self.pending = None
                return Turn([f"{PREFIX} BOOKING CONFIRMED: {body['summary']}. Tell the caller it is booked and ask if "
                             "they need anything else."])
            if result == "ambiguous" and not (intent.at or intent.day):
                return Turn(speak=body["read_back"])
            if result in OUTCOMES or result == "ambiguous":
                self.pending = None  # a new day or time in an unclear reply replaces the proposal below
                if result != "ambiguous":
                    notes.append(OUTCOMES[result])
                if not (intent.at or intent.day):
                    return Turn(notes)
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
                return Turn(notes, speak=body["read_back"], present=body["action_id"])
            if body.get("code") == "slot_unavailable":
                times = ", ".join(slot["label"] for slot in body.get("alternatives", [])[:6]) or "none"
                notes.append(f"{PREFIX} That time on {spoken_day(day)} is not available. Free times that day: {times}.")
            elif body.get("code") in {"nonexistent_local_time", "invalid_input", "date_out_of_range"}:
                notes.append(f"{PREFIX} That date or time cannot be booked. Ask for another day or time.")
            else:
                notes.append(UNAVAILABLE)
            return Turn(notes)

        if day and "check_availability" in self.tools and engaged:
            status, body = await self.session.post("/tools/check_availability", idempotency_key("availability", message_id),
                                                   {"date": day.isoformat()})
            self.last_day = day
            if status == 200 and body.get("slots"):
                times = ", ".join(slot["label"] for slot in body["slots"])
                notes.append(f"{PREFIX} Free {body['duration_minutes']}-minute times on {spoken_day(day)} "
                             f"({body['timezone'].replace('_', ' ')} time): {times}. Offer up to three and ask which they prefer.")
            elif status == 200:
                later = ", ".join(spoken_day(date.fromisoformat(d)) for d in body.get("next_available_dates", [])) or "none soon"
                notes.append(f"{PREFIX} There are no free times on {spoken_day(day)}. Next days with availability: {later}.")
            elif body.get("code") == "date_out_of_range":
                notes.append(f"{PREFIX} {spoken_day(day)} is outside the booking window. Ask for a nearer date.")
            else:
                notes.append(UNAVAILABLE)
        elif intent.scheduling and "check_availability" in self.tools:
            notes.append(f"{PREFIX} The caller wants to schedule. Ask which day suits them.")
        return Turn(notes)
