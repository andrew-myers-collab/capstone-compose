"""Flaky synthetic receiver: POST /events logs each attempt, GET /healthz answers ok."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FLAKY_KEYS = frozenset({"CAP-0003", "CAP-0007", "CAP-0011"})
BAD_SKU = "DEMO-BAD-SKU"


def find_event(body):
    """Return the dict that holds "sku", also when the relay wraps the event."""
    if isinstance(body, dict):
        if "sku" in body:
            return body
        for value in body.values():
            found = find_event(value)
            if found is not None:
                return found
    return None


def decide_status(key, attempt, body, flaky=FLAKY_KEYS):
    """503 on attempt 1 for flaky keys, 422 for the bad sku, else 200."""
    event = find_event(body) or {}
    if event.get("sku") == BAD_SKU:
        return 422
    if key in flaky and attempt == 1:
        return 503
    return 200


def make_handler(log_path, flaky=FLAKY_KEYS):
    """Build a handler class with its own attempt counter and log file."""
    attempts = {}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, payload):
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/healthz":
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/events":
                self._send(404, {"error": "not found"})
                return
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                body = json.loads(raw or b"null")
            except ValueError:
                body = raw.decode("utf-8", "replace")
            key = self.headers.get("Idempotency-Key", "")
            with lock:
                attempts[key] = attempts.get(key, 0) + 1
                attempt = attempts[key]
                status = decide_status(key, attempt, body, flaky)
                line = {"key": key, "attempt": attempt, "status": status, "body": body}
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(line) + "\n")
            self._send(status, {"status": status, "attempt": attempt})

        def log_message(self, *args):
            pass

    return Handler


def main():
    out_dir = os.environ.get("OUT_DIR", "/out")
    os.makedirs(out_dir, exist_ok=True)
    log_path = os.path.join(out_dir, "received.jsonl")
    open(log_path, "w").close()  # start each run with an empty log
    server = ThreadingHTTPServer(("0.0.0.0", 9001), make_handler(log_path))
    print("receiver: listening on :9001", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
