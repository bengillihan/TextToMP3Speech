"""Isolated batch tests: fake TTS, R2 and PodcastPal. Never use production DB."""
import csv
import hashlib
import io
import os
import tempfile
import unittest
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

TEST_DB=os.environ.get('TEST_DATABASE_URL')
if TEST_DB:
    os.environ.update(DATABASE_URL=TEST_DB, SESSION_SECRET='test-secret', AUTO_CREATE_TABLES='true',
        RECOVER_STUCK_CONVERSIONS_ON_STARTUP='false', PODCAST_PUBLISHING_ENABLED='true',
        PODCAST_BATCH_ENABLED='true', PODCAST_PUBLISHER_EMAILS='me@example.test',
        PODCASTPAL_BASE_URL='https://pp.example.test', PODCASTPAL_API_TOKEN='t'*40,
        R2_ACCOUNT_ID='acct', R2_ACCESS_KEY_ID='ak', R2_SECRET_ACCESS_KEY='sk',
        R2_BUCKET='bucket', R2_MEDIA_BASE_URL='https://audio.example.test', OPENAI_API_KEY='sk-test-only')


@unittest.skipUnless(TEST_DB,'Set TEST_DATABASE_URL to a throwaway database')
class BatchTests(unittest.TestCase):
    def setUp(self):
        from app import app,db
        import podcast_batch as batcher
        from models import User
        self.app,self.db,self.batcher=app,db,batcher
        self.ctx=app.app_context(); self.ctx.push()
        app.config.update(TESTING=True,WTF_CSRF_ENABLED=False,PODCAST_BATCH_ENABLED=True,
                          OPENAI_API_KEY=None,MAC_VOICE_URL='https://voice.example.test/v1',MAC_VOICE_KEY='k'*40,
                          MAC_VOICE_CF_ID='id.access',MAC_VOICE_CF_SECRET='s'*40,MAC_VOICE_EMAILS={'me@example.test'})
        db.create_all()
        self.user=User(username=uuid.uuid4().hex,email='me@example.test')
        # Prior test's user email must be distinct in throwaway db.
        existing=User.query.filter_by(email=self.user.email).first()
        if existing:
            existing.email=uuid.uuid4().hex+'@example.test'; db.session.commit()
        db.session.add(self.user);db.session.commit();self.user_id=self.user.id
        self.client=app.test_client()
        with self.client.session_transaction() as s:
            s['_user_id']=str(self.user_id);s['_fresh']=True
        self.tmp=tempfile.TemporaryDirectory()
        self.tts_calls=[];self.tts_voices=[];self.publish_calls=[];self.fail_tts=False;self.fail_publish=False
        def tts(id):
            from models import Conversion
            c=db.session.get(Conversion,id);self.tts_calls.append(c.uuid);self.tts_voices.append(c.voice)
            if self.fail_tts:
                c.status='failed'
            else:
                c.status='completed';c.file_path=os.path.join(self.tmp.name,c.uuid+'.mp3')
                with open(c.file_path,'wb') as f:f.write(b'ID3'+b'0'*100)
            db.session.commit()
            return SimpleNamespace(join=lambda:None)
        def publish(publication,path):
            from podcast_publisher import now_utc,PublishError
            self.publish_calls.append(publication.publishing_id)
            publication.uploaded_at=now_utc();publication.file_size=103
            db.session.commit()
            if self.fail_publish:raise PublishError('Temporary failure')
            publication.podcastpal_episode_id=123;publication.registered_at=now_utc();db.session.commit()
            return publication
        self.patches=[patch.object(batcher.publisher,'list_feeds',return_value={'feeds':[{'id':15,'name':'Daily Bible Audio'}]}),
                      patch.object(batcher,'process_conversion',side_effect=tts),
                      patch.object(batcher.publisher,'publish',side_effect=publish)]
        for p in self.patches:p.start()

    def tearDown(self):
        for p in reversed(self.patches):p.stop()
        # Leave no rows behind: other test modules share the throwaway database
        # and create a user with the same allowlisted email.
        from models import PodcastBatch,PodcastBatchItem,PodcastPublication,Conversion,User
        self.db.session.rollback()
        for model in (PodcastBatchItem,PodcastBatch,PodcastPublication,Conversion):
            self.db.session.query(model).delete()
        self.db.session.query(User).filter(User.id==self.user_id).delete()
        self.db.session.commit()
        self.db.session.remove();self.ctx.pop();self.tmp.cleanup()

    def archive(self,count=2,edit=None,filename='transcripts/reading.txt'):
        from podcast_publisher import utc_naive_to_pacific,now_utc
        script=b'Chapter one. Public domain test text.'
        rows=[]
        for i in range(count):
            dt=utc_naive_to_pacific(now_utc()+timedelta(days=5+i))
            rows.append(dict(date=dt.strftime('%Y-%m-%d'),time_local='05:59',timezone='America/Los_Angeles',feed_id='15',title=f'Test {i}',description='Public domain test',voice='michael',repeat_annually='false',transcript_file=filename,sha256=hashlib.sha256(script).hexdigest()))
        if edit:edit(rows)
        buf=io.StringIO(); w=csv.DictWriter(buf,fieldnames=rows[0].keys());w.writeheader();w.writerows(rows)
        out=io.BytesIO()
        with ZipFile(out,'w') as z:z.writestr('batch_manifest.csv',buf.getvalue());z.writestr(filename,script)
        return out.getvalue()

    def preview(self,raw=None):
        from models import PodcastBatch
        data=self.archive() if raw is None else raw
        resp=self.client.post('/podcast-batch',data={'archive':(io.BytesIO(data),'batch.zip')},content_type='multipart/form-data')
        self.assertEqual(resp.status_code,302,resp.get_data(as_text=True)[:2000]);self.db.session.expire_all()
        return PodcastBatch.query.filter_by(user_id=self.user_id).one().id

    def test_preview_does_not_render_or_publish_and_detail(self):
        id=self.preview(); self.assertEqual(self.tts_calls,[]);self.assertEqual(self.publish_calls,[])
        res=self.client.get('/podcast-batch/'+str(id));self.assertEqual(res.status_code,200);self.assertIn(b'0 of 2 done',res.data)
        # Posting without approval cannot launch the worker.
        with patch.object(self.batcher,'Thread') as mock:
            self.client.post('/podcast-batch/'+str(id),data={});mock.assert_not_called()

    def test_run_two_and_rerun_is_idempotent(self):
        from models import PodcastBatch,PodcastPublication
        id=self.preview();self.batcher.run_batch(id);self.db.session.expire_all()
        job=self.db.session.get(PodcastBatch,id);self.assertEqual(job.status,'complete',job.last_error)
        self.assertEqual(len(self.tts_calls),2);self.assertEqual(len(self.publish_calls),2)
        self.assertEqual(PodcastPublication.query.filter_by(user_id=self.user_id).count(),2)
        self.batcher.run_batch(id);self.assertEqual(len(self.tts_calls),2);self.assertEqual(len(self.publish_calls),2)

    @unittest.skipUnless((TEST_DB or '').startswith('postgresql'),'advisory locks need PostgreSQL')
    def test_advisory_lock_held_elsewhere_blocks_run_and_is_released(self):
        from sqlalchemy import text
        from models import PodcastBatch
        id=self.preview()
        other=self.db.engine.connect().execution_options(isolation_level='AUTOCOMMIT')
        try:
            self.assertTrue(other.execute(text('SELECT pg_try_advisory_lock(:k)'),{'k':self.batcher.BATCH_LOCK_ID}).scalar())
            self.batcher.run_batch(id);self.db.session.expire_all()
            self.assertEqual(self.db.session.get(PodcastBatch,id).status,'preview')
            self.assertEqual(self.tts_calls,[])
        finally:
            other.execute(text('SELECT pg_advisory_unlock(:k)'),{'k':self.batcher.BATCH_LOCK_ID});other.close()
        self.batcher.run_batch(id);self.db.session.expire_all()
        self.assertEqual(self.db.session.get(PodcastBatch,id).status,'complete')

    def test_exact_zip_reupload_reuses_batch(self):
        raw=self.archive();id=self.preview(raw);self.assertEqual(self.preview(raw),id)

    def test_publish_failure_resumes_without_new_tts(self):
        from models import PodcastBatch
        id=self.preview();self.fail_publish=True;self.batcher.run_batch(id);self.db.session.expire_all()
        job=self.db.session.get(PodcastBatch,id);self.assertEqual(job.status,'paused');self.assertEqual(len(self.tts_calls),1)
        self.fail_publish=False;self.batcher.run_batch(id);self.db.session.expire_all()
        self.assertEqual(self.db.session.get(PodcastBatch,id).status,'complete');self.assertEqual(len(self.tts_calls),2)
        self.assertEqual(self.publish_calls[0],self.publish_calls[1]);self.assertEqual(len(self.publish_calls),3)

    def test_failed_tts_requires_explicit_retry(self):
        from models import PodcastBatch
        id=self.preview();self.fail_tts=True;self.batcher.run_batch(id);self.assertEqual(len(self.tts_calls),1)
        self.fail_tts=False;self.batcher.run_batch(id);self.assertEqual(len(self.tts_calls),1)
        self.batcher.run_batch(id,True);self.db.session.expire_all()
        self.assertEqual(self.db.session.get(PodcastBatch,id).status,'complete');self.assertEqual(len(self.tts_calls),3)

    def test_manual_receipt_skipped(self):
        from models import PodcastBatch,PodcastPublication
        from podcast_publisher import now_utc
        id=self.preview();job=self.db.session.get(PodcastBatch,id);i=job.items.order_by(self.batcher.PodcastBatchItem.release_at_utc).first()
        self.db.session.add(PodcastPublication(user_id=self.user_id,conversion_uuid=str(uuid.uuid4()),feed_id=15,feed_name='Daily Bible Audio',title=i.title,description=i.description,release_at_utc=i.release_at_utc,is_scheduled=True,is_recurring=False,object_key='test',media_url='https://audio.example.test/test.mp3',registered_at=now_utc(),podcastpal_episode_id=77));self.db.session.commit()
        self.batcher.run_batch(id);self.db.session.expire_all();job=self.db.session.get(PodcastBatch,id)
        self.assertEqual(job.status,'complete',job.last_error);self.assertEqual(len(self.tts_calls),1)
        self.assertEqual(job.items.filter_by(status='skipped').count(),1)

    def test_conflicting_receipt_stops_before_render(self):
        from models import PodcastBatch,PodcastPublication
        from podcast_publisher import now_utc
        id=self.preview();job=self.db.session.get(PodcastBatch,id);i=job.items.order_by(self.batcher.PodcastBatchItem.release_at_utc).first()
        self.db.session.add(PodcastPublication(user_id=self.user_id,conversion_uuid=str(uuid.uuid4()),feed_id=15,feed_name='Daily Bible Audio',title='Other reading',description='',release_at_utc=i.release_at_utc,is_scheduled=True,is_recurring=False,object_key='test',media_url='https://audio.example.test/test.mp3',registered_at=now_utc(),podcastpal_episode_id=77));self.db.session.commit()
        self.batcher.run_batch(id);self.db.session.expire_all()
        self.assertEqual(self.db.session.get(PodcastBatch,id).status,'paused');self.assertEqual(self.tts_calls,[])

    def test_existing_annual_occurrence_stops_before_render(self):
        from models import PodcastBatch,PodcastPublication
        from podcast_publisher import now_utc,utc_naive_to_pacific,parse_pacific_local
        id=self.preview();job=self.db.session.get(PodcastBatch,id);i=job.items.order_by(self.batcher.PodcastBatchItem.release_at_utc).first()
        wall=utc_naive_to_pacific(i.release_at_utc);last_year=wall.replace(year=wall.year-1).strftime('%Y-%m-%dT%H:%M')
        self.db.session.add(PodcastPublication(user_id=self.user_id,conversion_uuid=str(uuid.uuid4()),feed_id=15,feed_name='Daily Bible Audio',title=i.title,description=i.description,release_at_utc=parse_pacific_local(last_year),is_scheduled=True,is_recurring=True,object_key='test',media_url='https://audio.example.test/test.mp3',registered_at=now_utc(),podcastpal_episode_id=77));self.db.session.commit()
        self.batcher.run_batch(id);self.db.session.expire_all()
        self.assertEqual(self.db.session.get(PodcastBatch,id).status,'paused');self.assertEqual(self.tts_calls,[])

    def test_batch_owned_progress_never_autorenders(self):
        from models import PodcastBatch,Conversion
        id=self.preview();self.fail_tts=True;self.batcher.run_batch(id);self.db.session.expire_all()
        job=self.db.session.get(PodcastBatch,id);item=job.items.order_by(self.batcher.PodcastBatchItem.release_at_utc).first()
        conv=Conversion.query.filter_by(uuid=item.conversion_uuid).one();conv.status='pending';self.db.session.commit()
        with patch('routes.claim_stale_pending_conversion_for_restart') as claim:
            res=self.client.get('/conversion/'+conv.uuid+'/progress');self.assertEqual(res.status_code,200);claim.assert_not_called()

    def test_parse_guards(self):
        for edit in [lambda r:r[0].update(sha256='0'*64),lambda r:r[0].update(timezone='UTC'),lambda r:r[0].update(feed_id='16'),lambda r:r[1].update(date=r[0]['date']),lambda r:r[0].update(voice='onyx'),lambda r:r[0].update(voice='alloy')]:
            with self.assertRaises(self.batcher.ManifestError):self.batcher.parse_archive(self.archive(edit=edit))
        with self.assertRaises(self.batcher.ManifestError):self.batcher.parse_archive(self.archive(filename='transcripts/../escape.txt'))

    def test_new_batches_use_michael_and_need_no_openai_key(self):
        from models import Conversion,PodcastBatch
        self.assertIsNone(self.app.config['OPENAI_API_KEY'])
        id=self.preview();self.batcher.run_batch(id);self.db.session.expire_all()
        job=self.db.session.get(PodcastBatch,id);self.assertEqual(job.status,'complete',job.last_error)
        self.assertEqual(self.tts_voices,['michael','michael'])
        self.assertEqual({c.voice for c in Conversion.query.filter_by(user_id=self.user_id)},{'michael'})

    def test_quality_column_is_optional_and_ignored_but_other_voices_are_rejected(self):
        raw=self.archive(edit=lambda r:[x.update(quality='anything-at-all') for x in r])
        self.assertEqual(len(self.batcher.parse_archive(raw)[1]),2)
        self.assertEqual(len(self.batcher.parse_archive(self.archive())[1]),2)        # no quality column at all
        for voice in ('onyx','alloy','Michael',''):
            with self.assertRaises(self.batcher.ManifestError,msg=voice):
                self.batcher.parse_archive(self.archive(edit=lambda r,v=voice:r[0].update(voice=v)))

    def test_finished_onyx_episodes_are_left_alone(self):
        import os
        from models import Conversion,PodcastBatch,PodcastPublication
        from podcast_publisher import now_utc
        id=self.preview();job=self.db.session.get(PodcastBatch,id)
        first=job.items.order_by(self.batcher.PodcastBatchItem.release_at_utc).first()
        old_mp3=os.path.join(self.tmp.name,'old-onyx.mp3')
        with open(old_mp3,'wb') as f:f.write(b'ID3'+b'0'*50)
        onyx=Conversion(user_id=self.user_id,title=first.title,text=first.script,voice='onyx',tts_model='tts-1',status='completed',progress=100.0,file_path=old_mp3)
        self.db.session.add(onyx);self.db.session.commit()
        self.db.session.add(PodcastPublication(user_id=self.user_id,conversion_uuid=onyx.uuid,feed_id=15,feed_name='Daily Bible Audio',title=first.title,description=first.description,release_at_utc=first.release_at_utc,is_scheduled=True,is_recurring=False,object_key='k',media_url='https://audio.example.test/k.mp3',registered_at=now_utc(),podcastpal_episode_id=88))
        self.db.session.commit();onyx_id=onyx.id
        self.batcher.run_batch(id);self.db.session.expire_all()
        self.assertEqual(self.db.session.get(PodcastBatch,id).status,'complete')
        self.assertEqual(job.items.filter_by(status='skipped').count(),1)
        self.assertEqual(self.tts_voices,['michael'])                      # only the unpublished episode was rendered
        kept=self.db.session.get(Conversion,onyx_id)
        self.assertEqual((kept.voice,kept.status,kept.file_path),('onyx','completed',old_mp3));self.assertTrue(os.path.exists(old_mp3))
        self.assertEqual(Conversion.query.filter_by(user_id=self.user_id,title=first.title).count(),1)   # no Michael copy made

    def test_an_unfinished_onyx_conversion_halts_instead_of_silently_changing_voice(self):
        from models import Conversion,PodcastBatch
        id=self.preview();job=self.db.session.get(PodcastBatch,id)
        first=job.items.order_by(self.batcher.PodcastBatchItem.release_at_utc).first()
        onyx=Conversion(user_id=self.user_id,title=first.title,text=first.script,voice='onyx',tts_model='tts-1',status='completed',progress=100.0)
        self.db.session.add(onyx);self.db.session.commit();first.conversion_uuid=onyx.uuid;self.db.session.commit()
        self.batcher.run_batch(id);self.db.session.expire_all()
        job=self.db.session.get(PodcastBatch,id);self.assertEqual(job.status,'paused');self.assertIn('differ from the manifest',job.last_error)
        self.assertEqual(self.tts_calls,[])

    def test_batch_will_not_start_when_michael_is_unavailable(self):
        from models import PodcastBatch
        id=self.preview();self.app.config['MAC_VOICE_EMAILS']=set()
        self.batcher.run_batch(id);self.db.session.expire_all()
        job=self.db.session.get(PodcastBatch,id);self.assertEqual(job.status,'paused');self.assertIn("Michael isn't available",job.last_error)
        self.assertEqual((self.tts_calls,self.publish_calls),([],[]))

    def test_unauthorized_feed_and_user(self):
        from models import User
        resp=self.client.post('/podcast-batch',data={'archive':(io.BytesIO(self.archive(edit=lambda r:[x.update(feed_id='99') for x in r])),'bad.zip')},content_type='multipart/form-data');self.assertEqual(resp.status_code,200);self.assertIn(b'not available',resp.data)
        batch_id=self.preview();other=User(username=uuid.uuid4().hex,email='other'+uuid.uuid4().hex+'@example.test');self.db.session.add(other);self.db.session.commit()
        with self.client.session_transaction() as s:s['_user_id']=str(other.id)
        self.ctx.pop();self.ctx=self.app.app_context();self.ctx.push()
        with patch.object(self.batcher,'batch_available',return_value=True):
            self.assertEqual(self.client.get('/podcast-batch/'+str(batch_id)).status_code,404)


if __name__=='__main__':unittest.main()
