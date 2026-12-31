"""Owner-only cleanup of generated audio files on the Railway volume.

/admin/audio-cleanup shows a dry-run for one Pacific-time day (default: today):
which audio files were created that day and which would be kept and why. Pressing
"Delete" recomputes the plan on the server, but removes only files that were in the preview
you confirmed (the page carries a signed list of them) and are still eligible right now.
A file the preview didn't show is never deleted, and a previewed file that has changed or
become ineligible is skipped. A missing or tampered list deletes nothing.

* Only the owner (an address in PODCAST_PUBLISHER_EMAILS) can open it; everyone else gets a 404.
* Deleting a conversion's MP3 also clears its file_path, exactly like the app's own cleanup,
  so the conversion shows "not ready for download" instead of being re-rendered with OpenAI.
  Conversion rows, logs, podcast records and R2/PodcastPal audio are never touched.
* Refuses to run at all while any conversion is pending or processing (it names them, so a stuck one
  can be cancelled), and checks again immediately before deleting.
* Only folders that this cleanup itself emptied are removed; other empty folders are left alone.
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
from itsdangerous import BadData, URLSafeTimedSerializer
from wtforms import BooleanField, DateField, HiddenField, SubmitField
from wtforms.validators import Optional

from app import app, db
from models import Conversion, PodcastPublication

logger = logging.getLogger(__name__)
PACIFIC = ZoneInfo('America/Los_Angeles')
RECENT_SECONDS = 600
TOKEN_MAX_AGE = 3600            # a preview can be confirmed for one hour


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


class CleanupBlocked(Exception):
    """Raised when a conversion is pending or processing; carries the names to show."""

    def __init__(self, blockers):
        super().__init__('; '.join(blockers))
        self.blockers = blockers


def blocking_conversions(now=None):
    """Every conversion that is pending or processing, named so a stuck one can be cleared."""
    now = datetime.utcnow() if now is None else now
    rows = Conversion.query.filter(Conversion.status.in_(('pending', 'processing'))).order_by(Conversion.id).all()
    out = []
    for conv in rows:
        stamp = conv.updated_at or conv.created_at
        minutes = int((now - stamp).total_seconds() // 60) if stamp else None
        age = f', last update {minutes} min ago' if minutes is not None else ''
        out.append(f'#{conv.id} "{(conv.title or "")[:60]}" ({conv.status}{age})')
    return out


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


def _serializer():
    return URLSafeTimedSerializer(app.secret_key, salt='audio-cleanup-preview')


def _root():
    return os.path.realpath(app.config['AUDIO_STORAGE_PATH'])


def _entry_key(conv_id, path, mtime):
    return [conv_id, os.path.relpath(path, _root()), round(mtime, 3)]


def make_token(plan, include_keep):
    """Signed record of exactly the files the preview listed (and the day / checkbox it used)."""
    files = [_entry_key(cid, path, os.path.getmtime(path)) for cid, path, _size, _label in plan.delete
             if os.path.exists(path)]
    return _serializer().dumps({'day': plan.day.isoformat(), 'keep': bool(include_keep), 'files': files})


class BadToken(Exception):
    pass


def confirmed_plan(token, now=None):
    """Rebuild the plan now and narrow it to what the confirmed preview listed.

    Returns (plan, skipped, unshown): files left out because they changed or are no longer
    eligible, and files that would qualify now but weren't in the preview (never deleted).
    Raises BadToken if the token is missing, forged or too old.
    """
    try:
        data = _serializer().loads(token or '', max_age=TOKEN_MAX_AGE)
        day = date.fromisoformat(data['day'])
        include_keep = bool(data['keep'])
        approved = {(f[0], f[1], f[2]) for f in data['files']}
    except (BadData, KeyError, TypeError, ValueError, IndexError):
        raise BadToken('This preview is missing, damaged or too old. Open the preview again.')
    current = build_plan(day, include_keep=include_keep, now=now)
    plan = Plan(day=day)
    seen = set()
    unshown = 0
    for entry in current.delete:
        cid, path, size, _label = entry
        try:
            key = tuple(_entry_key(cid, path, os.path.getmtime(path)))
        except OSError:
            continue
        if key in approved:
            plan.delete.append(entry)
            plan.bytes += size
            seen.add(key)
        else:
            unshown += 1
    return plan, len(approved) - len(seen), unshown


def execute_plan(plan):
    """Delete the planned files. Returns (files removed, bytes freed).

    Re-checks for running conversions immediately before the first deletion and raises
    CleanupBlocked (deleting nothing) if there is one.
    """
    blockers = blocking_conversions()
    if blockers:
        raise CleanupBlocked(blockers)
    root = _root()
    removed = freed = 0
    cleared = []
    touched = set()                      # folders we took a file out of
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
        touched.add(os.path.dirname(path))
        if conv_id is not None:
            cleared.append(conv_id)
    if cleared:
        Conversion.query.filter(Conversion.id.in_(cleared)).update({Conversion.file_path: None}, synchronize_session=False)
        db.session.commit()
    # Remove only folders this cleanup emptied: the folders we deleted from, then any
    # parent that became empty as a result. Never the root, never a folder we didn't touch.
    for folder in sorted(touched, key=len, reverse=True):
        while folder != root and _inside(root, folder):
            try:
                os.rmdir(folder)         # succeeds only when empty
            except OSError:
                break
            folder = os.path.dirname(folder)
    logger.info('Audio cleanup removed %s files (%.1f MB) for %s', removed, freed / 1048576, plan.day)
    return removed, freed


class CleanupForm(FlaskForm):
    day = DateField('Day (Pacific time)', validators=[Optional()], format='%Y-%m-%d')
    plan_token = HiddenField()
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
        # The day and the checkbox come from the signed preview, never from the posted form.
        if not form.validate_on_submit():
            flash('The page expired. Open the preview again.', 'danger')
            return redirect(url_for('audio_cleanup_page'))
        try:
            plan, skipped, unshown = confirmed_plan(form.plan_token.data)
        except BadToken as bad:
            flash(f'Nothing was deleted. {bad}', 'danger')
            return redirect(url_for('audio_cleanup_page'))
        back = url_for('audio_cleanup_page', day=plan.day.isoformat())
        if not form.confirm.data:
            flash('Tick the confirmation box to delete.', 'warning')
            return redirect(back)
        try:
            removed, freed = execute_plan(plan)
            note = f'Deleted {removed} files ({freed / 1048576:.1f} MB).'
            if skipped:
                note += f' Skipped {skipped} previewed files that changed or are no longer eligible.'
            if unshown:
                note += f' Left {unshown} files alone that were not in the preview.'
            flash(note, 'success')
        except CleanupBlocked as blocked:
            flash('Nothing was deleted. A conversion is still running: ' + '; '.join(blocked.blockers), 'danger')
        return redirect(back)
    try:
        day = datetime.strptime(request.args.get('day', ''), '%Y-%m-%d').date()
    except ValueError:
        day = pacific_today()
    include_keep = bool(request.args.get('include_keep'))
    form.day.data, form.include_keep.data = day, include_keep
    plan = build_plan(day, include_keep=include_keep)
    form.plan_token.data = make_token(plan, include_keep)      # rendered by form.hidden_tag()
    return render_template('audio_cleanup.html', form=form, plan=plan, megabytes=plan.bytes / 1048576,
                           blockers=blocking_conversions())
