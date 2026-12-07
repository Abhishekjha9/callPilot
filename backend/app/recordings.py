import asyncio
import hmac
import io
import logging
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import select

from .config import ROOT
from .database import now
from .lifecycle import sessions
from .models import Call, Recording
from .auth import admin_required, dashboard_required, tenant
from .security import check_origin, digest

log = logging.getLogger("callpilot.recordings")
router = APIRouter(prefix="/api/calls")
LIMIT = 32 * 1024 * 1024
EXTENSIONS = {"audio/webm": "webm", "audio/mp4": "m4a", "audio/ogg": "ogg"}


class LocalRecordingStorage:
    def __init__(self):
        self.root = Path(os.getenv("RECORDING_DIR", ROOT.parent / ".callpilot" / "recordings")).resolve()

    def path(self, key):
        if Path(key).name != key or not key:
            raise ValueError("Invalid storage key")
        return self.root / key

    def write(self, key, data):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as file:
            staged = Path(file.name)
            try:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
                staged.replace(self.path(key))
            finally:
                staged.unlink(missing_ok=True)

    def delete(self, key):
        self.path(key).unlink(missing_ok=True)


def finalize_webm(data: bytes) -> tuple[bytes, float | None]:
    """Rewrite a MediaRecorder WebM so players know its duration and can seek.

    Chrome's MediaRecorder streams WebM without a Duration element or Cues (a seek index), so the dashboard
    player showed no total time and could not seek. Remuxing copies the Opus packets unchanged into a new
    container. Nothing is re-encoded, and the decoded audio is identical. If remuxing fails for any reason,
    the original bytes are kept.
    """
    import av  # PyAV is already installed with faster-whisper and LiveKit Agents

    try:
        with av.open(io.BytesIO(data), format="webm") as source:
            stream = source.streams.audio[0]
            output = io.BytesIO()
            with av.open(output, mode="w", format="webm") as target:
                copy = target.add_stream_from_template(stream)
                packets = 0
                for packet in source.demux(stream):
                    if packet.dts is None:
                        continue  # the demuxer's final flush packet
                    packet.stream = copy
                    target.mux(packet)
                    packets += 1
        fixed = output.getvalue()
        with av.open(io.BytesIO(fixed), format="webm") as check:
            duration = check.duration / 1_000_000 if check.duration else None
        if not packets or duration is None or not fixed.startswith(b"\x1aE\xdf\xa3"):
            raise ValueError("remux produced no usable audio")
        return fixed, duration
    except Exception as error:  # never lose a recording because the remux failed
        log.warning("Keeping the original WebM recording; remux failed: %s", type(error).__name__)
        return data, None


def retention_days():
    return max(1, int(os.getenv("RECORDING_RETENTION_DAYS", "30")))


def authorize_upload(request, call):
    token = request.headers.get("authorization", "").removeprefix("Bearer ")
    if not call or call.recording_consent != "granted" or not call.recording_token_hash or not hmac.compare_digest(digest(token), call.recording_token_hash):
        raise HTTPException(403, "Recording consent and the call upload key are required.")
    if call.ended_at and call.ended_at < now() - timedelta(hours=24):
        raise HTTPException(410, "The recording upload window expired.")


def is_audio(mime, data):
    return (
        mime == "audio/webm" and data.startswith(b"\x1aE\xdf\xa3") or
        mime == "audio/mp4" and data[4:8] == b"ftyp" or
        mime == "audio/ogg" and data.startswith(b"OggS")
    )


@router.put("/{call_id}/recording")
async def upload(request: Request, call_id: UUID, x_recording_duration: int = Header(ge=0, le=21600)):
    check_origin(request)
    factory = sessions(request)
    async with factory() as db:
        authorize_upload(request, await db.get(Call, call_id))
    mime = request.headers.get("content-type", "").split(";")[0]
    if mime not in EXTENSIONS:
        raise HTTPException(415, "Unsupported recording format.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > LIMIT:
            raise HTTPException(413, "Recording exceeds 32 MiB.")
        data.extend(chunk)
    if not is_audio(mime, data):
        raise HTTPException(422, "Invalid audio container.")
    store = LocalRecordingStorage()
    async with factory.begin() as db:
        call = await db.get(Call, call_id, with_for_update=True)
        authorize_upload(request, call)
        row = await db.scalar(select(Recording).where(Recording.call_id == call_id))
        if row and row.status == "ready":
            return {"status": "ready"}
        if not row or row.status not in ("pending", "incomplete", "failed"):
            raise HTTPException(409, "Recording cannot be uploaded in its current state.")
        key = f"{row.id}.{EXTENSIONS[mime]}"
        measured = None
        if mime == "audio/webm":
            data, measured = await asyncio.to_thread(finalize_webm, bytes(data))
        await asyncio.to_thread(store.write, key, data)
        row.storage_path, row.mime_type = key, mime
        row.duration_seconds = round(measured) if measured is not None else x_recording_duration
        row.size_bytes = len(data)
        row.status = call.recording_status = "ready"
        from .organizations import record_usage
        await record_usage(db, call.organization_id, "recording_bytes", row.size_bytes, f"recording:{row.id}:bytes",
                           call_id=call.id)
    return {"status": "ready"}


@router.post("/{call_id}/recording/stopped")
async def stopped(request: Request, call_id: UUID):
    check_origin(request)
    async with sessions(request).begin() as db:
        call = await db.get(Call, call_id, with_for_update=True)
        authorize_upload(request, call)
        if call.recording_stopped_at is None:
            call.recording_stopped_at = now()
    return {"status": call.recording_status}


@router.post("/{call_id}/recording/failed")
async def failed(request: Request, call_id: UUID):
    check_origin(request)
    async with sessions(request).begin() as db:
        call = await db.get(Call, call_id, with_for_update=True)
        authorize_upload(request, call)
        row = await db.scalar(select(Recording).where(Recording.call_id == call_id))
        if row and row.status in ("pending", "incomplete"):
            row.status = call.recording_status = "failed"
    return {"status": call.recording_status}


async def media(request, call_id, download=False):
    async with sessions(request)() as db:
        # Files are served only through a row of the caller's own organization; the path never comes from a client.
        row = await db.scalar(select(Recording).where(Recording.call_id == call_id, Recording.status == "ready",
                                                      Recording.organization_id == tenant(request)))
        if not row or not row.storage_path or row.created_at < now() - timedelta(days=retention_days()):
            raise HTTPException(404, "Recording is unavailable.")
        path = LocalRecordingStorage().path(row.storage_path)
        if not path.is_file():
            raise HTTPException(404, "Recording file is missing.")
        return FileResponse(path, media_type=row.mime_type, filename=f"call-{call_id}.{path.suffix[1:]}",
                            content_disposition_type="attachment" if download else "inline",
                            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/{call_id}/recording", dependencies=[Depends(dashboard_required)])
async def playback(request: Request, call_id: UUID):
    return await media(request, call_id)


@router.get("/{call_id}/recording/download", dependencies=[Depends(admin_required)])
async def download(request: Request, call_id: UUID):
    return await media(request, call_id, True)


async def delete_recording(call, row):
    if row.storage_path:
        await asyncio.to_thread(LocalRecordingStorage().delete, row.storage_path)
    row.storage_path = None
    row.status = call.recording_status = "deleted"
    row.size_bytes = 0
    call.recording_token_hash = None


@router.delete("/{call_id}/recording", dependencies=[Depends(admin_required)])
async def remove(request: Request, call_id: UUID):
    check_origin(request)
    async with sessions(request).begin() as db:
        call = await db.scalar(select(Call).where(Call.id == call_id, Call.organization_id == tenant(request))
                               .with_for_update())
        row = await db.scalar(select(Recording).where(Recording.call_id == call_id))
        if call is None or row is None:
            raise HTTPException(404, "No recording for this call.")
        await delete_recording(call, row)
    return {"status": "deleted"}
