"""Server tests with a fake engine (no model, no Keychain). Run from this folder:
    python -m unittest test_server
"""
import http.client
import json
import threading
import time
import unittest

import server

KEY = "k" * 40


class FakeEngine:
    def __init__(self):
        self.loaded_on = self.calls = None
        self.threads, self.active, self.max_active, self.delay = set(), 0, 0, 0.0
        self.texts = []

    def load(self):
        self.loaded_on = threading.get_ident()

    def synthesize(self, text):
        self.threads.add(threading.get_ident())
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.texts.append(text)
        time.sleep(self.delay)
        self.active -= 1
        return b"ID3fake-mp3", {"render_seconds": 0.1, "audio_seconds": 1.0}


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.engine = FakeEngine()
        self.httpd, self.worker = server.build_server(self.engine, KEY, port=0)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.worker.ready.wait(5)

    def tearDown(self):
        self.httpd.shutdown(); self.httpd.server_close()

    def call(self, method="POST", path="/v1/audio/speech", body=None, key=KEY, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        conn.request(method, path, body=data, headers=headers)
        r = conn.getresponse()
        out = (r.status, r.getheader("Content-Type"), r.read())
        conn.close()
        return out

    def speak(self, text="Hello there.", voice="michael", **kw):
        return self.call(body={"model": "kokoro", "voice": voice, "input": text}, **kw)

    def test_binds_loopback_only(self):
        self.assertEqual(self.httpd.server_address[0], "127.0.0.1")

    def test_returns_mp3(self):
        status, ctype, body = self.speak()
        self.assertEqual((status, ctype, body[:3]), (200, "audio/mpeg", b"ID3"))

    def test_auth_required_and_exact(self):
        for key in (None, "", "wrong", KEY + "x", KEY[:-1]):
            self.assertEqual(self.speak(key=key)[0], 401, key)
        self.assertEqual(self.engine.texts, [])

    def test_health(self):
        self.assertEqual(self.call("GET", "/health", key=None)[0], 200)
        self.assertEqual(self.call("GET", "/other", key=None)[0], 404)

    def test_only_michael(self):
        for voice in ("onyx", "am_michael", "", None):
            self.assertEqual(self.speak(voice=voice)[0], 400, voice)

    def test_length_limit(self):
        self.assertEqual(self.speak("a" * 4000)[0], 200)
        self.assertEqual(self.speak("a" * 4001)[0], 400)
        self.assertEqual(self.speak("   ")[0], 400)

    def test_bad_requests(self):
        self.assertEqual(self.call(raw="not json")[0], 400)
        self.assertEqual(self.call(body={"voice": "michael"})[0], 400)
        self.assertEqual(self.call(body={"voice": "michael", "input": 5})[0], 400)
        self.assertEqual(self.call(body={"voice": "michael", "input": "hi", "response_format": "wav"})[0], 400)
        self.assertEqual(self.call(raw="x" * (server.MAX_BODY + 1))[0], 413)
        self.assertEqual(self.call("POST", "/v1/other", body={})[0], 404)

    def test_model_loaded_once_and_all_work_on_one_thread(self):
        for _ in range(3):
            self.speak()
        self.assertEqual(self.engine.threads, {self.engine.loaded_on})

    def test_one_piece_at_a_time(self):
        self.engine.delay = 0.15
        results = []
        ts = [threading.Thread(target=lambda: results.append(self.speak()[0])) for _ in range(4)]
        [t.start() for t in ts]; [t.join(10) for t in ts]
        self.assertEqual(results, [200] * 4)
        self.assertEqual(self.engine.max_active, 1)

    def test_busy_when_too_many_wait(self):
        self.engine.delay = 0.4
        results = []
        ts = [threading.Thread(target=lambda: results.append(self.speak()[0])) for _ in range(server.MAX_WAITING + 4)]
        [t.start() for t in ts]; [t.join(30) for t in ts]
        self.assertIn(503, results)
        self.assertIn(200, results)

    def test_no_text_or_key_in_logs_and_no_copy_kept(self):
        secret = "A-very-secret-sentence-xyz"
        with self.assertLogs("mac-voice", level="INFO") as logs:
            self.speak(secret)
            self.speak(secret, key="wrong")
        joined = "\n".join(logs.output)
        self.assertNotIn(secret, joined)
        self.assertNotIn(KEY, joined)
        job = self.worker.submit("hold me"); job["done"].wait(5)
        self.assertNotIn("text", job)


if __name__ == "__main__":
    unittest.main()
