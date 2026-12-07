import asyncio
import hmac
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
from .security import check_origin, dashboard_required, digest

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

    OWNER = ".callpilot-owner"

    def may_sweep(self, identity: str, referenced: set[str]) -> bool:
        """Only the database that owns this directory may delete unreferenced files in it.

        A worker pointed at another database (for example a test database sharing the default RECORDING_DIR)
        would otherwise see every real recording as an orphan. The first sweep claims the directory only if
        every file in it is referenced by its own database; a directory with unknown files is never claimed.
        """
        marker = self.root / self.OWNER
        try:
            return marker.read_text().strip() == identity
        except FileNotFoundError:
            pass
        files = [path for path in self.root.iterdir() if path.is_file() and path.name != self.OWNER]
        if any(path.name not in referenced for path in files):
            return False
        descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(identity + "\n")
        return True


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
        await asyncio.to_thread(store.write, key, data)
        row.storage_path, row.mime_type = key, mime
        row.duration_seconds, row.size_bytes = x_recording_duration, len(data)
        row.status = call.recording_status = "ready"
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
        row = await db.scalar(select(Recording).where(Recording.call_id == call_id, Recording.status == "ready"))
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


@router.get("/{call_id}/recording/download", dependencies=[Depends(dashboard_required)])
async def download(request: Request, call_id: UUID):
    return await media(request, call_id, True)


async def delete_recording(call, row):
    if row.storage_path:
        await asyncio.to_thread(LocalRecordingStorage().delete, row.storage_path)
    row.storage_path = None
    row.status = call.recording_status = "deleted"
    row.size_bytes = 0
    call.recording_token_hash = None


@router.delete("/{call_id}/recording", dependencies=[Depends(dashboard_required)])
async def remove(request: Request, call_id: UUID):
    check_origin(request)
    async with sessions(request).begin() as db:
        call = await db.get(Call, call_id, with_for_update=True)
        row = await db.scalar(select(Recording).where(Recording.call_id == call_id))
        if call is None or row is None:
            raise HTTPException(404, "No recording for this call.")
        await delete_recording(call, row)
    return {"status": "deleted"}
