"""Encryption at rest for integration secrets (AES-256-GCM, with keys kept apart from the ciphertext).

Design
------
* Ciphertext lives in the secret store file (default ``.callpilot/integration-secrets.json``, mode 0600).
  Each value is sealed separately with AES-256-GCM, using a fresh 96-bit nonce. The value is bound by
  associated data to its integration id and field name, so a value cannot be copied to another integration
  or field.
* Keys never live beside the ciphertext. They come from the ``CALLPILOT_SECRETS_KEY`` environment variable
  (base64url, 32 bytes: the way a secret manager or launchd would inject them), or from a key ring file
  outside the project directory. That file defaults to ``~/.config/callpilot/secrets.key``, and its location
  can be overridden with ``CALLPILOT_SECRETS_KEY_FILE``. A key ring file that is readable by the group or by
  others is refused.
* Every record names the key that sealed it (``kid``). ``rotate-key`` adds a new active key and re-encrypts
  every record with it. Old keys are kept only for as long as ``prune`` leaves them.
* The store fails closed. If encrypted records exist but their key is missing, reads raise ``KeyUnavailable``
  and no new key is ever generated over them. A key is generated automatically only when the store holds no
  encrypted data yet.
* Database rows and API responses only ever contain hints such as ``…abcd``. Nothing here logs secret values.

Commands (they print counts and key ids only, never secrets):
    .venv/bin/python -m backend.app.secretbox status | migrate | rotate-key | prune
"""
import base64
import fcntl
import hashlib
import json
import os
import secrets
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import ROOT

FORMAT = "callpilot-secrets/v1"
OWNER_ONLY = stat.S_IRUSR | stat.S_IWUSR


class KeyUnavailable(RuntimeError):
    """Encrypted secrets exist but the key needed to read them is not available."""


class SecretCorrupted(RuntimeError):
    """A sealed value failed authentication (tampered, swapped between records, or the wrong key)."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _kid(key: bytes) -> str:
    return "k-" + hashlib.sha256(b"callpilot-kid:" + key).hexdigest()[:12]


def _write_private(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, OWNER_ONLY)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(data, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    os.chmod(path, OWNER_ONLY)


def default_key_file() -> Path:
    configured = os.getenv("CALLPILOT_SECRETS_KEY_FILE")
    if configured:
        return Path(configured).expanduser()
    base = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "callpilot" / "secrets.key"


class KeyRing:
    def __init__(self, keys: dict[str, bytes], active: str, path: Path | None = None):
        if active not in keys or any(len(key) != 32 for key in keys.values()):
            raise KeyUnavailable("The secrets key ring is invalid.")
        self.keys, self.active, self.path = keys, active, path

    @classmethod
    def load(cls, path: Path | None = None, *, create: bool = False) -> "KeyRing":
        """Load from CALLPILOT_SECRETS_KEY, or from the key ring file (created only if create=True)."""
        injected = os.getenv("CALLPILOT_SECRETS_KEY")
        if injected and path is None:
            try:
                key = _unb64(injected.strip())
            except ValueError:
                raise KeyUnavailable("CALLPILOT_SECRETS_KEY is not valid base64url.") from None
            if len(key) != 32:
                raise KeyUnavailable("CALLPILOT_SECRETS_KEY must encode exactly 32 bytes.")
            return cls({_kid(key): key}, _kid(key))
        path = Path(path or default_key_file())
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            if not create:
                raise KeyUnavailable("No secrets key is configured.") from None
            return cls.generate(path)
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise KeyUnavailable("The secrets key file must be readable by its owner only (chmod 600).")
        try:
            data = json.loads(path.read_text())
            keys = {kid: _unb64(value) for kid, value in data["keys"].items()}
            return cls(keys, data["active"], path)
        except (ValueError, KeyError, TypeError):
            raise KeyUnavailable("The secrets key file is unreadable.") from None

    @classmethod
    def generate(cls, path: Path) -> "KeyRing":
        key = AESGCM.generate_key(bit_length=256)
        ring = cls({_kid(key): key}, _kid(key), path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:  # O_EXCL: never overwrite a key ring another process just created
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, OWNER_ONLY)
        except FileExistsError:
            return cls.load(path)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(ring.dump(), handle)
        return ring

    def dump(self) -> dict:
        return {"format": "callpilot-keyring/v1", "active": self.active,
                "keys": {kid: _b64(key) for kid, key in self.keys.items()}}

    def save(self):
        if self.path is None:
            raise KeyUnavailable("Keys injected through the environment are rotated by whoever injects them.")
        _write_private(self.path, self.dump())

    def add(self) -> str:
        key = AESGCM.generate_key(bit_length=256)
        self.keys[_kid(key)] = key
        self.active = _kid(key)
        return self.active

    @staticmethod
    def context(record_id: str, field: str) -> bytes:
        return f"callpilot:integration:{record_id}:{field}".encode()

    def seal(self, record_id: str, field: str, value: str) -> dict:
        nonce = secrets.token_bytes(12)
        sealed = AESGCM(self.keys[self.active]).encrypt(nonce, value.encode(), self.context(record_id, field))
        return {"kid": self.active, "n": _b64(nonce), "c": _b64(sealed)}

    def open(self, record_id: str, field: str, envelope: dict) -> str:
        key = self.keys.get(envelope.get("kid"))
        if key is None:
            raise KeyUnavailable("The key that sealed a stored secret is not available.")
        try:
            return AESGCM(key).decrypt(_unb64(envelope["n"]), _unb64(envelope["c"]),
                                       self.context(record_id, field)).decode()
        except (InvalidTag, KeyError, ValueError):
            raise SecretCorrupted("A stored secret failed authentication.") from None


class SecretStore:
    """Per-integration secrets in a single file. Every value is sealed, and legacy plaintext is sealed on write."""

    def __init__(self, path: Path | None = None, keyring: KeyRing | None = None, key_file: Path | None = None):
        self.path = Path(path or os.getenv("CALLPILOT_SECRET_FILE") or ROOT.parent / ".callpilot" / "integration-secrets.json")
        self._keyring, self._key_file = keyring, key_file

    def _ring(self, data: dict) -> KeyRing:
        if self._keyring is None:
            # A key may be created only for a store that holds no encrypted data yet.
            self._keyring = KeyRing.load(self._key_file, create=not self._has_sealed(data))
        return self._keyring

    @staticmethod
    def _has_sealed(data: dict) -> bool:
        return any(isinstance(v, dict) for record in data.get("records", {}).values() for v in record.values())

    def _read(self) -> dict:
        try:
            raw = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {"format": FORMAT, "records": {}}
        if raw.get("format") == FORMAT:
            return raw
        return {"format": FORMAT, "records": raw}  # legacy layout: {id: {field: plaintext}}

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(self.path.with_name(self.path.name + ".lock"), os.O_RDWR | os.O_CREAT, OWNER_ONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def _open_record(self, data: dict, record_id: str) -> dict:
        record = data["records"].get(record_id, {})
        ring = self._ring(data) if any(isinstance(v, dict) for v in record.values()) else None
        return {field: ring.open(record_id, field, value) if isinstance(value, dict) else value
                for field, value in record.items()}

    def _seal_record(self, data: dict, record_id: str, values: dict) -> dict:
        ring = self._ring(data)
        return {field: ring.seal(record_id, field, value) for field, value in values.items()}

    def get(self, integration_id) -> dict:
        return self._open_record(self._read(), str(integration_id))

    def put(self, integration_id, **values):
        record_id = str(integration_id)
        with self._locked():
            data = self._read()
            record = self._open_record(data, record_id)
            record.update({key: value for key, value in values.items() if value})
            for key in [key for key, value in values.items() if value == ""]:
                record.pop(key, None)
            data["records"][record_id] = self._seal_record(data, record_id, record)
            _write_private(self.path, data)

    def delete(self, integration_id):
        with self._locked():
            data = self._read()
            if data["records"].pop(str(integration_id), None) is not None:
                _write_private(self.path, data)

    def status(self) -> dict:
        data = self._read()
        values = [v for record in data["records"].values() for v in record.values()]
        return {"records": len(data["records"]), "sealed": sum(isinstance(v, dict) for v in values),
                "plaintext": sum(not isinstance(v, dict) for v in values),
                "key_ids": sorted({v["kid"] for v in values if isinstance(v, dict)})}

    def reseal(self) -> int:
        """Re-encrypt every value with the active key (this also migrates legacy plaintext). Returns the count."""
        with self._locked():
            data = self._read()
            opened = {record_id: self._open_record(data, record_id) for record_id in data["records"]}
            data["records"] = {record_id: self._seal_record(data, record_id, record) for record_id, record in opened.items()}
            _write_private(self.path, data)
            return sum(len(record) for record in opened.values())


def main(argv: list[str]) -> int:
    command = argv[0] if argv else "status"
    store = SecretStore()
    if command == "status":
        print(json.dumps(store.status()))
    elif command == "migrate":
        print(f"sealed {store.reseal()} value(s) with the active key")
    elif command == "rotate-key":
        ring = KeyRing.load(create=False)
        store._keyring = ring
        ring.add()
        ring.save()  # keep both keys until every record is re-sealed
        print(f"active key {ring.active}; re-sealed {store.reseal()} value(s). Run 'prune' to drop old keys.")
    elif command == "prune":
        ring = KeyRing.load(create=False)
        in_use = set(store.status()["key_ids"]) | {ring.active}
        dropped = [kid for kid in ring.keys if kid not in in_use]
        for kid in dropped:
            del ring.keys[kid]
        ring.save()
        print(f"dropped {len(dropped)} unused key(s)")
    else:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
