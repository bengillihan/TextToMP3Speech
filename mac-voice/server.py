"""Local voice service: POST /v1/audio/speech (OpenAI-shaped) -> MP3.

Listens on 127.0.0.1 only. One worker thread owns the model and makes one piece
at a time; other requests wait their turn. Requires a bearer key held in the
macOS Keychain. Never logs or keeps the text, the audio or the key.
"""
import hmac
import json
import logging
import queue
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"          # never configurable: the tunnel connects to this address
DEFAULT_PORT = 8770
MAX_CHARS = 4000
MAX_BODY = 64 * 1024
MAX_WAITING = 8             # requests allowed to wait for the worker
QUEUE_WAIT_SECONDS = 85     # a caller gives up at 90s, so don't start work it has abandoned
KEYCHAIN_SERVICE = "mac-voice-key"

log = logging.getLogger("mac-voice")


class Worker(threading.Thread):
    """Owns the engine. load() and every synthesize() run on this one thread."""

    def __init__(self, engine):
        super().__init__(daemon=True, name="voice-worker")
        self.engine, self.jobs = engine, queue.Queue(maxsize=MAX_WAITING)
        self.ready, self.failed = threading.Event(), None

    def run(self):
        try:
            self.engine.load()
        except Exception as exc:                      # report, but keep the port closed to speech
            self.failed = type(exc).__name__
            log.error("model failed to load: %s", self.failed)
            self.ready.set()
            return
        self.ready.set()
        while True:
            job = self.jobs.get()
            if time.monotonic() - job["queued"] > QUEUE_WAIT_SECONDS:
                job["error"] = "timed out waiting for the voice"
            else:
                try:
                    job["mp3"], job["stats"] = self.engine.synthesize(job["text"])
                except Exception as exc:
                    job["error"] = "synthesis failed"
                    log.error("synthesis failed: %s", type(exc).__name__)
            job.pop("text", None)                      # keep no copy of the text
            job["done"].set()

    def submit(self, text):
        job = {"text": text, "queued": time.monotonic(), "done": threading.Event()}
        self.jobs.put_nowait(job)                      # raises queue.Full when too many wait
        return job


def make_handler(worker, key):
    key_bytes = key.encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "mac-voice"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):             # method/path/status only, never bodies or headers
            pass

        def _send(self, status, body=b"", ctype="application/json", extra=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status, payload):
            self._send(status, json.dumps(payload).encode())

        def _error(self, status, message):
            self._json(status, {"error": {"message": message}})

        def do_GET(self):
            if self.path != "/health":
                return self._error(404, "not found")
            ok = worker.ready.is_set() and not worker.failed
            self._json(200 if ok else 503, {"status": "ok" if ok else "starting" if not worker.ready.is_set() else "failed"})

        def do_POST(self):
            started = time.monotonic()
            status = self._speech()
            log.info("POST %s -> %s in %.1fs", self.path, status, time.monotonic() - started)

        def _speech(self):
            if self.path != "/v1/audio/speech":
                self._error(404, "not found"); return 404
            supplied = self.headers.get("Authorization", "")
            if not (supplied.startswith("Bearer ") and hmac.compare_digest(supplied[7:].encode(), key_bytes)):
                self._error(401, "invalid or missing key"); return 401
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self._error(411, "Content-Length required"); return 411
            if length <= 0 or length > MAX_BODY:
                self._error(413, "request body too large"); return 413
            try:
                body = json.loads(self.rfile.read(length))
                text, voice = body["input"], body["voice"]
            except (ValueError, KeyError, TypeError):
                self._error(400, "expected JSON with model, voice and input"); return 400
            if voice != "michael":
                self._error(400, "only the voice 'michael' is available"); return 400
            if body.get("response_format", "mp3") != "mp3":
                self._error(400, "only mp3 is available"); return 400
            if not isinstance(text, str) or not text.strip():
                self._error(400, "input must be non-empty text"); return 400
            if len(text) > MAX_CHARS:
                self._error(400, f"input is longer than {MAX_CHARS} characters"); return 400
            if not worker.ready.is_set() or worker.failed:
                self._error(503, "the voice is not ready"); return 503
            try:
                job = worker.submit(text)
            except queue.Full:
                self._error(503, "the voice is busy"); return 503
            job["done"].wait()
            if "error" in job:
                self._error(500, job["error"]); return 500
            self._send(200, job["mp3"], "audio/mpeg",
                       {"X-Render-Seconds": str(job["stats"]["render_seconds"]),
                        "X-Audio-Seconds": str(job["stats"]["audio_seconds"])})
            return 200

    return Handler


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # A caller hanging up mid-request is normal; never print request contents.
        log.info("connection ended early (%s)", type(sys.exc_info()[1]).__name__)


def build_server(engine, key, port=DEFAULT_PORT):
    worker = Worker(engine)
    worker.start()
    httpd = QuietServer((HOST, port), make_handler(worker, key))
    httpd.daemon_threads = True
    return httpd, worker


def read_key():
    """The bearer key lives only in the macOS Keychain."""
    out = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                         capture_output=True, text=True)
    key = out.stdout.strip()
    if out.returncode != 0 or len(key) < 32:
        sys.exit(f"No usable key in the Keychain (service '{KEYCHAIN_SERVICE}'). See mac-voice/README.md.")
    return key


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    from engine import KokoroEngine
    import os
    httpd, worker = build_server(KokoroEngine(), read_key(), int(os.environ.get("MAC_VOICE_PORT", DEFAULT_PORT)))
    log.info("listening on %s:%s (model loading)", *httpd.server_address)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
