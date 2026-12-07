"""Encryption-at-rest tests for integration secrets (temporary directories and synthetic values only)."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from backend.app.secretbox import KeyRing, KeyUnavailable, SecretCorrupted, SecretStore, _b64, main

SYNTHETIC = "synthetic-" + "s" * 30


class SecretBoxTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store_file = self.root / "data" / "integration-secrets.json"
        self.key_file = self.root / "config" / "secrets.key"
        env = patch.dict(os.environ, {"CALLPILOT_SECRET_FILE": str(self.store_file),
                                      "CALLPILOT_SECRETS_KEY_FILE": str(self.key_file)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CALLPILOT_SECRETS_KEY", None)

    def store(self):
        return SecretStore()

    def test_values_are_sealed_and_keys_live_apart(self):
        first, second = str(uuid4()), str(uuid4())
        self.store().put(first, signing=SYNTHETIC, auth="synthetic-bearer-value")
        self.store().put(second, signing=SYNTHETIC)
        at_rest = self.store_file.read_text()
        self.assertNotIn(SYNTHETIC, at_rest)
        self.assertNotIn("synthetic-bearer-value", at_rest)
        sealed = json.loads(at_rest)["records"]
        self.assertNotEqual(sealed[first]["signing"]["c"], sealed[second]["signing"]["c"])  # fresh nonce per value
        self.assertEqual(self.store().get(first), {"signing": SYNTHETIC, "auth": "synthetic-bearer-value"})
        for path in (self.store_file, self.key_file):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertNotEqual(self.store_file.parent, self.key_file.parent)
        self.store().put(first, auth="")  # an empty value removes a field
        self.assertEqual(self.store().get(first), {"signing": SYNTHETIC})
        self.store().delete(first)
        self.assertEqual(self.store().get(first), {})

    def test_tampering_and_swapping_are_detected(self):
        first, second = str(uuid4()), str(uuid4())
        self.store().put(first, signing=SYNTHETIC, inbound="synthetic-inbound-value")
        self.store().put(second, signing="synthetic-other-value")
        data = json.loads(self.store_file.read_text())
        original = json.dumps(data)

        data["records"][second]["signing"] = data["records"][first]["signing"]  # copy to another integration
        self.store_file.write_text(json.dumps(data))
        with self.assertRaises(SecretCorrupted):
            self.store().get(second)

        data = json.loads(original)
        data["records"][first]["inbound"] = data["records"][first]["signing"]  # copy to another field
        self.store_file.write_text(json.dumps(data))
        with self.assertRaises(SecretCorrupted):
            self.store().get(first)

        data = json.loads(original)
        cipher = data["records"][first]["signing"]["c"]
        data["records"][first]["signing"]["c"] = ("A" if cipher[0] != "A" else "B") + cipher[1:]
        self.store_file.write_text(json.dumps(data))
        with self.assertRaises(SecretCorrupted):
            self.store().get(first)

    def test_fails_closed_without_the_key(self):
        record = str(uuid4())
        self.store().put(record, signing=SYNTHETIC)
        self.key_file.rename(self.root / "moved.key")
        with self.assertRaises(KeyUnavailable):
            self.store().get(record)
        with self.assertRaises(KeyUnavailable):  # never generates a fresh key over existing ciphertext
            self.store().put(str(uuid4()), signing=SYNTHETIC)
        self.assertFalse(self.key_file.exists())

        (self.root / "moved.key").rename(self.key_file)
        os.chmod(self.key_file, 0o644)
        with self.assertRaises(KeyUnavailable):  # a key file others can read is refused
            self.store().get(record)
        os.chmod(self.key_file, 0o600)
        self.assertEqual(self.store().get(record)["signing"], SYNTHETIC)

        other = KeyRing.generate(self.root / "other.key")
        with self.assertRaises(KeyUnavailable):  # the wrong key ring
            SecretStore(keyring=other).get(record)

    def test_injected_key_rotation_and_legacy_migration(self):
        key = os.urandom(32)
        with patch.dict(os.environ, {"CALLPILOT_SECRETS_KEY": _b64(key)}):
            record = str(uuid4())
            self.store().put(record, signing=SYNTHETIC)
            self.assertFalse(self.key_file.exists())  # the environment key is used, and no key file is written
            self.assertEqual(self.store().get(record)["signing"], SYNTHETIC)
        with patch.dict(os.environ, {"CALLPILOT_SECRETS_KEY": _b64(b"short")}), self.assertRaises(KeyUnavailable):
            self.store().get(record)

        self.store_file.unlink()
        legacy = str(uuid4())
        self.store_file.write_text(json.dumps({legacy: {"signing": SYNTHETIC}}))  # Phase 4B plaintext layout
        self.assertEqual(self.store().get(legacy)["signing"], SYNTHETIC)
        self.assertEqual(self.store().status()["plaintext"], 1)
        with patch("builtins.print"):
            main(["migrate"])
        self.assertNotIn(SYNTHETIC, self.store_file.read_text())
        before = self.store().status()
        self.assertEqual((before["plaintext"], before["sealed"]), (0, 1))

        with patch("builtins.print"):
            main(["rotate-key"])
        after = self.store().status()
        self.assertNotEqual(after["key_ids"], before["key_ids"])
        self.assertEqual(len(json.loads(self.key_file.read_text())["keys"]), 2)
        with patch("builtins.print"):
            main(["prune"])
        self.assertEqual(list(json.loads(self.key_file.read_text())["keys"]), after["key_ids"])
        self.assertEqual(self.store().get(legacy)["signing"], SYNTHETIC)


if __name__ == "__main__":
    unittest.main()
