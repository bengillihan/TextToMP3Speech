"""Owner-only audio cleanup tests (temp folder, throwaway Postgres):

    TEST_DATABASE_URL=postgresql://user@127.0.0.1:5432/scratch python -m unittest test_audio_cleanup
"""
import os
import re
import shutil
import tempfile
import time
import unittest
import uuid
from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

TEST_DB = os.environ.get('TEST_DATABASE_URL')
if TEST_DB:
    os.environ.update(DATABASE_URL=TEST_DB, SESSION_SECRET='test-secret', AUTO_CREATE_TABLES='true',
                      RECOVER_STUCK_CONVERSIONS_ON_STARTUP='false')

PACIFIC = ZoneInfo('America/Los_Angeles')
DAY = date(2026, 12, 29)


def at(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=PACIFIC).timestamp()


@unittest.skipUnless(TEST_DB, 'TEST_DATABASE_URL not set')
class CleanupTests(unittest.TestCase):
    def setUp(self):
        from app import app, db
        import audio_cleanup
        from models import User
        self.app, self.db, self.ac = app, db, audio_cleanup
        self.ctx = app.app_context(); self.ctx.push()
        db.create_all()
        self.root = tempfile.mkdtemp(); self.outside = tempfile.mkdtemp()
        tag = uuid.uuid4().hex[:8]
        self.owner_email, self.other_email = f'owner{tag}@example.test', f'other{tag}@example.test'
        self.owner = User(username=f'o{tag}', email=self.owner_email)
        self.other = User(username=f'x{tag}', email=self.other_email)
        db.session.add_all([self.owner, self.other]); db.session.commit()
        self.owner_id, self.other_id = self.owner.id, self.other.id
        self.original = dict(app.config)
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, AUDIO_STORAGE_PATH=self.root,
                          PODCAST_PUBLISHER_EMAILS={self.owner_email})
        self.convs = []; self.pubs = []

    def tearDown(self):
        from models import Conversion, PodcastPublication, User
        db = self.db; db.session.rollback()
        if self.pubs:
            db.session.query(PodcastPublication).filter(PodcastPublication.id.in_(self.pubs)).delete(synchronize_session=False)
        if self.convs:
            db.session.query(Conversion).filter(Conversion.id.in_(self.convs)).delete(synchronize_session=False)
        db.session.query(User).filter(User.id.in_([self.owner_id, self.other_id])).delete(synchronize_session=False)
        db.session.commit(); db.session.remove()
        self.app.config.clear(); self.app.config.update(self.original)
        shutil.rmtree(self.root, ignore_errors=True); shutil.rmtree(self.outside, ignore_errors=True); self.ctx.pop()

    # ---- helpers
    def make_file(self, name, mtime, folder=None, size=100):
        path = os.path.join(folder or self.root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(b'x' * size)
        os.utime(path, (mtime, mtime))
        return path

    def conv(self, name, mtime, status='completed', keep=False, folder=None):
        from models import Conversion
        path = self.make_file(name, mtime, folder)
        c = Conversion(user_id=self.owner_id, title=name, text='t', voice='onyx', tts_model='tts-1',
                       status=status, progress=100.0, file_path=path, keep_forever=keep)
        self.db.session.add(c); self.db.session.commit(); self.convs.append(c.id)
        return c

    def publication(self, conv, registered):
        from models import PodcastPublication
        p = PodcastPublication(user_id=self.owner_id, conversion_uuid=conv.uuid, feed_id=1, feed_name='f', title='t',
                               release_at_utc=datetime(2027, 1, 1), publishing_id=str(uuid.uuid4()),
                               object_key='k', media_url='https://audio.example.test/k.mp3',
                               registered_at=datetime.utcnow() if registered else None)
        self.db.session.add(p); self.db.session.commit(); self.pubs.append(p.id)

    def client(self, user_id):
        from flask import g
        g.pop('_login_user', None)
        c = self.app.test_client()
        with c.session_transaction() as s:
            s['_user_id'] = str(user_id); s['_fresh'] = True
        return c

    def preview_token(self, cl, query='day=2026-12-29'):
        page = cl.get('/admin/audio-cleanup?' + query).get_data(as_text=True)
        m = re.search(r'name="plan_token"[^>]*value="([^"]+)"', page) or re.search(r'value="([^"]+)"[^>]*name="plan_token"', page)
        return m.group(1) if m else None

    def confirm(self, cl, token, **extra):
        data = {'plan_token': token, 'confirm': 'y'}; data.update(extra)
        return cl.post('/admin/audio-cleanup', data=data, **{k: v for k, v in extra.items() if k == 'follow_redirects'})

    def reload(self, c):
        from models import Conversion
        self.db.session.expire_all()
        return self.db.session.get(Conversion, c.id)

    # ---- planning and deleting
    def test_deletes_only_that_days_files_and_clears_file_path(self):
        today1, today2 = self.conv('a.mp3', at(DAY, 9)), self.conv('b.mp3', at(DAY, 23, 50))
        before, after = self.conv('c.mp3', at(DAY - timedelta(days=1), 23, 59)), self.conv('d.mp3', at(DAY + timedelta(days=1), 0, 1))
        plan = self.ac.build_plan(DAY)
        self.assertEqual(sorted(d[3].split(' (')[0] for d in plan.delete), ['a.mp3', 'b.mp3'])
        removed, freed = self.ac.execute_plan(plan)
        self.assertEqual((removed, freed), (2, 200))
        for c in (today1, today2):
            c = self.reload(c)
            self.assertIsNone(c.file_path); self.assertEqual(c.status, 'completed')
        for c in (before, after):
            c = self.reload(c)
            self.assertTrue(os.path.exists(c.file_path))

    def test_preview_deletes_nothing(self):
        c = self.conv('a.mp3', at(DAY, 9))
        r = self.client(self.owner_id).get('/admin/audio-cleanup?day=2026-12-29')
        self.assertEqual(r.status_code, 200)
        self.assertIn('1</strong> files would be deleted', r.get_data(as_text=True))
        self.assertTrue(os.path.exists(self.reload(c).file_path))

    def test_post_needs_confirmation_then_deletes(self):
        c = self.conv('a.mp3', at(DAY, 9)); path = c.file_path
        cl = self.client(self.owner_id)
        token = self.preview_token(cl)
        cl.post('/admin/audio-cleanup', data={'plan_token': token})
        self.assertTrue(os.path.exists(path))
        r = cl.post('/admin/audio-cleanup', data={'plan_token': token, 'confirm': 'y'})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(os.path.exists(path)); self.assertIsNone(self.reload(c).file_path)

    def test_things_that_must_be_kept(self):
        now = time.time()
        running = self.conv('running.mp3', at(DAY, 9), status='processing')
        pending_pub = self.conv('unfinished.mp3', at(DAY, 9)); self.publication(pending_pub, registered=False)
        done_pub = self.conv('published.mp3', at(DAY, 9)); self.publication(done_pub, registered=True)
        keep = self.conv('keep.mp3', at(DAY, 9), keep=True)
        outside = self.conv('outside.mp3', at(DAY, 9), folder=self.outside)
        plan = self.ac.build_plan(DAY)
        self.assertEqual([d[3].split(' (')[0] for d in plan.delete], ['published.mp3'])
        reasons = {label.split(' (')[0]: why for label, why in plan.kept}
        self.assertEqual(set(reasons), {'running.mp3', 'unfinished.mp3', 'keep.mp3', 'outside.mp3'})
        # the running conversion also blocks execution outright; bypass that here to prove
        # the plan itself still protects its file (defence in depth)
        with patch.object(self.ac, 'blocking_conversions', return_value=[]):
            self.ac.execute_plan(plan)
        for c in (running, pending_pub, keep, outside):
            self.assertTrue(os.path.exists(self.reload(c).file_path), c.title)
        plan2 = self.ac.build_plan(DAY, include_keep=True)
        self.assertIn('keep.mp3', [d[3].split(' (')[0] for d in plan2.delete])

    def test_files_written_in_the_last_ten_minutes_are_kept(self):
        today = self.ac.pacific_today()
        fresh = self.conv('fresh.mp3', time.time() - 60)
        old = self.conv('older.mp3', time.time() - 3600)
        if self.ac.day_window(today)[0] > time.time() - 3600:      # first hour of the day: skip the 'older' half
            self.skipTest('too close to midnight')
        plan = self.ac.build_plan(today)
        self.assertEqual([d[3].split(' (')[0] for d in plan.delete], ['older.mp3'])
        self.assertIn('fresh.mp3', [k[0].split(' (')[0] for k in plan.kept])

    def test_leftover_files_and_empty_folders(self):
        orphan = self.make_file('work-folder/0_chunk.mp3', at(DAY, 10))
        referenced = self.conv('real/ref.mp3', at(DAY, 10))
        old_orphan = self.make_file('old-folder/x.mp3', at(DAY - timedelta(days=3), 10))
        plan = self.ac.build_plan(DAY)
        self.assertEqual(sorted(os.path.relpath(d[1], os.path.realpath(self.root)) for d in plan.delete),
                         ['real/ref.mp3', 'work-folder/0_chunk.mp3'])
        self.ac.execute_plan(plan)
        self.assertFalse(os.path.exists(orphan)); self.assertFalse(os.path.exists(os.path.dirname(orphan)))
        self.assertFalse(os.path.exists(os.path.join(self.root, 'real')))
        self.assertTrue(os.path.exists(old_orphan)); self.assertTrue(os.path.isdir(self.root))

    def test_symlinks_are_never_followed(self):
        target = self.make_file('target.mp3', at(DAY, 10), folder=self.outside)
        link = os.path.join(self.root, 'link.mp3'); os.symlink(target, link)
        plan = self.ac.build_plan(DAY)
        self.assertEqual(plan.delete, [])
        self.ac.execute_plan(plan)
        self.assertTrue(os.path.exists(target)); self.assertTrue(os.path.islink(link))

    def test_cleaned_conversion_is_not_regenerated_on_download_or_progress(self):
        c = self.conv('a.mp3', at(DAY, 9)); self.ac.execute_plan(self.ac.build_plan(DAY))
        cl = self.client(self.owner_id)
        with patch('routes.process_conversion') as started:
            cl.get(f'/conversion/{c.uuid}/download')
            cl.get(f'/conversion/{c.uuid}/progress')
        started.assert_not_called()
        self.assertEqual(self.reload(c).status, 'completed')

    # ---- running conversions block deleting
    def test_refuses_while_a_conversion_is_pending_or_processing_and_names_it(self):
        for status in ('processing', 'pending'):
            with self.subTest(status=status):
                done = self.conv(f'done-{status}.mp3', at(DAY, 9))
                stuck = self.conv(f'stuck-{status}.mp3', at(DAY, 9), status=status)
                cl = self.client(self.owner_id)
                page = cl.get('/admin/audio-cleanup?day=2026-12-29').get_data(as_text=True)
                self.assertIn('Deleting is switched off', page)
                self.assertIn(f'#{stuck.id}', page); self.assertIn(f'stuck-{status}.mp3', page)
                self.assertNotIn('Delete these', page)
                token = self.ac.make_token(self.ac.build_plan(DAY), False)   # as a preview made before it started
                r = cl.post('/admin/audio-cleanup', data={'plan_token': token, 'confirm': 'y'}, follow_redirects=True)
                text = r.get_data(as_text=True)
                self.assertIn('Nothing was deleted', text); self.assertIn(f'#{stuck.id}', text)
                self.assertIn(status, text)
                self.assertTrue(os.path.exists(self.reload(done).file_path))
                self.assertTrue(os.path.exists(self.reload(stuck).file_path))
                # clearing the stuck one unblocks it
                stuck.status = 'cancelled'; self.db.session.commit()
                cl.post('/admin/audio-cleanup', data={'plan_token': self.preview_token(cl), 'confirm': 'y'})
                self.assertIsNone(self.reload(done).file_path)

    def test_checks_again_right_before_deleting(self):
        done = self.conv('done.mp3', at(DAY, 9))
        plan = self.ac.build_plan(DAY)                        # nothing running when the plan is made
        late = self.conv('started-late.mp3', at(DAY, 9), status='processing')
        with self.assertRaises(self.ac.CleanupBlocked) as ctx:
            self.ac.execute_plan(plan)
        self.assertIn(f'#{late.id}', ctx.exception.blockers[0])
        self.assertTrue(os.path.exists(self.reload(done).file_path))
        # and through the page: the preview was fine, a conversion started before Delete was pressed
        racing = ['#99 "late one" (processing, last update 0 min ago)']
        cl = self.client(self.owner_id)
        self.db.session.query(type(late)).filter_by(id=late.id).update({'status': 'cancelled'}); self.db.session.commit()
        token = self.preview_token(cl)
        with patch.object(self.ac, 'blocking_conversions', return_value=racing):
            r = cl.post('/admin/audio-cleanup', data={'plan_token': token, 'confirm': 'y'}, follow_redirects=True)
        self.assertIn('Nothing was deleted', r.get_data(as_text=True)); self.assertIn('#99', r.get_data(as_text=True))
        self.assertTrue(os.path.exists(self.reload(done).file_path))

    # ---- only folders this cleanup emptied
    def test_only_folders_the_cleanup_emptied_are_removed(self):
        old_empty = os.path.join(self.root, 'already-empty'); os.makedirs(old_empty)
        nested_empty = os.path.join(self.root, 'a', 'b', 'also-empty'); os.makedirs(nested_empty)
        busy = self.make_file('shared/keep-me.txt', at(DAY - timedelta(days=5), 10))        # other day: stays
        self.make_file('shared/leftover.mp3', at(DAY, 10))                                  # ours: goes
        self.make_file('x/y/z/leftover.mp3', at(DAY, 10))                                   # x, y, z all emptied by us
        self.ac.execute_plan(self.ac.build_plan(DAY))
        self.assertTrue(os.path.isdir(old_empty)); self.assertTrue(os.path.isdir(nested_empty))
        self.assertTrue(os.path.exists(busy))                                                # folder still has a file
        self.assertFalse(os.path.exists(os.path.join(self.root, 'x')))                       # fully emptied chain removed
        self.assertTrue(os.path.isdir(self.root))

    def test_a_running_conversions_fresh_empty_folder_survives(self):
        # A conversion starts after the safety check passed: its just-created, still-empty work
        # folder must not be swept up, even though other folders are removed.
        self.make_file('old-work/0_chunk.mp3', at(DAY, 10))
        running_dir = os.path.join(self.root, 'work-for-running-conversion'); os.makedirs(running_dir)
        self.conv('in-progress.mp3', at(DAY, 9), status='processing')
        with patch.object(self.ac, 'blocking_conversions', return_value=[]):
            self.ac.execute_plan(self.ac.build_plan(DAY))
        self.assertTrue(os.path.isdir(running_dir))
        self.assertFalse(os.path.exists(os.path.join(self.root, 'old-work')))


    # ---- only what the confirmed preview listed
    def test_a_file_added_after_the_preview_survives(self):
        shown = self.conv('shown.mp3', at(DAY, 9))
        cl = self.client(self.owner_id)
        token = self.preview_token(cl)
        later = self.conv('later.mp3', at(DAY, 10))                    # appears after the preview
        stray = self.make_file('work/new-leftover.mp3', at(DAY, 11))
        r = cl.post('/admin/audio-cleanup', data={'plan_token': token, 'confirm': 'y'}, follow_redirects=True)
        self.assertIsNone(self.reload(shown).file_path)
        self.assertTrue(os.path.exists(self.reload(later).file_path)); self.assertTrue(os.path.exists(stray))
        self.assertIn('Deleted 1 files', r.get_data(as_text=True))
        self.assertIn('Left 2 files alone that were not in the preview', r.get_data(as_text=True))

    def test_a_previewed_file_that_became_ineligible_is_skipped(self):
        gone_ok = self.conv('ok.mp3', at(DAY, 9))
        gets_pub = self.conv('now-publishing.mp3', at(DAY, 9))
        gets_kept = self.conv('now-kept.mp3', at(DAY, 9))
        touched = self.conv('touched.mp3', at(DAY, 9))
        cl = self.client(self.owner_id)
        token = self.preview_token(cl)
        self.publication(gets_pub, registered=False)                   # a publication now needs the file
        gets_kept.keep_forever = True; self.db.session.commit()
        os.utime(touched.file_path, (at(DAY, 12), at(DAY, 12)))        # rewritten since the preview
        r = cl.post('/admin/audio-cleanup', data={'plan_token': token, 'confirm': 'y'}, follow_redirects=True)
        self.assertIsNone(self.reload(gone_ok).file_path)
        for c in (gets_pub, gets_kept, touched):
            self.assertTrue(os.path.exists(self.reload(c).file_path), c.title)
        text = r.get_data(as_text=True)
        self.assertIn('Deleted 1 files', text); self.assertIn('Skipped 3 previewed files', text)

    def test_missing_or_tampered_token_deletes_nothing(self):
        c = self.conv('a.mp3', at(DAY, 9)); path = c.file_path
        cl = self.client(self.owner_id)
        good = self.preview_token(cl)
        other = self.conv('b.mp3', at(DAY, 9))
        forged_payload = good.split('.')[0] + 'A.' + '.'.join(good.split('.')[1:])
        for token in ('', None, 'garbage', good + 'x', forged_payload, good[:-3] + 'abc'):
            with self.subTest(token=token):
                data = {'confirm': 'y'}
                if token is not None:
                    data['plan_token'] = token
                r = cl.post('/admin/audio-cleanup', data=data, follow_redirects=True)
                self.assertIn('Nothing was deleted', r.get_data(as_text=True))
                self.assertTrue(os.path.exists(path)); self.assertTrue(os.path.exists(self.reload(other).file_path))

    def test_a_token_signed_with_another_key_or_expired_is_refused(self):
        from itsdangerous import URLSafeTimedSerializer
        c = self.conv('a.mp3', at(DAY, 9))
        cl = self.client(self.owner_id)
        forged = URLSafeTimedSerializer('some-other-secret', salt='audio-cleanup-preview').dumps(
            {'day': '2026-12-29', 'keep': False, 'files': [[c.id, 'a.mp3', 0]]})
        cl.post('/admin/audio-cleanup', data={'plan_token': forged, 'confirm': 'y'})
        self.assertTrue(os.path.exists(self.reload(c).file_path))
        token = self.preview_token(cl)
        with patch.object(self.ac, 'TOKEN_MAX_AGE', -1):
            cl.post('/admin/audio-cleanup', data={'plan_token': token, 'confirm': 'y'})
        self.assertTrue(os.path.exists(self.reload(c).file_path))

    def test_posted_day_and_checkbox_are_ignored(self):
        old = self.conv('old.mp3', at(DAY - timedelta(days=2), 9))
        keep = self.conv('keep.mp3', at(DAY, 9), keep=True)
        today_file = self.conv('today.mp3', at(DAY, 9))
        cl = self.client(self.owner_id)
        token = self.preview_token(cl)                                  # day DAY, keep not included
        cl.post('/admin/audio-cleanup', data={'plan_token': token, 'confirm': 'y', 'day': '2026-12-27', 'include_keep': 'y'})
        self.assertIsNone(self.reload(today_file).file_path)
        self.assertTrue(os.path.exists(self.reload(old).file_path)); self.assertTrue(os.path.exists(self.reload(keep).file_path))

    def test_include_keep_in_the_preview_carries_into_the_token(self):
        keep = self.conv('keep.mp3', at(DAY, 9), keep=True)
        cl = self.client(self.owner_id)
        token = self.preview_token(cl, 'day=2026-12-29&include_keep=1')
        cl.post('/admin/audio-cleanup', data={'plan_token': token, 'confirm': 'y'})
        self.assertIsNone(self.reload(keep).file_path)

    def test_no_token_means_no_delete_form_for_an_empty_preview(self):
        page = self.client(self.owner_id).get('/admin/audio-cleanup?day=2026-12-29').get_data(as_text=True)
        self.assertIn('Nothing to delete', page)

    # ---- who may use it
    def test_owner_only(self):
        c = self.conv('a.mp3', at(DAY, 9)); path = c.file_path
        owner_token = self.preview_token(self.client(self.owner_id))
        for uid in (self.other_id,):
            cl = self.client(uid)
            self.assertEqual(cl.get('/admin/audio-cleanup').status_code, 404)
            self.assertEqual(cl.post('/admin/audio-cleanup', data={'plan_token': owner_token, 'confirm': 'y'}).status_code, 404)
        from flask import g
        g.pop('_login_user', None)
        anon = self.app.test_client()
        self.assertIn(anon.get('/admin/audio-cleanup').status_code, (302, 401))
        self.assertEqual(anon.post('/admin/audio-cleanup', data={'plan_token': owner_token, 'confirm': 'y'}).status_code in (302, 401), True)
        self.assertTrue(os.path.exists(path))
        self.app.config['PODCAST_PUBLISHER_EMAILS'] = set()
        self.assertEqual(self.client(self.owner_id).get('/admin/audio-cleanup').status_code, 404)

    def test_day_window_handles_daylight_saving(self):
        s, e = self.ac.day_window(date(2027, 3, 14))          # spring forward: a 23-hour day
        self.assertEqual((e - s) / 3600, 23)
        s, e = self.ac.day_window(date(2026, 12, 29))
        self.assertEqual((e - s) / 3600, 24)


if __name__ == '__main__':
    unittest.main()
