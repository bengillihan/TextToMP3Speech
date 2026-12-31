"""Review a ZIP manifest and serially render and schedule the authorized batch.

The database retains the exact reviewed manifest, conversion IDs and publication
records. No TTS or R2 operations occur on upload. Restarting a batch skips saved
publications, reuses completed MP3s and reuses existing publishing IDs. A separate
approval is required before regenerating failed/interrupted audio.
"""
import csv
import hashlib
import io
import logging
import os
from datetime import datetime
from pathlib import PurePosixPath
from threading import Lock, Thread
from zipfile import BadZipFile, ZipFile

from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileRequired
from sqlalchemy import text as sql_text
from sqlalchemy.exc import IntegrityError
from wtforms import BooleanField, SubmitField
from wtforms.validators import DataRequired

from app import app, db
from models import (Conversion, PodcastBatch, PodcastBatchItem, PodcastPublication,
                    TTS_MODEL_FAST, User)
import mac_voice
import podcast_publisher as publisher
from tts_converter import process_conversion

logger = logging.getLogger(__name__)
MAX_ARCHIVE = 5 * 1024 * 1024
MAX_UNCOMPRESSED = 12 * 1024 * 1024
MAX_ENTRIES = 400
BATCH_LOCK_ID = 483770515  # session-level PG advisory lock, shared by all web workers
_worker_lock = Lock()


class ManifestError(ValueError):
    pass


class UploadForm(FlaskForm):
    archive = FileField('ZIP manifest and transcripts', validators=[FileRequired()])
    submit = SubmitField('Preview batch')


# Batches saved before this moment were planned for the old Onyx importer (Jan 6 2027 00:00 Pacific,
# the day Michael replaces the OpenAI voices). Starting one would change its voice, so it needs an
# explicit approval. No database change: the signal is created_at plus the voices of linked conversions.
LEGACY_BATCH_CUTOFF = datetime(2027, 1, 6, 8, 0)      # UTC

VOICE_CHANGE_WARNING = ('This batch was saved before Michael became the voice, so its episodes were planned for Onyx. '
                        'Starting it would read the remaining episodes in Michael instead. '
                        'Tick "I approve the voice change" to continue.')


def voice_change_needs_approval(batch):
    """True for a saved batch from the old Onyx importer that hasn't yet been approved for Michael.

    Legacy: created before the cutoff, or any item is linked to a conversion that isn't Michael.
    Already approved: some item is linked to a Michael conversion (only an approved run makes one).
    """
    if batch.status == 'complete':
        return False
    uuids = [u for (u,) in batch.items.with_entities(PodcastBatchItem.conversion_uuid)
             .filter(PodcastBatchItem.conversion_uuid.isnot(None)).all()]
    voices = {v for (v,) in Conversion.query.with_entities(Conversion.voice)
              .filter(Conversion.user_id == batch.user_id, Conversion.uuid.in_(uuids)).all()} if uuids else set()
    if mac_voice.MICHAEL in voices:
        return False
    return batch.created_at < LEGACY_BATCH_CUTOFF or bool(voices)


class StartForm(FlaskForm):
    approve_public = BooleanField('I reviewed the feed and approve link-accessible audio and TTS usage', validators=[DataRequired()])
    approve_voice_change = BooleanField('I approve the voice change: read the remaining episodes in Michael instead of Onyx')
    regenerate = BooleanField('Allow retry of a failed or interrupted conversion (may incur additional TTS usage)')
    submit = SubmitField('Start / resume')


def batch_available(user):
    return app.config.get('PODCAST_BATCH_ENABLED', False) and publisher.publishing_available_for(user)


def parse_archive(raw):
    """Read only named members; never extract to filesystem or trust ZIP paths."""
    if not raw or len(raw) > MAX_ARCHIVE:
        raise ManifestError('ZIP must be nonempty and no larger than 5 MB.')
    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if len(names) > MAX_ENTRIES + 4 or len(set(names)) != len(names):
                raise ManifestError('Too many or duplicate archive members.')
            if sum(info.file_size for info in infos) > MAX_UNCOMPRESSED:
                raise ManifestError('Expanded archive exceeds 12 MB.')
            for name in names:
                p = PurePosixPath(name)
                if p.is_absolute() or '..' in p.parts or '\\' in name:
                    raise ManifestError('Invalid archive member path.')
            try:
                manifest = archive.read('batch_manifest.csv').decode('utf-8-sig')
            except KeyError:
                raise ManifestError('Missing batch_manifest.csv.') from None
            reader = csv.DictReader(io.StringIO(manifest))
            required = {'date','time_local','timezone','feed_id','title','description','voice','repeat_annually','transcript_file','sha256'}  # 'quality' is optional and ignored
            if not reader.fieldnames or not required.issubset(reader.fieldnames):
                raise ManifestError('Manifest is missing required columns.')
            if len(set(reader.fieldnames)) != len(reader.fieldnames):
                raise ManifestError('Manifest contains duplicate columns.')
            rows, release_dates, feed_ids = [], set(), set()
            for line, row in enumerate(reader, 2):
                if len(rows) >= MAX_ENTRIES:
                    raise ManifestError('Maximum 400 episodes per batch.')
                if None in row or any(row.get(key) is None for key in required):
                    raise ManifestError(f'Row {line}: invalid column count.')
                try:
                    feed_id = int(row['feed_id'])
                    if feed_id <= 0 or row['timezone'] != 'America/Los_Angeles':
                        raise ValueError()
                    release = publisher.parse_pacific_local(row['date']+'T'+row['time_local'])
                    if row['voice'] != mac_voice.MICHAEL:
                        raise ManifestError(f"Row {line}: new batches are read by the voice 'michael' (the quality column is ignored).")
                    if row['repeat_annually'].lower() not in ('true','false'):
                        raise ValueError()
                    if release in release_dates:
                        raise ManifestError(f'Row {line}: duplicate release time.')
                    title, description = row['title'].strip(), row['description'].strip()
                    if not title or len(title)>200 or len(description)>4000:
                        raise ValueError()
                    filename = row['transcript_file']
                    if not filename.startswith('transcripts/') or not filename.endswith('.txt'):
                        raise ValueError()
                    source = archive.read(filename)
                    digest = hashlib.sha256(source).hexdigest()
                    if digest != row['sha256'].lower():
                        raise ManifestError(f'Row {line}: transcript checksum mismatch.')
                    script = source.decode('utf-8')
                    if not script.strip() or len(script)>100000:
                        raise ValueError()
                except (KeyError, UnicodeError, ValueError) as exc:
                    if isinstance(exc, ManifestError):
                        raise
                    raise ManifestError(f'Row {line}: invalid metadata or transcript.') from None
                release_dates.add(release)
                feed_ids.add(feed_id)
                rows.append(dict(title=title, description=description, script=script,
                                 script_hash=digest, release_at_utc=release,
                                 is_recurring=row['repeat_annually'].lower()=='true'))
            if not rows or len(feed_ids)!=1:
                raise ManifestError('A batch must contain episodes for exactly one existing feed.')
            return next(iter(feed_ids)), sorted(rows,key=lambda r:r['release_at_utc'])
    except (BadZipFile, UnicodeError, RuntimeError, csv.Error, NotImplementedError, OSError) as exc:
        raise ManifestError('Cannot read the ZIP manifest.') from exc


def feed_for(feed_id):
    return next((f for f in publisher.list_feeds()['feeds'] if f['id']==feed_id), None)


def require_batch():
    if not batch_available(current_user):
        abort(404)


def owned_batch(batch_id):
    return PodcastBatch.query.filter_by(id=batch_id,user_id=current_user.id).first_or_404()


@app.route('/podcast-batch', methods=['GET','POST'])
@login_required
def podcast_batch_page():
    require_batch()
    if request.content_length and request.content_length > MAX_ARCHIVE + 256*1024:
        abort(413)
    form = UploadForm()
    if form.validate_on_submit():
        try:
            raw = form.archive.data.stream.read(MAX_ARCHIVE+1)
            feed_id, rows = parse_archive(raw)
            feed = feed_for(feed_id)
            if not feed:
                raise ManifestError('Manifest targets a feed not available to this account.')
            # Raw ZIP digest is for exact upload retries, not the authoritative episode dedupe.
            manifest_hash = hashlib.sha256(raw).hexdigest()
            existing = PodcastBatch.query.filter_by(user_id=current_user.id,manifest_hash=manifest_hash).first()
            if existing:
                return redirect(url_for('podcast_batch_detail',batch_id=existing.id))
            batch = PodcastBatch(user_id=current_user.id,manifest_hash=manifest_hash,feed_id=feed_id,feed_name=feed['name'][:200])
            db.session.add(batch)
            db.session.flush()
            for row in rows:
                db.session.add(PodcastBatchItem(batch_id=batch.id,**row))
            db.session.commit()
            return redirect(url_for('podcast_batch_detail',batch_id=batch.id))
        except (ManifestError,publisher.PublishError) as exc:
            db.session.rollback()
            flash(str(exc),'danger')
        except IntegrityError:
            db.session.rollback()
            existing = PodcastBatch.query.filter_by(user_id=current_user.id,manifest_hash=manifest_hash).first()
            if existing:
                return redirect(url_for('podcast_batch_detail',batch_id=existing.id))
            flash('Unable to save batch preview. Try again.','danger')
    batches = PodcastBatch.query.filter_by(user_id=current_user.id).order_by(PodcastBatch.id.desc()).limit(25).all()
    return render_template('podcast_batch.html', form=form,batches=batches,batch=None)


@app.route('/podcast-batch/<int:batch_id>',methods=['GET','POST'])
@login_required
def podcast_batch_detail(batch_id):
    require_batch()
    batch = owned_batch(batch_id)
    form = StartForm()
    if request.method=='POST':
        if request.form.get('action')=='pause':
            if not FlaskForm().validate_on_submit():
                abort(400)
            batch.pause_requested=True
            db.session.commit()
            flash('Pause requested. The current episode may finish; no new one will start.','info')
            return redirect(url_for('podcast_batch_detail',batch_id=batch_id))
        if form.validate_on_submit():
            # Never mutate credentials, storage or production feeds; the worker rechecks permissions.
            if batch.status != 'complete' and voice_change_needs_approval(batch) and not form.approve_voice_change.data:
                flash('Not started. ' + VOICE_CHANGE_WARNING, 'warning')
            elif batch.status != 'complete':
                Thread(target=run_batch,args=(batch.id,bool(form.regenerate.data),bool(form.approve_voice_change.data)),daemon=True).start()
                flash('Batch start requested. Refresh this page for progress.','info')
            return redirect(url_for('podcast_batch_detail',batch_id=batch_id))
    items = batch.items.order_by(PodcastBatchItem.release_at_utc).all()
    return render_template('podcast_batch.html',form=form,batch=batch,items=items,voice_change=voice_change_needs_approval(batch),warning=VOICE_CHANGE_WARNING,
                           total_chars=sum(len(i.script) for i in items),to_pacific=publisher.utc_naive_to_pacific)


def existing_publication(batch,item):
    """Fail closed if a conflicting known publication occupies this feed/time."""
    pubs = PodcastPublication.query.filter_by(user_id=batch.user_id,feed_id=batch.feed_id,release_at_utc=item.release_at_utc).all()
    # An annual episode from a previous year also occupies the same Pacific
    # month/day/time. Never create a second occurrence to replace it.
    target_wall=publisher.utc_naive_to_pacific(item.release_at_utc).strftime('%m-%d %H:%M')
    recurring=PodcastPublication.query.filter_by(user_id=batch.user_id,feed_id=batch.feed_id,is_recurring=True).all()
    for annual in recurring:
        if annual.release_at_utc!=item.release_at_utc and publisher.utc_naive_to_pacific(annual.release_at_utc).strftime('%m-%d %H:%M')==target_wall:
            raise ManifestError('An existing annual publication occupies this month, day and time; review the feed.')
    if len(pubs)>1:
        raise ManifestError('More than one existing publication occupies this release; review the feed.')
    if pubs:
        pub=pubs[0]
        if pub.title != item.title or pub.is_recurring != item.is_recurring or pub.description != item.description:
            raise ManifestError('An existing publication has different metadata at this release time.')
        return pub
    return None


def complete_item(batch,item,regenerate):
    # The worker owns the serialization lock. Check existing receipts first, including
    # manually scheduled recordings and R2-uploaded rows, before any paid conversion.
    pub=existing_publication(batch,item)
    if pub and pub.is_published:
        item.last_error=None
        item.podcastpal_episode_id=pub.podcastpal_episode_id
        item.status='skipped'
        db.session.commit()
        return
    if item.release_at_utc <= publisher.now_utc():
        raise ManifestError('Release time has passed; no automatic rescheduling.')
    if pub and pub.uploaded_at:
        publisher.publish(pub,None)
        item.last_error=None
        item.podcastpal_episode_id=pub.podcastpal_episode_id
        item.status='published'
        db.session.commit()
        return
    # Keep a stable conversion identity in the persisted item before invoking TTS.
    conv = None
    if item.conversion_uuid or pub:
        conv=Conversion.query.filter_by(user_id=batch.user_id,uuid=(item.conversion_uuid or pub.conversion_uuid)).first()
        if not conv:
            raise ManifestError('Existing conversion is missing; review before creating another.')
    else:
        candidates=Conversion.query.filter_by(user_id=batch.user_id,title=item.title).all()
        if candidates:
            exact=[c for c in candidates if c.text==item.script and c.voice==mac_voice.MICHAEL]
            if len(exact)!=1:
                raise ManifestError('Existing title is ambiguous or has different transcript; review conversions.')
            conv=exact[0]
    fresh=conv is None
    if conv and not item.conversion_uuid and conv.status!='completed':
        raise ManifestError('An existing manual conversion is unfinished; let it complete before starting this batch.')
    if conv and conv.status=='processing' and (not item.conversion_uuid or not regenerate):
        raise ManifestError('Existing conversion is marked processing; review it and explicitly approve interrupted-audio retry.')
    if fresh:
        conv=Conversion(user_id=batch.user_id,title=item.title,text=item.script,voice=mac_voice.MICHAEL,tts_model=TTS_MODEL_FAST,status='pending')  # the model field is unused for Michael
        db.session.add(conv)
        db.session.flush()
    elif conv.text!=item.script or conv.voice!=mac_voice.MICHAEL:
        raise ManifestError('Existing conversion settings or text differ from the manifest.')
    item.conversion_uuid=conv.uuid
    item.status='processing'
    db.session.commit()
    if conv.status!='completed' or not conv.file_path or not os.path.isfile(conv.file_path):
        if not fresh and not regenerate:
            raise ManifestError('Previous conversion failed, was interrupted or has no local MP3. Review and approve regeneration explicitly.')
        # One conversion at a time. The existing TTS worker keeps its own app context.
        conv.status='pending'
        db.session.commit()
        conv_id,batch_id,item_id=conv.id,batch.id,item.id
        pub_id=pub.id if pub else None
        db.session.remove()
        process_conversion(conv_id).join()
        conv=db.session.get(Conversion,conv_id)
        batch=db.session.get(PodcastBatch,batch_id)
        item=db.session.get(PodcastBatchItem,item_id)
        pub=db.session.get(PodcastPublication,pub_id) if pub_id else None
        if conv.status!='completed' or not conv.file_path or not os.path.isfile(conv.file_path):
            raise ManifestError('Audio conversion did not complete. Review My Conversions before retrying.')
    if publisher.now_utc() >= item.release_at_utc:
        raise ManifestError('Release time passed while rendering; review before publishing.')
    pub=pub or PodcastPublication.query.filter_by(conversion_uuid=conv.uuid,feed_id=batch.feed_id).first()
    if pub:
        if pub.title!=item.title or pub.release_at_utc!=item.release_at_utc or pub.user_id!=batch.user_id or pub.is_recurring!=item.is_recurring:
            raise ManifestError('Publication metadata conflicts with this batch.')
    else:
        import uuid
        publishing_id=str(uuid.uuid4())
        key=publisher.make_object_key(publishing_id)
        pub=PodcastPublication(user_id=batch.user_id,conversion_uuid=conv.uuid,feed_id=batch.feed_id,
            feed_name=batch.feed_name,title=item.title,description=item.description,release_at_utc=item.release_at_utc,
            is_scheduled=True,is_recurring=item.is_recurring,publishing_id=publishing_id,object_key=key,media_url=publisher.media_url_for_key(key))
        db.session.add(pub)
        db.session.commit()
    publisher.publish(pub,conv.file_path)
    item.podcastpal_episode_id=pub.podcastpal_episode_id
    item.status='published'
    item.last_error=None
    db.session.commit()


def run_batch(batch_id,regenerate=False,voice_change_approved=False):
    """Serial runner survives page closure; explicit resume after restart.

    PostgreSQL session lock prevents duplicate work across Gunicorn workers or
    overlapping batches. Local lock also handles SQLite tests. No new work after
    a failure; the already-completed prefix remains committed.
    """
    if not _worker_lock.acquire(blocking=False):
        return
    try:
        with app.app_context():
            conn=None
            locked=False
            item_id=None
            try:
                if db.engine.dialect.name=='postgresql':
                    conn=db.engine.connect().execution_options(isolation_level='AUTOCOMMIT')
                    locked=conn.execute(sql_text('SELECT pg_try_advisory_lock(:k)'),{'k':BATCH_LOCK_ID}).scalar()
                    if not locked:
                        return
                batch=db.session.get(PodcastBatch,batch_id)
                if not batch or batch.status=='complete':
                    return
                if not batch_available(db.session.get(User,batch.user_id)) or not feed_for(batch.feed_id):
                    raise ManifestError('Batch publishing or target feed no longer available.')
                if not mac_voice.allowed_for(db.session.get(User,batch.user_id)):
                    raise ManifestError("Michael isn't available for this account, so nothing was rendered. Check the MAC_VOICE settings.")
                if not voice_change_approved and voice_change_needs_approval(batch):
                    raise ManifestError(VOICE_CHANGE_WARNING)
                batch.status='running'
                batch.pause_requested=False
                batch.last_error=None
                db.session.commit()
                ids=[i.id for i in batch.items.order_by(PodcastBatchItem.release_at_utc).all() if i.status not in ('published','skipped')]
                for item_id in ids:
                    db.session.remove()
                    batch=db.session.get(PodcastBatch,batch_id)
                    if batch.pause_requested:
                        batch.status='paused'
                        db.session.commit()
                        return
                    if not batch_available(db.session.get(User,batch.user_id)):
                        raise ManifestError('Batch publishing permission was withdrawn.')
                    item=db.session.get(PodcastBatchItem,item_id)
                    item.last_error=None
                    complete_item(batch,item,regenerate)
                db.session.remove()
                batch=db.session.get(PodcastBatch,batch_id)
                batch.status='complete'
                db.session.commit()
            except Exception as exc:
                db.session.rollback()
                # Only show known, intentionally safe error messages.
                error=str(exc) if isinstance(exc,(ManifestError,publisher.PublishError)) else 'Unexpected batch error; inspect deployment logs.'
                if not isinstance(exc,(ManifestError,publisher.PublishError)):
                    logger.error('Batch %s failed: %s',batch_id,type(exc).__name__)
                batch=db.session.get(PodcastBatch,batch_id)
                if batch:
                    batch.status='paused'
                    batch.last_error=error
                    if item_id:
                        item=db.session.get(PodcastBatchItem,item_id)
                        if item:
                            item.status='blocked'
                            item.last_error=error
                    db.session.commit()
            finally:
                if conn is not None:
                    if locked:
                        conn.execute(sql_text('SELECT pg_advisory_unlock(:k)'),{'k':BATCH_LOCK_ID})
                    conn.close()
    finally:
        _worker_lock.release()
