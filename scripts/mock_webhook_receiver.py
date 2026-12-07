"""Local mock webhook receiver for end-to-end testing of CallPilot integrations (standard library only).

It listens on loopback, verifies each request's HMAC signature and timestamp, de-duplicates by Idempotency-Key,
and prints what it received. Use --fail-first N to answer the first N deliveries with HTTP 503 to exercise
retries. It never forwards data anywhere.

    CALLPILOT_SIGNING_SECRET=<signing secret shown once in the dashboard> \
      .venv/bin/python scripts/mock_webhook_receiver.py --port 8787 --fail-first 1

Then create an integration in the dashboard with URL http://127.0.0.1:8787/hooks/callpilot.
"""
import argparse
import hashlib
import hmac
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOLERANCE = 300


def verify(secret: str, timestamp: str, body: bytes, signature: str) -> str | None:
    try:
        stamp = int(timestamp)
    except (TypeError, ValueError):
        return "invalid timestamp"
    if abs(time.time() - stamp) > TOLERANCE:
        return "stale timestamp"
    expected = "v1=" + hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    return None if hmac.compare_digest(expected, signature or "") else "invalid signature"


class Receiver:
    def __init__(self, secret: str, fail_first: int = 0):
        self.secret = secret
        self.remaining_failures = fail_first
        self.seen: set[str] = set()
        self.received: list[dict] = []
        self.lock = threading.Lock()

    def handler(self):
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1_000_000))
                problem = verify(receiver.secret, self.headers.get("X-CallPilot-Timestamp"), body,
                                 self.headers.get("X-CallPilot-Signature"))
                if problem:
                    return self.reply(401, {"error": problem})
                key = self.headers.get("Idempotency-Key", "")
                with receiver.lock:
                    if receiver.remaining_failures > 0:
                        receiver.remaining_failures -= 1
                        return self.reply(503, {"error": "simulated outage"})
                    duplicate = key in receiver.seen
                    receiver.seen.add(key)
                    if not duplicate:
                        receiver.received.append({"key": key, "event": self.headers.get("X-CallPilot-Event"),
                                                  "attempt": self.headers.get("X-CallPilot-Attempt"),
                                                  "body": json.loads(body or b"{}")})
                print(f"{'duplicate' if duplicate else 'received'} {self.headers.get('X-CallPilot-Event')} key={key}",
                      file=sys.stderr, flush=True)
                self.reply(200, {"status": "duplicate" if duplicate else "ok"})

            def reply(self, status, payload):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                return

        return Handler

    def serve(self, port: int) -> ThreadingHTTPServer:
        return ThreadingHTTPServer(("127.0.0.1", port), self.handler())


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--fail-first", type=int, default=0)
    args = parser.parse_args()
    secret = os.getenv("CALLPILOT_SIGNING_SECRET")
    if not secret:
        raise SystemExit("Set CALLPILOT_SIGNING_SECRET to the integration's signing secret.")
    server = Receiver(secret, args.fail_first).serve(args.port)
    print(f"Mock receiver listening on http://127.0.0.1:{args.port}/ (loopback only)", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
