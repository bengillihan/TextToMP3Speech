"""Owner-only cleanup of generated audio files on the Railway volume.

/admin/audio-cleanup shows a dry-run for one Pacific-time day (default: today):
which audio files were created that day and which would be kept and why. Pressing
"Delete" recomputes the plan on the server and removes those files.

* Only the owner (an address in PODCAST_PUBLISHER_EMAILS) can open it; everyone else gets a 404.
* Deleting a conversion's MP3 also clears its file_path, exactly like the app's own cleanup,
  so the conversion shows "not ready for download" instead of being re-rendered with OpenAI.
  Conversion rows, logs, podcast records and R2/PodcastPal audio are never touched.
* Kept, with a reason: conversions still pending/processing, files written in the last 10
  minutes, files whose podcast publication hasn't reached PodcastPal yet (a retry needs them),
  conversions marked "Keep until I delete it" (unless ticked), symlinks, and anything outside
  the audio folder.
* Files in the audio folder that no conversion points at (leftover work folders) are removed too,
  once they are 10 minutes old.
"""
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from wtforms import BooleanField, DateField, SubmitField
from wtforms.validators import DataRequired, Optional

from app import app, db
from models import Conversion, PodcastPublication

logger = logging.getLogger(__name__)
PACIFIC = ZoneInfo('America/Los_Angeles')
RECENT_SECONDS = 600


def is_owner(user):
    return bool(user is not None and getattr(user, 'is_authenticated', False)
                and (getattr(user, 'email', '') or '').lower() in app.config.get('PODCAST_PUBLISHER_EMAILS', ()))


def pacific_today():
    return datetime.now(PACIFIC).date()


def day_window(day):
    """Epoch seconds [start, end) of a Pacific calendar day (DST-safe)."""
    start = datetime(day.year, day.month, day.day, tzinfo=PACIFIC)
    nxt = day + timedelta(days=1)
    return start.timestamp(), datetime(nxt.year, nxt.month, nxt.day, tzinfo=PACIFIC).timestamp()


@dataclass
class Plan:
    day: date
    delete: list = field(default_factory=list)      # (conversion_id | None, path, size, label)
    kept: list = field(default_factory=list)        # (label, reason)
    bytes: int = 0

    @property
    def conversion_files(self):
        return [d for d in self.delete if d[0] is not None]

    @property
    def orphan_files(self):
        return [d for d in self.delete if d[0] is None]


def _inside(root, path):
    return os.path.commonpath([root, path]) == root


def build_plan(day, include_keep=False, now=None):
    root = os.path.realpath(app.config['AUDIO_STORAGE_PATH'])
    start, end = day_window(day)
    now = time.time() if now is None else now
    plan = Plan(day=day)
    referenced = set()

    unfinished = {
        row.conversion_uuid for row in
        PodcastPublication.query.with_entities(PodcastPublication.conversion_uuid)
        .filter(PodcastPublication.registered_at.is_(None)).all()
    }
    for conv in Conversion.query.filter(Conversion.file_path.isnot(None)).all():
        path = conv.file_path
        real = os.path.realpath(path)
        referenced.add(real)
        if os.path.islink(path) or not os.path.isfile(real):
            continue
        mtime = os.path.getmtime(real)
        if not (start <= mtime < end):
            continue
        label = f'{conv.title[:60]} (#{conv.id})'
        if not _inside(root, real):
            plan.kept.append((label, 'outside the audio folder'))
        elif conv.status in ('pending', 'processing'):
            plan.kept.append((label, 'conversion still running'))
        elif now - mtime < RECENT_SECONDS:
            plan.kept.append((label, 'written in the last 10 minutes'))
        elif conv.uuid in unfinished:
            plan.kept.append((label, 'podcast publication not finished (a retry needs the file)'))
        elif conv.keep_forever and not include_keep:
            plan.kept.append((label, 'marked "Keep until I delete it"'))
        else:
            size = os.path.getsize(real)
            plan.delete.append((conv.id, real, size, label))
            plan.bytes += size

    for folder, dirs, files in os.walk(root, followlinks=False):
        for name in files:
            path = os.path.join(folder, name)
            if os.path.islink(path) or os.path.realpath(path) in referenced:
                continue
            mtime = os.path.getmtime(path)
            if not (start <= mtime < end) or now - mtime < RECENT_SECONDS:
                continue
            size = os.path.getsize(path)
            plan.delete.append((None, path, size, os.path.relpath(path, root)))
            plan.bytes += size
    return plan


def execute_plan(plan):
    """Delete the planned files. Returns (files removed, bytes freed)."""
    root = os.path.realpath(app.config['AUDIO_STORAGE_PATH'])
    removed = freed = 0
    cleared = []
    for conv_id, path, size, _label in plan.delete:
        if not _inside(root, os.path.realpath(path)) or os.path.islink(path):
            continue
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.error('Audio cleanup could not remove a file: %s', type(exc).__name__)
            continue
        removed += 1
        freed += size
        if conv_id is not None:
            cleared.append(conv_id)
    if cleared:
        Conversion.query.filter(Conversion.id.in_(cleared)).update({Conversion.file_path: None}, synchronize_session=False)
        db.session.commit()
    for folder, _dirs, _files in os.walk(root, topdown=False, followlinks=False):
        if folder != root:
            try:
                os.rmdir(folder)        # only succeeds when empty
            except OSError:
                pass
    logger.info('Audio cleanup removed %s files (%.1f MB) for %s', removed, freed / 1048576, plan.day)
    return removed, freed


class CleanupForm(FlaskForm):
    day = DateField('Day (Pacific time)', validators=[DataRequired()], format='%Y-%m-%d')
    include_keep = BooleanField('Also delete conversions marked "Keep until I delete it"')
    confirm = BooleanField('I understand this permanently deletes these files from the server', validators=[Optional()])
    submit = SubmitField('Delete these files')


def _owner_only():
    if not is_owner(current_user):
        abort(404)


@app.route('/admin/audio-cleanup', methods=['GET', 'POST'])
@login_required
def audio_cleanup_page():
    _owner_only()
    form = CleanupForm()
    if request.method == 'POST':
        if form.validate_on_submit():
            plan = build_plan(form.day.data, include_keep=bool(form.include_keep.data))
            if not form.confirm.data:
                flash('Tick the confirmation box to delete.', 'warning')
            else:
                removed, freed = execute_plan(plan)
                flash(f'Deleted {removed} files ({freed / 1048576:.1f} MB).', 'success')
            return redirect(url_for('audio_cleanup_page', day=form.day.data.isoformat(),
                                    include_keep='1' if form.include_keep.data else ''))
        flash('Pick a valid day.', 'danger')
    try:
        day = datetime.strptime(request.args.get('day', ''), '%Y-%m-%d').date()
    except ValueError:
        day = pacific_today()
    include_keep = bool(request.args.get('include_keep'))
    form.day.data, form.include_keep.data = day, include_keep
    plan = build_plan(day, include_keep=include_keep)
    return render_template('audio_cleanup.html', form=form, plan=plan, megabytes=plan.bytes / 1048576)
