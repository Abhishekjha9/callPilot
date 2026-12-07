"""Administrative recording operations. Each one is a dry run unless --apply is passed.

    .venv/bin/python -m backend.app.recording_admin mark-unavailable --reason "..." CALL_ID [CALL_ID ...] [--apply]
    .venv/bin/python -m backend.app.recording_admin finalize-webm [--apply]

mark-unavailable records that a recording's audio file is permanently lost. Only recordings that are still
"ready" and whose file is verifiably missing qualify. The call, recording row, transcripts, summary and analytics
are all kept. Only the status, reason and time change. It never touches files and prints call ids only.
"""
import argparse
import asyncio
import json
import os
import sys
from uuid import UUID

from sqlalchemy import select

from .database import now, open_database
from .models import Call, Recording
from .recordings import LocalRecordingStorage


async def mark_unavailable(factory, call_ids: list[UUID], reason: str, apply: bool) -> dict:
    store = LocalRecordingStorage()
    result = {"applied": apply, "marked": [], "skipped": {}}
    async with factory() as db:
        async with db.begin():
            rows = (await db.execute(select(Call, Recording).join(Recording, Recording.call_id == Call.id)
                                     .where(Call.id.in_(call_ids)).with_for_update())).all()
            found = {call.id for call, _ in rows}
            for missing in set(call_ids) - found:
                result["skipped"][str(missing)] = "no recording row"
            for call, recording in rows:
                if recording.status != "ready":
                    result["skipped"][str(call.id)] = f"status is {recording.status}"
                    continue
                if recording.storage_path and store.path(recording.storage_path).exists():
                    result["skipped"][str(call.id)] = "file is present"
                    continue
                result["marked"].append(str(call.id))
                if apply:
                    recording.status = call.recording_status = "unavailable"
                    recording.unavailable_reason, recording.unavailable_at = reason, now()
            if not apply:
                await db.rollback()
    return result


async def finalize_existing(factory, apply: bool) -> dict:
    from .recordings import finalize_webm
    from .storage_guard import claim

    store = LocalRecordingStorage()
    result = {"applied": apply, "fixed": [], "already_seekable": [], "skipped": {}}
    async with factory() as db:
        async with db.begin():
            rows = (await db.execute(select(Recording.id, Recording.call_id, Recording.storage_path).where(
                Recording.status == "ready", Recording.mime_type == "audio/webm"))).all()
            referenced = set(await db.scalars(select(Recording.storage_path).where(Recording.storage_path.is_not(None))))
            owned, reason = await claim(db, store, referenced, dry_run=not apply)
            if not apply:
                await db.rollback()
    if not owned:
        return result | {"refused": reason}
    for recording_id, call_id, storage_path in rows:
        path = store.path(storage_path)
        if not path.is_file():
            result["skipped"][str(call_id)] = "file missing"
            continue
        original = path.read_bytes()
        if b"\x1cS\xbbk" in original:  # Cues element present
            result["already_seekable"].append(str(call_id))
            continue
        fixed, duration = await asyncio.to_thread(finalize_webm, original)
        if duration is None:
            result["skipped"][str(call_id)] = "remux failed; original kept"
            continue
        result["fixed"].append(str(call_id))
        if apply:
            keep = store.root / ".originals"
            keep.mkdir(mode=0o700, exist_ok=True)
            backup = keep / path.name
            if not backup.exists():
                backup.write_bytes(original)
                os.chmod(backup, 0o600)
            await asyncio.to_thread(store.write, path.name, fixed)  # atomic replace
            async with factory.begin() as db:
                row = await db.get(Recording, recording_id)
                row.size_bytes, row.duration_seconds = len(fixed), round(duration)
    return result


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    mark = sub.add_parser("mark-unavailable")
    mark.add_argument("call_ids", nargs="+", type=UUID)
    mark.add_argument("--reason", required=True)
    mark.add_argument("--apply", action="store_true")
    finalize = sub.add_parser("finalize-webm")
    finalize.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    async def run():
        engine, factory = open_database()
        try:
            if args.command == "finalize-webm":
                return await finalize_existing(factory, args.apply)
            return await mark_unavailable(factory, args.call_ids, args.reason.strip()[:500], args.apply)
        finally:
            await engine.dispose()
    print(json.dumps(asyncio.run(run()), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
