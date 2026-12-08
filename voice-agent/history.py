import asyncio
import logging
import os
from datetime import datetime, timezone
from uuid import uuid4

import httpx2 as httpx
from livekit import rtc
from livekit.agents import llm

log = logging.getLogger("callpilot.history")


class CallHistory:
    def __init__(self, ctx):
        self.ctx = ctx
        self.key = os.getenv("CALLPILOT_SERVICE_KEY")
        self.queue = asyncio.Queue()
        self.task = asyncio.create_task(self.deliver()) if self.key and ctx.room.name.startswith("callpilot-") else None
        self.terminal = None
        self.caller_left = None
        self.ready = False
        self.sip = ctx.room.name.startswith("callpilot-sip-")
        if self.task:
            ctx.room.on("participant_disconnected", self.disconnected)
            ctx.add_shutdown_callback(self.shutdown)

    def send(self, kind, timestamp=None, **data):
        if self.task:
            self.queue.put_nowait({"kind": kind, "timestamp": datetime.fromtimestamp(
                timestamp, timezone.utc
            ).isoformat() if timestamp else datetime.now(timezone.utc).isoformat(), **data})

    def disconnected(self, participant):
        if participant.identity.startswith("caller-"):
            reason = participant.disconnect_reason
            self.caller_left = rtc.DisconnectReason.Name(reason).lower() if reason is not None else "connection_lost"

    def bind(self, session):
        @session.on("user_input_transcribed")
        def user_transcribed(event):
            if event.is_final and event.transcript.strip():
                self.send("message", event.created_at, event_id=event.item_id or uuid4().hex,
                          speaker="caller", content=event.transcript)

        @session.on("conversation_item_added")
        def assistant_spoke(event):
            item = event.item
            if isinstance(item, llm.ChatMessage) and item.role == "assistant" and item.text_content:
                self.send("message", event.created_at, event_id=item.id, speaker="agent", content=item.text_content)

        @session.on("close")
        def closed(event):
            reason = event.reason.value
            self.terminal = (
                "failed" if reason == "error" or not self.ready else
                "completed" if reason == "participant_disconnected" and (self.caller_left == "client_initiated" or (self.sip and self.caller_left)) else
                "interrupted",
                self.caller_left or reason,
                event.created_at,
            )

    async def shutdown(self):
        self.ctx.room.off("participant_disconnected", self.disconnected)
        status, reason, stamp = self.terminal or (
            "completed" if self.ready and (self.caller_left == "client_initiated" or (self.sip and self.caller_left)) else
            "interrupted" if self.ready else "failed",
            self.caller_left or "worker_shutdown", None,
        )
        self.send("ended", stamp, status=status, reason=reason)
        self.queue.put_nowait(None)
        try:
            await asyncio.wait_for(self.task, 8)
        except TimeoutError:
            log.warning("Call history queue did not drain before shutdown.")

    async def deliver(self):
        endpoint = os.getenv("CALLPILOT_API_URL", "http://127.0.0.1:8000").rstrip("/")
        url = f"{endpoint}/api/internal/calls/{self.ctx.room.name}/events"
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {self.key}"}, timeout=2) as client:
            while (payload := await self.queue.get()) is not None:
                for delay in (0, 0.3, 0.8):
                    await asyncio.sleep(delay)
                    try:
                        response = await client.post(url, json=payload)
                        if response.is_success:
                            break
                        if 400 <= response.status_code < 500:
                            log.warning("Call event rejected (HTTP %s).", response.status_code)
                            break
                    except httpx.HTTPError:
                        continue
                else:
                    log.warning("Call event delivery expired.")
