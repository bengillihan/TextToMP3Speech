"""Publish-to-podcast tests (fake R2, fake PodcastPal). Need a throwaway Postgres:

    TEST_DATABASE_URL=postgresql://user@127.0.0.1:5432/scratch python -m unittest test_podcast_publish
"""
import os
import tempfile
import unittest
import uuid as uuidlib
from datetime import datetime, timedelta

TEST_DB = os.environ.get('TEST_DATABASE_URL')
if TEST_DB:
    os.environ.update(
        DATABASE_URL=TEST_DB, SESSION_SECRET='test-secret', AUTO_CREATE_TABLES='true',
        RECOVER_STUCK_CONVERSIONS_ON_STARTUP='false', PODCAST_PUBLISHING_ENABLED='true',
        PODCAST_PUBLISHER_EMAILS='me@example.test', PODCASTPAL_BASE_URL='https://pp.example.test',
        PODCASTPAL_API_TOKEN='t' * 40, R2_ACCOUNT_ID='acct', R2_ACCESS_KEY_ID='ak',
        R2_SECRET_ACCESS_KEY='sk', R2_BUCKET='bucket', R2_MEDIA_BASE_URL='https://audio.example.test',
    )

MP3 = b'ID3' + b'\x00' * 5000  # content irrelevant; size must be reported exactly


class FakeR2:
    def __init__(self):
        self.objects, self.uploads, self.fail = {}, 0, False

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        if self.fail:
            raise RuntimeError('boom secret-detail')
        self.uploads += 1
        with open(path, 'rb') as fh:
            self.objects[key] = (fh.read(), ExtraArgs)

    def head_object(self, Bucket, Key):
        return {'ContentLength': len(self.objects[Key][0])}


class FakeResponse:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload

    def json(self):
        return self._payload


class FakePodcastPal:
    """Mimics the PodcastPal integration API, including idempotency."""
    def __init__(self):
        self.episodes, self.posts, self.down = {}, [], False
        self.feeds = [{'id': 7, 'name': 'Test Feed'}, {'id': 8, 'name': 'Other Feed'}]
        self.can_create = True
        self.feed_creations = {}       # creation_id -> feed
        self.feed_posts = []           # every create-feed request body
        self.feed_down = False         # simulate a timeout on feed creation

    def get(self, url, headers=None, timeout=None):
        assert headers['Authorization'].startswith('Bearer ')
        return FakeResponse(200, {'feeds': list(self.feeds), 'mode': 'all_owned', 'can_create_feeds': self.can_create})

    def post(self, url, json=None, headers=None, timeout=None):
        import requests
        if url.endswith('/feeds'):
            return self._create_feed(json, requests)
        self.posts.append(json)
        if self.down:
            raise requests.ConnectionError('down')
        existing = self.episodes.get(json['publishing_id'])
        if existing:
            return FakeResponse(200, {'created': False, 'episode': existing})
        ep = dict(id=len(self.episodes) + 100, audio_url=json['media_url'], file_size=json['file_size'],
                  publishing_id=json['publishing_id'])
        self.episodes[json['publishing_id']] = ep
        return FakeResponse(201, {'created': True, 'episode': ep})

    def _create_feed(self, body, requests):
        self.feed_posts.append(body)
        if not self.can_create:
            return FakeResponse(403, {'message': 'disabled'})
        feed = self.feed_creations.get(body['creation_id'])
        if feed:
            return FakeResponse(200, {'created': False, 'feed': feed})
        if any(f['name'].lower() == body['name'].lower() for f in self.feeds):
            return FakeResponse(409, {'message': 'exists'})
        feed = dict(id=100 + len(self.feeds), name=body['name'], retention_period=body['retention_period'],
                    all_recurring=body['all_recurring'], rss_url='https://pp.example.test/feed/x/rss')
        self.feed_creations[body['creation_id']] = feed
        self.feeds.append({'id': feed['id'], 'name': feed['name']})
        if self.feed_down:   # the server saved it, but the response never reached us
            raise requests.ConnectionError('timeout')
        return FakeResponse(201, {'created': True, 'feed': feed})


@unittest.skipUnless(TEST_DB, 'TEST_DATABASE_URL not set')
class PublishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app import app, db
        import podcast_publisher
        app.config['WTF_CSRF_ENABLED'] = False
        cls.app, cls.db, cls.pub = app, db, podcast_publisher
        with app.app_context():
            db.create_all()

    def setUp(self):
        # Fresh app context per test: flask-login caches current_user on g.
        self.ctx = self.app.app_context()
        self.ctx.push()
        from models import User, Conversion, PodcastPublication
        self.db.session.query(PodcastPublication).delete()
        self.db.session.commit()
        tag = uuidlib.uuid4().hex[:8]
        self.me = User(username=f'me{tag}', email='me@example.test')
        self.stranger = User(username=f'st{tag}', email=f'st{tag}@example.test')
        self.db.session.add_all([self.me, self.stranger])
        self.db.session.flush()
        self.tmp = tempfile.NamedTemporaryFile(suffix='.mp3', delete=False)
        self.tmp.write(MP3)
        self.tmp.close()
        self.conv = Conversion(user_id=self.me.id, title='My Sermon', text='x', status='completed',
                               file_path=self.tmp.name)
        self.db.session.add(self.conv)
        self.db.session.commit()
        self.r2, self.pp = FakeR2(), FakePodcastPal()
        self._saved = (self.pub._r2_client, self.pub.requests.get, self.pub.requests.post)
        self.pub._r2_client = lambda: self.r2
        self.pub.requests.get, self.pub.requests.post = self.pp.get, self.pp.post
        self.client = self.app.test_client()
        self.login(self.me)

    def tearDown(self):
        self.pub._r2_client, self.pub.requests.get, self.pub.requests.post = self._saved
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)
        from models import User, Conversion, PodcastPublication
        self.db.session.rollback()
        self.db.session.query(PodcastPublication).delete()
        self.db.session.query(Conversion).filter_by(user_id=self.me.id).delete()
        self.db.session.query(User).filter(User.id.in_([self.me.id, self.stranger.id])).delete()
        self.db.session.commit()
        self.ctx.pop()

    def login(self, user):
        from flask import g
        g.pop('_login_user', None)
        with self.client.session_transaction() as s:
            s['_user_id'] = str(user.id)
            s['_fresh'] = True

    def form(self, **kw):
        data = dict(title='My Sermon', description='About grace', feed_id='7', release_mode='now',
                    release_at='', approve_public='y')
        data.update(kw)
        return {k: v for k, v in data.items() if v is not None}

    def submit(self, **kw):
        return self.client.post(f'/conversion/{self.conv.uuid}/publish', data=self.form(**kw),
                                follow_redirects=True)

    def publications(self):
        from models import PodcastPublication
        self.db.session.expire_all()
        return PodcastPublication.query.all()

    # -- happy path -------------------------------------------------------
    def test_publish_now_uploads_once_and_registers_exact_size(self):
        r = self.submit()
        self.assertIn('Saved in PodcastPal', r.get_data(as_text=True))
        (pub,) = self.publications()
        self.assertTrue(pub.is_published)
        self.assertEqual(self.r2.uploads, 1)
        data, extra = self.r2.objects[pub.object_key]
        self.assertEqual(data, MP3)
        self.assertEqual(extra['ContentType'], 'audio/mpeg')
        self.assertEqual(pub.object_key, f'podcasts/{pub.publishing_id}.mp3')
        (posted,) = self.pp.posts
        self.assertEqual(posted['file_size'], len(MP3))
        self.assertEqual(posted['media_url'], f'https://audio.example.test/{pub.object_key}')
        self.assertEqual(posted['publishing_id'], pub.publishing_id)
        self.assertEqual(posted['feed_id'], 7)
        self.assertFalse(posted['is_recurring'])
        # "now" is an offset-aware Pacific timestamp
        self.assertRegex(posted['release_at'], r'-0[78]:00$')

    # -- failure + retry --------------------------------------------------
    def test_registration_failure_then_retry_without_reupload_or_duplicates(self):
        self.pp.down = True
        r = self.submit(is_recurring='y')
        text = r.get_data(as_text=True)
        self.assertNotIn('Saved in PodcastPal: ', text)  # no success flash
        self.assertIn('audio is uploaded', text)
        (pub,) = self.publications()
        self.assertFalse(pub.is_published)
        self.assertIsNotNone(pub.uploaded_at)
        pid, key = pub.publishing_id, pub.object_key

        # Audio file is gone (temp cleanup) and the service recovers.
        os.unlink(self.tmp.name)
        self.pp.down = False
        r = self.client.post(f'/podcast-publication/{pid}/retry', follow_redirects=True)
        self.assertIn('Saved in PodcastPal', r.get_data(as_text=True))
        (pub,) = self.publications()
        self.assertTrue(pub.is_published)
        self.assertEqual(self.r2.uploads, 1)                    # no second copy
        self.assertEqual(len(self.r2.objects), 1)
        self.assertEqual(len(self.pp.episodes), 1)              # no duplicate episode
        self.assertEqual({p['publishing_id'] for p in self.pp.posts}, {pid})
        self.assertEqual(pub.object_key, key)
        self.assertTrue(self.pp.posts[-1]['is_recurring'])

    def test_resubmitting_form_after_failed_registration_reuses_row(self):
        self.pp.down = True
        self.submit()
        self.pp.down = False
        r = self.submit(title='Changed title')
        self.assertIn('original', r.get_data(as_text=True))
        (pub,) = self.publications()
        self.assertEqual(pub.title, 'My Sermon')
        self.assertEqual(self.r2.uploads, 1)
        self.assertEqual(len(self.pp.episodes), 1)

    def test_duplicate_submit_after_success_is_a_noop(self):
        self.submit()
        r = self.submit()
        self.assertIn('already published', r.get_data(as_text=True))
        self.assertEqual((self.r2.uploads, len(self.pp.posts), len(self.publications())), (1, 1, 1))

    def test_upload_failure_does_not_register_and_retry_uploads(self):
        self.r2.fail = True
        r = self.submit()
        text = r.get_data(as_text=True)
        self.assertIn('Uploading the MP3 to storage failed', text)
        self.assertNotIn('secret-detail', text)
        self.assertEqual(self.pp.posts, [])
        (pub,) = self.publications()
        self.assertIsNone(pub.uploaded_at)
        self.r2.fail = False
        self.client.post(f'/podcast-publication/{pub.publishing_id}/retry')
        (pub,) = self.publications()
        self.assertTrue(pub.is_published)
        self.assertEqual(self.r2.uploads, 1)

    def test_missing_audio_before_upload_fails_without_regenerating(self):
        os.unlink(self.tmp.name)
        r = self.submit()
        self.assertIn('no longer on the server', r.get_data(as_text=True))
        self.assertEqual((self.r2.uploads, self.pp.posts), (0, []))

    # -- scheduling (Pacific) --------------------------------------------
    def test_schedule_summer_and_winter_offsets(self):
        year = datetime.utcnow().year + 1
        self.submit(release_mode='schedule', release_at=f'{year}-07-04T09:30', feed_id='7')
        self.submit(release_mode='schedule', release_at=f'{year}-12-25T08:00', feed_id='8')
        by_feed = {p['feed_id']: p for p in self.pp.posts}
        self.assertEqual(by_feed[7]['release_at'], f'{year}-07-04T09:30-07:00')
        self.assertEqual(by_feed[8]['release_at'], f'{year}-12-25T08:00-08:00')
        self.assertTrue(all(p.is_scheduled for p in self.publications()))

    def test_schedule_rejects_past_blank_and_dst_gap(self):
        for value in ('2000-01-01T09:00', '', 'garbage'):
            with self.subTest(value=value):
                self.submit(release_mode='schedule', release_at=value)
        self.assertEqual(self.pp.posts, [])
        with self.assertRaises(ValueError):
            self.pub.parse_pacific_local('2026-03-08T02:30')   # spring-forward gap
        with self.assertRaises(ValueError):
            self.pub.parse_pacific_local('2026-11-01T01:30')   # fall-back ambiguity

    # -- feed discovery and creation ---------------------------------------
    def get_form(self):
        return self.client.get(f'/conversion/{self.conv.uuid}/publish').get_data(as_text=True)

    def creation_id_from(self, html):
        import re
        return re.search(r'name="feed_creation_id"[^>]*value="([0-9a-f-]{36})"|value="([0-9a-f-]{36})"[^>]*name="feed_creation_id"', html).group(1) or None

    def create_feed_post(self, creation_id, **kw):
        data = self.form(feed_id='0', action='create_feed', new_feed_name='Advent Companion',
                         new_feed_description='Daily Advent readings', new_feed_retention='30',
                         feed_creation_id=creation_id, title='Dec 1 reading', description='Isaiah 1',
                         release_mode='schedule', release_at='2099-12-01T06:00', approve_public='y')
        data.update(kw)
        return self.client.post(f'/conversion/{self.conv.uuid}/publish', data={k: v for k, v in data.items() if v is not None})

    def test_feed_list_is_refreshed_every_time_the_form_opens(self):
        self.assertNotIn('Made Elsewhere', self.get_form())
        self.pp.feeds.append({'id': 9, 'name': 'Made Elsewhere'})       # created directly in PodcastPal
        self.assertIn('Made Elsewhere', self.get_form())                # no restart, no config change

    def test_create_option_only_shown_when_podcastpal_allows_it(self):
        self.assertIn('Create new feed', self.get_form())
        self.pp.can_create = False
        html = self.get_form()
        self.assertNotIn('Create new feed', html)
        self.assertNotIn('id="create-feed-submit"', html)

    def test_create_feed_keeps_episode_fields_selects_feed_and_does_not_publish(self):
        cid = self.creation_id_from(self.get_form())
        r = self.create_feed_post(cid)
        html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn('Created feed', html)
        self.assertIn('Nothing is published yet', html)
        # nothing was uploaded, registered, or recorded
        self.assertEqual((self.r2.uploads, self.pp.posts, self.publications()), (0, [], []))
        # exactly one create request, with safe defaults
        (sent,) = self.pp.feed_posts
        self.assertEqual((sent['name'], sent['retention_period'], sent['all_recurring']), ('Advent Companion', 30, False))
        self.assertEqual(sent['creation_id'], cid)
        # the user's episode settings survive the round trip
        self.assertIn('Dec 1 reading', html)
        self.assertIn('Isaiah 1', html)
        self.assertIn('2099-12-01T06:00', html)
        self.assertIn('value="schedule" checked', html)
        # new feed is selected; approval must be given again
        new_id = self.pp.feeds[-1]['id']
        self.assertRegex(html, r'<option selected value="%d">Advent Companion' % new_id)
        self.assertNotIn('name="approve_public" type="checkbox" value="y" checked', html)
        self.assertNotIn('approve_public" checked', html)

    def test_publish_after_creating_is_a_separate_confirmation(self):
        cid = self.creation_id_from(self.get_form())
        self.create_feed_post(cid)
        new_id = self.pp.feeds[-1]['id']
        # publishing without re-approving is refused
        r = self.client.post(f'/conversion/{self.conv.uuid}/publish',
                             data=self.form(feed_id=str(new_id), approve_public=None), follow_redirects=True)
        self.assertEqual((self.r2.uploads, self.pp.posts), (0, []))
        # explicit approval + Publish works against the new feed
        r = self.client.post(f'/conversion/{self.conv.uuid}/publish',
                             data=self.form(feed_id=str(new_id)), follow_redirects=True)
        self.assertIn('Saved in PodcastPal', r.get_data(as_text=True))
        self.assertEqual(self.pp.posts[0]['feed_id'], new_id)

    def test_publish_with_create_option_selected_is_rejected(self):
        r = self.client.post(f'/conversion/{self.conv.uuid}/publish', data=self.form(feed_id='0'))
        self.assertIn('Create the feed first', r.get_data(as_text=True))
        self.assertEqual((self.r2.uploads, self.pp.posts, self.pp.feed_posts), (0, [], []))

    def test_double_click_and_retry_never_create_two_feeds(self):
        cid = self.creation_id_from(self.get_form())
        before = len(self.pp.feeds)
        self.create_feed_post(cid)
        self.create_feed_post(cid)                    # double-click / resubmit of the same page
        self.assertEqual(len(self.pp.feeds), before + 1)
        self.assertEqual(len({p['creation_id'] for p in self.pp.feed_posts}), 1)

    def test_timeout_then_retry_with_same_id_yields_one_feed(self):
        cid = self.creation_id_from(self.get_form())
        before = len(self.pp.feeds)
        self.pp.feed_down = True                      # PodcastPal saved it; the response was lost
        r = self.create_feed_post(cid)
        self.assertIn('safe to press Create feed again', r.get_data(as_text=True))
        self.pp.feed_down = False
        r = self.create_feed_post(cid)
        self.assertIn('already exists from this request', r.get_data(as_text=True))
        self.assertEqual(len(self.pp.feeds), before + 1)

    def test_creation_id_rotates_after_success(self):
        cid = self.creation_id_from(self.get_form())
        html = self.create_feed_post(cid).get_data(as_text=True)
        self.assertNotEqual(self.creation_id_from(html), cid)

    def test_duplicate_name_is_reported_not_created(self):
        r = self.create_feed_post(str(uuidlib.uuid4()), new_feed_name='test feed')
        self.assertIn('already exists in PodcastPal', r.get_data(as_text=True))
        self.assertEqual(len(self.pp.feeds), 2)

    def test_create_feed_validation_makes_no_podcastpal_call(self):
        cid = str(uuidlib.uuid4())
        for override in (dict(new_feed_name=''), dict(new_feed_name='   '), dict(new_feed_name='x' * 201),
                         dict(new_feed_retention='0'), dict(new_feed_retention='-5'),
                         dict(new_feed_retention='abc'), dict(new_feed_retention='3651'), dict(new_feed_retention=''),
                         dict(feed_creation_id='short')):
            with self.subTest(override=override):
                r = self.create_feed_post(cid, **override)
                self.assertEqual(r.status_code, 200)           # re-rendered with errors, not a 500
                body = r.get_data(as_text=True)
                self.assertTrue('is-invalid' in body or 'out of date' in body)   # user always sees why
        self.assertEqual(self.pp.feed_posts, [])

    def test_create_feed_blocked_when_podcastpal_disallows_it(self):
        self.pp.can_create = False
        r = self.create_feed_post(str(uuidlib.uuid4()))
        self.assertIn('not enabled', r.get_data(as_text=True))
        self.assertEqual(self.pp.feed_posts, [])

    def test_creating_a_feed_requires_the_publisher_allowlist(self):
        self.login(self.stranger)
        r = self.client.post(f'/conversion/{self.conv.uuid}/publish',
                             data=self.form(feed_id='0', action='create_feed', new_feed_name='Sneaky',
                                            feed_creation_id=str(uuidlib.uuid4())), follow_redirects=True)
        self.assertIn('not enabled for this account', r.get_data(as_text=True))
        self.assertEqual(self.pp.feed_posts, [])

    def test_feed_id_not_in_podcastpal_list_is_rejected_by_the_form(self):
        r = self.client.post(f'/conversion/{self.conv.uuid}/publish', data=self.form(feed_id='4242'))
        self.assertEqual((self.r2.uploads, self.pp.posts), (0, []))

    def test_feed_creation_never_sends_all_recurring_on(self):
        self.create_feed_post(self.creation_id_from(self.get_form()), all_recurring='y')
        self.assertFalse(self.pp.feed_posts[0]['all_recurring'])

    # -- access control ----------------------------------------------------
    def test_requires_explicit_link_approval(self):
        self.submit(approve_public=None)
        self.assertEqual((self.r2.uploads, self.publications()), (0, []))

    def test_other_users_cannot_preview_publish_or_retry(self):
        self.submit()
        (pub,) = self.publications()
        self.login(self.stranger)  # not allowlisted either
        self.assertEqual(self.client.get(f'/conversion/{self.conv.uuid}/audio').status_code, 403)
        r = self.client.post(f'/conversion/{self.conv.uuid}/publish', data=self.form(), follow_redirects=True)
        self.assertIn('not enabled', r.get_data(as_text=True))
        self.client.post(f'/podcast-publication/{pub.publishing_id}/retry')
        self.assertEqual(len(self.pp.posts), 1)

    def test_allowlisted_user_cannot_touch_someone_elses_conversion(self):
        from models import Conversion
        other = Conversion(user_id=self.stranger.id, title='Theirs', text='x', status='completed',
                           file_path=self.tmp.name)
        self.db.session.add(other)
        self.db.session.commit()
        r = self.client.get(f'/conversion/{other.uuid}/publish', follow_redirects=True)
        self.assertIn('permission', r.get_data(as_text=True))
        self.db.session.delete(other)
        self.db.session.commit()

    def test_disabled_flag_and_missing_config_block_publishing(self):
        self.app.config['PODCAST_PUBLISHING_ENABLED'] = False
        try:
            self.assertFalse(self.pub.publishing_available_for(self.me))
        finally:
            self.app.config['PODCAST_PUBLISHING_ENABLED'] = True
        saved = self.app.config['R2_MEDIA_BASE_URL']
        self.app.config['R2_MEDIA_BASE_URL'] = ''
        try:
            self.assertEqual(self.pub.missing_configuration(), ['R2_MEDIA_BASE_URL'])
            self.assertFalse(self.pub.publishing_available_for(self.me))
        finally:
            self.app.config['R2_MEDIA_BASE_URL'] = saved

    # -- independence from converter cleanup ------------------------------------
    def test_publication_survives_conversion_cleanup(self):
        from models import Conversion
        self.submit()
        self.db.session.query(Conversion).filter_by(id=self.conv.id).delete()
        self.db.session.commit()
        os.unlink(self.tmp.name)
        (pub,) = self.publications()
        self.assertTrue(pub.is_published)
        self.assertIn(pub.object_key, self.r2.objects)

    # -- preview -----------------------------------------------------------
    def test_preview_supports_byte_ranges(self):
        r = self.client.get(f'/conversion/{self.conv.uuid}/audio', headers={'Range': 'bytes=0-9'})
        self.assertEqual((r.status_code, len(r.data)), (206, 10))
        self.assertEqual(r.mimetype, 'audio/mpeg')

    def test_conversions_page_renders_publish_ui(self):
        html = self.client.get('/conversions').get_data(as_text=True)
        self.assertIn('Publish to Podcast', html)
        self.submit()
        self.assertIn('Saved in PodcastPal', self.client.get('/conversions').get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
