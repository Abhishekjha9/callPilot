"""Keep production and test storage apart, and make recording cleanup safe.

Layers of protection, each sufficient on its own to stop a test worker from removing production recordings:

1. Startup validation (``enforce_environment``). The backend and worker refuse to start when a test database
   (name ending ``_test``, or ``CALLPILOT_ENV=test``) is combined with the production recording directory or
   the production secret files, or when it relies on their defaults. Any storage directory that a different
   kind of database has claimed is refused too.
2. Two-sided ownership. Cleanup needs a claim row in this database (``storage_claims``) and a marker file in
   the directory that holds the same random token. A marker file alone is never enough.
3. Conservative defaults. Retention deletion is off in test environments unless ``RECORDING_RETENTION_ENABLED=1``
   is set.
4. Orphaned files are moved aside, never unlinked. Files that no row references are moved into
   ``.orphaned/`` and purged only after ``ORPHAN_GRACE_DAYS``, by the owning database.
5. Dry run. Setting ``RECORDING_CLEANUP_DRY_RUN=1``, or running
   ``python -m backend.app.storage_guard dry-run``, reports what would happen and changes nothing.
"""
import asyncio
import json
import logging
import os
import secrets
import sys
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import and_, or_, select, text
from sqlalchemy.exc import DBAPIError

from .config import ROOT
from .database import now
from .models import Call, Recording, StorageClaim
from .recordings import LocalRecordingStorage, delete_recording, retention_days

log = logging.getLogger("callpilot.storage")
DATA = (ROOT.parent / ".callpilot").resolve()
PRODUCTION_RECORDINGS = DATA / "recordings"
PRODUCTION_SECRET_FILE = DATA / "integration-secrets.json"
MARKER = ".callpilot-owner"
ORPHANS = ".orphaned"
ORPHAN_AGE = timedelta(hours=1)
ORPHAN_GRACE_DAYS = 14


def production_key_file() -> Path:
    """The key file used when CALLPILOT_SECRETS_KEY_FILE is not set (the production default)."""
    return (Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "callpilot" / "secrets.key").resolve()


class UnsafeEnvironment(RuntimeError):
    """The database and storage settings could mix production and test data."""


def database_name(url: str | None = None) -> str:
    url = url if url is not None else os.getenv("DATABASE_URL", "")
    return urlsplit(url.replace("+asyncpg", "")).path.lstrip("/")


def is_test_environment(url: str | None = None) -> bool:
    return database_name(url).endswith("_test") or os.getenv("CALLPILOT_ENV", "").lower() == "test"


def _overlaps(first: Path, second: Path) -> bool:
    first, second = first.resolve(), second.resolve()
    return first == second or first in second.parents or second in first.parents


def read_marker(root: Path) -> dict | None:
    try:
        raw = (root / MARKER).read_text().strip()
    except FileNotFoundError:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {"legacy": raw}
    except ValueError:
        return {"legacy": raw}  # Phase 4 hardening marker: "<system identifier>:<database name>"


def _marker_database(marker: dict | None) -> str | None:
    if not marker:
        return None
    return marker.get("database") or marker.get("legacy")


def environment_problems(url: str | None = None) -> list[str]:
    """Every reason the current settings are unsafe (an empty list means safe). Pure checks; no side effects."""
    problems = []
    test = is_test_environment(url)
    name = database_name(url)
    if not name.endswith("_test") and os.getenv("CALLPILOT_ENV", "").lower() == "test":
        problems.append("CALLPILOT_ENV=test is set but the database name does not end with _test.")
    recordings = LocalRecordingStorage().root
    owner = _marker_database(read_marker(recordings)) if recordings.is_dir() else None
    if test:
        if not os.getenv("RECORDING_DIR"):
            problems.append("A test database needs an explicit RECORDING_DIR (the default is the production directory).")
        elif _overlaps(recordings, PRODUCTION_RECORDINGS):
            problems.append("RECORDING_DIR for a test database overlaps the production recording directory.")
        if owner and not owner.endswith("_test"):
            problems.append("RECORDING_DIR is claimed by a non-test database.")
        mail = os.getenv("CALLPILOT_MAIL_DIR")
        if not mail:
            problems.append("A test database needs an explicit CALLPILOT_MAIL_DIR (the default is the production outbox).")
        elif _overlaps(Path(mail), DATA / "mail"):
            problems.append("CALLPILOT_MAIL_DIR for a test database overlaps the production mail outbox.")
        secret_file = os.getenv("CALLPILOT_SECRET_FILE")
        if not secret_file:
            problems.append("A test database needs an explicit CALLPILOT_SECRET_FILE.")
        elif Path(secret_file).resolve() == PRODUCTION_SECRET_FILE:
            problems.append("CALLPILOT_SECRET_FILE for a test database is the production secret file.")
        if not os.getenv("CALLPILOT_SECRETS_KEY"):
            key_file = os.getenv("CALLPILOT_SECRETS_KEY_FILE")
            if not key_file:
                problems.append("A test database needs an explicit CALLPILOT_SECRETS_KEY_FILE.")
            elif Path(key_file).expanduser().resolve() == production_key_file():
                problems.append("CALLPILOT_SECRETS_KEY_FILE for a test database is the production key file.")
    elif owner and owner.endswith("_test"):
        problems.append("The recording directory is claimed by a test database.")
    return problems


def enforce_environment(url: str | None = None):
    problems = environment_problems(url)
    if problems:
        raise UnsafeEnvironment("Unsafe storage configuration: " + " ".join(problems))


def retention_enabled(url: str | None = None) -> bool:
    flag = os.getenv("RECORDING_RETENTION_ENABLED")
    if flag is not None:
        return flag.strip().lower() in {"1", "true", "yes"}
    return not is_test_environment(url)


def dry_run_default() -> bool:
    return os.getenv("RECORDING_CLEANUP_DRY_RUN", "").strip().lower() in {"1", "true", "yes"}


async def database_identity(db) -> str:
    """Stable identity of the connected database: cluster system identifier (when readable) plus database name."""
    name = await db.scalar(text("SELECT current_database()"))
    try:
        async with db.begin_nested():
            system = await db.scalar(text("SELECT system_identifier::text FROM pg_control_system()"))
    except DBAPIError:
        system = await db.scalar(text("SELECT inet_server_port()::text"))
    return f"{system}:{name}"


def _write_marker(root: Path, payload: dict, replace: bool):
    path = root / MARKER
    data = json.dumps(payload) + "\n"
    if replace:  # only ever replaces our own legacy marker, atomically
        staged = root / (MARKER + ".tmp")
        staged.write_text(data)
        os.chmod(staged, 0o600)
        staged.replace(path)
        return
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(data)


async def claim(db, store: LocalRecordingStorage, referenced: set[str], *, dry_run: bool = False) -> tuple[bool, str]:
    """Return (owned, reason). Creates or upgrades a claim only when it is provably this database's directory."""
    root = store.root
    identity = await database_identity(db)
    marker = read_marker(root)
    row = await db.get(StorageClaim, "recordings")
    if row is not None:
        if row.root != str(root):
            return False, "this database already owns a different recording directory"
        if marker is None:
            return False, "this database claimed the directory but its marker is missing"
        if marker.get("token") != row.token or row.root != str(root):
            return False, "the directory marker does not match this database's claim"
        return True, "owned"
    if marker is not None and marker.get("legacy") != identity:
        return False, "the directory is claimed by another database"
    if marker is None:
        unknown = [p.name for p in root.iterdir() if p.is_file() and p.name not in referenced and p.name != MARKER]
        if unknown:
            return False, f"the directory holds {len(unknown)} file(s) this database does not reference"
    if dry_run:
        return True, "would claim"
    token = secrets.token_hex(32)
    db.add(StorageClaim(kind="recordings", root=str(root), token=token, database_identity=identity))
    await db.flush()
    _write_marker(root, {"kind": "recordings", "database": identity, "token": token,
                         "test": is_test_environment()}, replace=marker is not None)
    return True, "claimed"


@dataclass
class Report:
    dry_run: bool
    retention_enabled: bool
    incomplete: list[str] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    orphans: list[str] = field(default_factory=list)
    purged: list[str] = field(default_factory=list)
    sweep: str = "not requested"

    def as_dict(self):
        return self.__dict__.copy()


async def maintain_recordings(factory, sweep=False, dry_run=None) -> Report:
    dry_run = dry_run_default() if dry_run is None else dry_run
    report = Report(dry_run=dry_run, retention_enabled=retention_enabled())
    deadline = now() - timedelta(days=retention_days())
    conditions = [and_(Recording.status == "pending", Call.ended_at < now() - timedelta(minutes=5))]
    if report.retention_enabled:
        conditions.append(and_(Recording.status.not_in(("deleted", "unavailable")), Recording.created_at < deadline))
    async with factory() as db:
        async with db.begin():
            query = select(Call, Recording).join(Recording, Recording.call_id == Call.id).where(or_(*conditions))
            if not dry_run:
                query = query.with_for_update(of=Call, skip_locked=True)
            for call, recording in (await db.execute(query)).all():
                expired = report.retention_enabled and recording.created_at < deadline
                (report.expired if expired else report.incomplete).append(str(call.id))
                if dry_run:
                    continue
                if expired:
                    await delete_recording(call, recording)
                else:
                    call.recording_status = recording.status = "incomplete"
            if dry_run:
                await db.rollback()
    store = LocalRecordingStorage()
    if not sweep:
        return report
    if not store.root.is_dir():
        report.sweep = "no directory"
        return report
    async with factory() as db:
        async with db.begin():
            referenced = set(await db.scalars(select(Recording.storage_path).where(Recording.storage_path.is_not(None))))
            owned, reason = await claim(db, store, referenced, dry_run=dry_run)
            if dry_run:
                await db.rollback()
    report.sweep = reason
    if not owned:
        log.warning("Skipping the recording orphan sweep for %s: %s.", store.root, reason)
        return report
    cutoff = (now() - ORPHAN_AGE).timestamp()
    aside = store.root / ORPHANS
    for path in store.root.iterdir():
        if path.is_file() and path.name not in referenced and path.name not in {MARKER, MARKER + ".tmp"} \
                and path.stat().st_mtime < cutoff:
            report.orphans.append(path.name)
            if not dry_run:
                aside.mkdir(mode=0o700, exist_ok=True)
                target = aside / path.name
                if target.exists():
                    target = aside / f"{path.name}.{secrets.token_hex(4)}"
                await asyncio.to_thread(path.rename, target)  # moved aside, never unlinked
    if aside.is_dir():
        grace = (now() - timedelta(days=ORPHAN_GRACE_DAYS)).timestamp()
        for path in aside.iterdir():
            if path.is_file() and path.stat().st_mtime < grace:
                report.purged.append(path.name)
                if not dry_run:
                    await asyncio.to_thread(path.unlink)
    return report


def main(argv: list[str]) -> int:
    """Commands: check (validate settings and claim) | dry-run (report what cleanup would do)."""
    from .database import open_database

    command = argv[0] if argv else "check"
    problems = environment_problems()
    print(json.dumps({"database": database_name(), "test_environment": is_test_environment(),
                      "recording_dir": str(LocalRecordingStorage().root), "problems": problems}))
    if command == "check":
        return 1 if problems else 0
    if command != "dry-run":
        print(main.__doc__, file=sys.stderr)
        return 2

    async def run():
        engine, factory = open_database()
        try:
            return await maintain_recordings(factory, sweep=True, dry_run=True)
        finally:
            await engine.dispose()
    print(json.dumps(asyncio.run(run()).as_dict()))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
