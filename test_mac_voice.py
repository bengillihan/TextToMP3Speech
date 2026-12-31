"""Michael (Mac mini voice) tests with a fake voice server. Never touches a real Mac or OpenAI.

    TEST_DATABASE_URL=postgresql://user@127.0.0.1:5432/scratch python -m unittest test_mac_voice

Needs a throwaway Postgres (never production) and ffmpeg on PATH for the join tests.
"""
import http.server
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import MagicMock, patch

TEST_DB = os.environ.get('TEST_DATABASE_URL')
if TEST_DB:
    os.environ.update(DATABASE_URL=TEST_DB, SESSION_SECRET='test-secret', AUTO_CREATE_TABLES='true',
                      RECOVER_STUCK_CONVERSIONS_ON_STARTUP='false')
    os.environ.pop('OPENAI_API_KEY', None)      # Michael must work with no OpenAI key at all

SAMPLE_MP3 = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'samples', 'gettysburg_onyx.mp3')
KEY, CF_ID, CF_SECRET = 'voice-key-' + 'k' * 30, 'cf-id.access', 'cf-secret-' + 's' * 20


class FakeVoice:
    """Stands in for Cloudflare + the Mac mini. mode: ok | status:<code> | html | slow."""

    def __init__(self):
        self.mode, self.delay = 'ok', 0.0
        self.requests, self.active, self.max_active = [], 0, 0
        self.lock = threading.Lock()
        with open(SAMPLE_MP3, 'rb') as f:
            self.mp3 = f.read()
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                with fake.lock:
                    fake.requests.append(dict(path=self.path, headers={k.lower(): v for k, v in self.headers.items()}, body=body))
                    fake.active += 1
                    fake.max_active = max(fake.max_active, fake.active)
                try:
                    time.sleep(fake.delay)
                    mode = fake.mode
                    if mode.startswith('status:'):
                        return self._send(int(mode[7:]), b'error code: 1033', 'text/plain')
                    if mode == 'html':
                        return self._send(200, b'<html>Sign in to Cloudflare Access</html>', 'text/html')
                    self._send(200, fake.mp3, 'audio/mpeg')
                finally:
                    with fake.lock:
                        fake.active -= 1

            def _send(self, status, body, ctype):
                self.send_response(status)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.httpd.daemon_threads = True
        self.url = f'http://127.0.0.1:{self.httpd.server_address[1]}/v1'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown(); self.httpd.server_close()


def closed_port_url():
    s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
    return f'http://127.0.0.1:{port}/v1'


async def _no_sleep(*_a, **_k):
    return None


@unittest.skipUnless(TEST_DB, 'TEST_DATABASE_URL not set')
class MacVoiceTests(unittest.TestCase):
    def setUp(self):
        from app import app, db
        import mac_voice, tts_converter, routes
        from models import User
        self.app, self.db, self.mv, self.tc, self.routes = app, db, mac_voice, tts_converter, routes
        self.ctx = app.app_context(); self.ctx.push()
        db.create_all()
        self.voice = FakeVoice()
        self.tmp = tempfile.mkdtemp()
        tag = uuid.uuid4().hex[:8]
        self.mike_email, self.other_email = f'mike{tag}@example.test', f'other{tag}@example.test'
        self.mike = User(username=f'mike{tag}', email=self.mike_email)
        self.other = User(username=f'other{tag}', email=self.other_email)
        db.session.add_all([self.mike, self.other]); db.session.commit()
        self.mike_id, self.other_id = self.mike.id, self.other.id
        self.original = dict(app.config)
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, AUDIO_STORAGE_PATH=self.tmp, OPENAI_API_KEY=None,
                          MAC_VOICE_URL=self.voice.url, MAC_VOICE_KEY=KEY, MAC_VOICE_CF_ID=CF_ID,
                          MAC_VOICE_CF_SECRET=CF_SECRET, MAC_VOICE_EMAILS={self.mike_email})
        self.sleep = patch('asyncio.sleep', new=_no_sleep); self.sleep.start()
        self.convs = []

    def tearDown(self):
        self.sleep.stop(); self.voice.close()
        from models import APILog, Conversion, ConversionMetrics, User
        db = self.db
        db.session.rollback()
        ids = [c for c in self.convs]
        if ids:
            for model in (APILog, ConversionMetrics):
                db.session.query(model).filter(model.conversion_id.in_(ids)).delete(synchronize_session=False)
            db.session.query(Conversion).filter(Conversion.id.in_(ids)).delete(synchronize_session=False)
        db.session.query(User).filter(User.id.in_([self.mike_id, self.other_id])).delete(synchronize_session=False)
        db.session.commit(); db.session.remove()
        self.app.config.clear(); self.app.config.update(self.original)
        shutil.rmtree(self.tmp, ignore_errors=True); self.ctx.pop()

    # ---- helpers
    def make_conversion(self, text, voice='michael', user_id=None):
        from models import Conversion
        c = Conversion(user_id=user_id or self.mike_id, title='t', text=text, voice=voice, tts_model='tts-1',
                       status='pending', progress=0.0)
        self.db.session.add(c); self.db.session.commit(); self.convs.append(c.id)
        return c.id

    def run_conversion(self, text, **kw):
        cid = self.make_conversion(text, **kw)
        self.tc.process_conversion(cid).join(60)
        return self.reload(cid)

    def reload(self, cid):
        from models import Conversion
        self.db.session.expire_all()
        return self.db.session.get(Conversion, cid)

    def latest_error(self, cid):
        from models import APILog
        row = APILog.query.filter_by(conversion_id=cid, type='error').order_by(APILog.timestamp.desc(), APILog.id.desc()).first()
        return row.message if row else None

    @staticmethod
    def long_text(chars=10000):
        para = ('In 586 B.C. the city fell, and John 3:16 was read aloud at 9:30 AM. ' * 12).strip()
        out = []
        while sum(len(p) + 2 for p in out) < chars:
            out.append(para)
        return '\n\n'.join(out)

    def login(self, user_id):
        from flask import g
        g.pop('_login_user', None)   # flask-login caches current_user on g, which this test's app context shares
        client = self.app.test_client()
        with client.session_transaction() as s:
            s['_user_id'] = str(user_id); s['_fresh'] = True
        return client

    def form(self, **over):
        data = dict(title='Hello', text='Some words to read.', voice='michael', retention_policy='30')
        data.update(over)
        return data

    # ---- gating
    def test_configuration_needs_all_four_settings(self):
        for key in ('MAC_VOICE_URL', 'MAC_VOICE_KEY', 'MAC_VOICE_CF_ID', 'MAC_VOICE_CF_SECRET'):
            with self.subTest(missing=key):
                saved = self.app.config[key]; self.app.config[key] = None
                self.assertFalse(self.mv.configured()); self.assertFalse(self.mv.allowed_for(self.mike))
                self.app.config[key] = saved
        self.assertTrue(self.mv.allowed_for(self.mike))
        self.assertFalse(self.mv.allowed_for(self.other))
        self.assertFalse(self.mv.allowed_for(None))

    def test_page_offers_only_michael_as_the_default_to_listed_email(self):
        html = self.login(self.mike_id).get('/convert').get_data(as_text=True)
        self.assertIn('<option selected value="michael">', html)
        for gone in ('value="onyx"', 'value="alloy"', 'value="echo"', 'value="fable"', 'value="nova"',
                     'value="shimmer"', 'id="tts_model"', 'Conversions are paused'):
            self.assertNotIn(gone, html)

    def test_page_is_paused_for_other_accounts_and_when_unconfigured(self):
        html = self.login(self.other_id).get('/convert').get_data(as_text=True)
        self.assertIn('Conversions are paused', html)
        self.assertNotIn('value="michael"', html)
        self.assertNotIn('value="onyx"', html)
        self.app.config['MAC_VOICE_URL'] = None
        html = self.login(self.mike_id).get('/convert').get_data(as_text=True)
        self.assertIn('Conversions are paused', html)
        self.assertNotIn('value="michael"', html)

    def test_server_rejects_michael_from_other_accounts_and_when_unconfigured(self):
        from models import Conversion
        before = Conversion.query.count()
        r = self.login(self.other_id).post('/convert', data=self.form())
        self.assertEqual(r.status_code, 200)
        self.assertIn('Not a valid choice', r.get_data(as_text=True))
        self.app.config['MAC_VOICE_URL'] = None
        self.login(self.mike_id).post('/convert', data=self.form())
        self.assertEqual(Conversion.query.count(), before)

    def test_allowed_account_converts_without_openai_key(self):
        from models import Conversion
        with patch.object(self.routes, 'process_conversion') as started:
            r = self.login(self.mike_id).post('/convert', data=self.form(), follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        started.assert_called_once()
        c = self.reload(started.call_args[0][0]); self.convs.append(c.id)
        self.assertEqual((c.voice, c.status), ('michael', 'pending'))
        self.assertEqual(c.tts_model_label, 'Mac mini voice')
        with self.login(self.mike_id) as client:
            client.get('/conversions')
            with client.session_transaction() as s:
                self.assertFalse([m for _, m in s.get('_flashes', []) if 'API key' in m])

    def test_openai_voices_are_rejected_by_the_form_for_everyone(self):
        from models import Conversion
        before = Conversion.query.count()
        for uid in (self.mike_id, self.other_id):
            r = self.login(uid).post('/convert', data=self.form(voice='onyx'))
            self.assertEqual(r.status_code, 200)
            self.assertIn('Not a valid choice', r.get_data(as_text=True))
        self.assertEqual(Conversion.query.count(), before)

    def test_processing_rechecks_the_account(self):
        c = self.run_conversion('Words to read.', user_id=self.other_id)
        self.assertEqual(c.status, 'failed')
        self.assertEqual(self.latest_error(c.id), self.mv.NOT_AVAILABLE_MESSAGE)
        self.assertEqual(self.voice.requests, [])

    # ---- the real thing, against the fake mini
    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg needed to join pieces')
    def test_long_text_is_sent_one_piece_at_a_time_and_joined(self):
        text = self.long_text(10000)
        c = self.run_conversion(text)
        self.assertEqual(c.status, 'completed', self.latest_error(c.id))
        self.assertTrue(os.path.getsize(c.file_path) > len(self.voice.mp3))
        sent = self.voice.requests
        self.assertGreaterEqual(len(sent), 3)
        self.assertTrue(all(len(r['body']['input']) <= 4000 for r in sent))
        self.assertEqual(self.voice.max_active, 1)
        for r in sent:
            self.assertEqual(r['path'], '/v1/audio/speech')
            self.assertEqual(r['body']['voice'], 'michael')
            self.assertEqual(r['headers']['authorization'], 'Bearer ' + KEY)
            self.assertEqual(r['headers']['cf-access-client-id'], CF_ID)
            self.assertEqual(r['headers']['cf-access-client-secret'], CF_SECRET)
        self.assertEqual(''.join(r['body']['input'] for r in sent).replace(' ', '').replace('\n', ''),
                         text.replace(' ', '').replace('\n', ''))

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg needed to join pieces')
    def test_two_conversions_share_one_voice_slot(self):
        self.voice.delay = 0.15
        ids = [self.make_conversion(self.long_text(5000)) for _ in range(2)]
        threads = [self.tc.process_conversion(i) for i in ids]
        for t in threads:
            t.join(120)
        self.assertEqual([self.reload(i).status for i in ids], ['completed', 'completed'])
        self.assertEqual(self.voice.max_active, 1)

    def test_mini_off_gives_the_plain_message_after_the_apps_own_retries(self):
        self.app.config['MAC_VOICE_URL'] = closed_port_url()
        c = self.run_conversion('Words to read.')
        self.assertEqual(c.status, 'failed')
        self.assertEqual(self.latest_error(c.id), self.mv.UNREACHABLE_MESSAGE)
        self.assertEqual(self.mv.UNREACHABLE_MESSAGE, "The Mac mini can't be reached. Is it on and signed in?")
        data = self.login(self.mike_id).get(f'/conversion/{c.uuid}/progress').get_json()
        self.assertEqual(data['status'], 'failed')
        self.assertEqual(next(l['message'] for l in data['logs'] if l['type'] == 'error'), self.mv.UNREACHABLE_MESSAGE)

    def test_cloudflare_error_pages_give_the_same_message_and_no_hidden_retries(self):
        for code in (502, 503, 504, 520, 523, 524, 530):
            with self.subTest(status=code):
                self.voice.mode, self.voice.requests = f'status:{code}', []
                c = self.run_conversion('Words to read.')
                self.assertEqual((c.status, self.latest_error(c.id)), ('failed', self.mv.UNREACHABLE_MESSAGE))
                self.assertEqual(len(self.voice.requests), 4)   # 1 try + the app's 3 retries; the client adds none

    def test_access_refusal_is_not_reported_as_the_mini_being_off(self):
        for mode in ('status:401', 'status:403', 'html'):
            with self.subTest(mode=mode):
                self.voice.mode = mode
                c = self.run_conversion('Words to read.')
                self.assertEqual((c.status, self.latest_error(c.id)), ('failed', self.mv.REFUSED_MESSAGE))
                self.assertFalse(os.path.exists(os.path.join(self.tmp, f'{c.uuid}.mp3')))

    def test_a_slow_mini_times_out_with_the_plain_message(self):
        self.voice.delay = 1.0
        with patch.object(self.mv, 'CLIENT_TIMEOUT_SECONDS', 0.3):
            c = self.run_conversion('Words to read.')
        self.assertEqual((c.status, self.latest_error(c.id)), ('failed', self.mv.UNREACHABLE_MESSAGE))

    def test_openai_voices_are_unchanged(self):
        self.app.config['OPENAI_API_KEY'] = 'sk-test-only'
        calls = []

        async def fake_stream(client, *, tts_model, voice, text, output_path):
            calls.append((client.base_url.host, tts_model, voice, len(text)))
            with open(output_path, 'wb') as f:
                f.write(self.voice.mp3)
            return 200
        with patch.object(self.tc, 'stream_tts_chunk_to_file', fake_stream), \
                patch.object(self.mv, 'stream_chunk_to_file', side_effect=AssertionError('Michael path used')):
            if shutil.which('ffmpeg'):
                c = self.run_conversion('Hello from onyx.', voice='onyx', user_id=self.other_id)
                self.assertEqual(c.status, 'completed', self.latest_error(c.id))
            else:
                self.skipTest('ffmpeg needed')
        self.assertEqual(calls, [('api.openai.com', 'tts-1', 'onyx', 16)])
        self.assertEqual(self.voice.requests, [])

    def test_michael_never_reaches_the_openai_client(self):
        with patch.object(self.tc, 'AsyncOpenAI', side_effect=AssertionError('OpenAI client built')), \
                patch.object(self.tc, 'stream_tts_chunk_to_file', side_effect=AssertionError('OpenAI path used')):
            c = self.run_conversion('Words to read.')       # no ffmpeg needed to get past the voice calls
        self.assertNotIn('OpenAI', self.latest_error(c.id) or '')

    def test_plain_error_text_helper(self):
        self.assertEqual(self.mv.failure_text('x: ', self.mv.MacVoiceUnavailable('plain')), 'plain')
        self.assertEqual(self.mv.failure_text('x: ', ValueError('boom')), 'x: boom')


if __name__ == '__main__':
    unittest.main()
