"""Publish an already-generated MP3 to Cloudflare R2 and register it in PodcastPal.

Flow (``publish``) is a two-step, resumable state machine stored on a
``PodcastPublication`` row:

1. Upload the MP3 to R2 under a stable key derived from the publishing id.
   Recorded as ``uploaded_at``. Never repeated once recorded.
2. Register the episode with PodcastPal using the publishing id as the
   idempotency key. Recorded as ``registered_at`` only after PodcastPal answers
   that it saved the episode.

If step 2 fails the row stays ``uploaded``; ``publish`` can be called again and
will only redo step 2 (no TTS, no second upload, no duplicate episode).

R2 write credentials and the PodcastPal token are read from the server
environment and are never rendered to the browser or logged.
"""
import logging
import os
import re
from datetime import datetime
from urllib.parse import urlparse

import pytz
import requests

from app import app, db

logger = logging.getLogger(__name__)

PACIFIC = pytz.timezone('America/Los_Angeles')
MAX_TITLE_LENGTH = 200  # PodcastPal's Episode.title column
R2_CACHE_CONTROL = 'public, max-age=31536000, immutable'
PODCASTPAL_TIMEOUT = (5, 30)
DEFAULT_FEED_RETENTION_DAYS = 30
MAX_FEED_RETENTION_DAYS = 3650


class PublishError(Exception):
    """An error whose message is safe to show to the signed-in user."""


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def _is_https_or_local(url):
    parsed = urlparse(url)
    if parsed.scheme == 'https' and parsed.hostname:
        return True
    return parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1')


def missing_configuration():
    """Names of required settings that are unset/invalid (never their values)."""
    cfg = app.config
    missing = []
    if not cfg.get('PODCAST_PUBLISHER_EMAILS'):
        missing.append('PODCAST_PUBLISHER_EMAILS')
    if not cfg.get('PODCASTPAL_BASE_URL') or not _is_https_or_local(cfg['PODCASTPAL_BASE_URL']):
        missing.append('PODCASTPAL_BASE_URL')
    if not cfg.get('PODCASTPAL_API_TOKEN'):
        missing.append('PODCASTPAL_API_TOKEN')
    if not (cfg.get('R2_ACCOUNT_ID') or cfg.get('R2_ENDPOINT_URL')):
        missing.append('R2_ACCOUNT_ID')
    for name in ('R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY', 'R2_BUCKET'):
        if not cfg.get(name):
            missing.append(name)
    media = cfg.get('R2_MEDIA_BASE_URL')
    if not media or urlparse(media).scheme != 'https' or not urlparse(media).hostname:
        missing.append('R2_MEDIA_BASE_URL')
    return missing


def publishing_available_for(user):
    """True when the feature is on, fully configured, and ``user`` is allowed."""
    if not app.config.get('PODCAST_PUBLISHING_ENABLED'):
        return False
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if missing_configuration():
        return False
    return (user.email or '').lower() in app.config['PODCAST_PUBLISHER_EMAILS']


# --------------------------------------------------------------------------
# Time handling
# --------------------------------------------------------------------------

def now_utc():
    return datetime.utcnow()


def parse_pacific_local(value):
    """Parse an HTML datetime-local value as America/Los_Angeles wall time.

    Returns a naive UTC datetime. Raises ValueError for malformed values and
    for wall times that do not exist or are ambiguous (DST transitions).
    """
    naive = datetime.strptime(value.strip(), '%Y-%m-%dT%H:%M')
    try:
        local = PACIFIC.localize(naive, is_dst=None)
    except (pytz.NonExistentTimeError, pytz.AmbiguousTimeError):
        raise ValueError('That time falls on a daylight-saving change; pick another minute.')
    return local.astimezone(pytz.utc).replace(tzinfo=None)


def utc_naive_to_pacific(dt):
    return pytz.utc.localize(dt).astimezone(PACIFIC)


def release_at_iso(publication):
    """ISO 8601 with Pacific offset, as PodcastPal requires an offset."""
    return utc_naive_to_pacific(publication.release_at_utc).isoformat(timespec='minutes')


# --------------------------------------------------------------------------
# R2
# --------------------------------------------------------------------------

def make_object_key(publishing_id):
    return f"{app.config['R2_KEY_PREFIX']}/{publishing_id}.mp3"


def media_url_for_key(object_key):
    return f"{app.config['R2_MEDIA_BASE_URL']}/{object_key}"


def _r2_client():
    import boto3
    from botocore.config import Config

    endpoint = app.config['R2_ENDPOINT_URL'] or f"https://{app.config['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com"
    options = dict(
        signature_version='s3v4',
        retries={'max_attempts': 3, 'mode': 'standard'},
        connect_timeout=10,
        read_timeout=120,
        s3={'addressing_style': 'path'},
    )
    try:
        # boto3 >= 1.36 adds CRC trailers by default, which R2 does not accept.
        config = Config(request_checksum_calculation='when_required',
                        response_checksum_validation='when_required', **options)
    except TypeError:
        config = Config(**options)
    return boto3.client(
        's3',
        endpoint_url=endpoint,
        aws_access_key_id=app.config['R2_ACCESS_KEY_ID'],
        aws_secret_access_key=app.config['R2_SECRET_ACCESS_KEY'],
        region_name='auto',
        config=config,
    )


def upload_to_r2(file_path, object_key):
    """Upload the finished MP3 as audio/mpeg and verify the stored size.

    Returns the exact size in bytes. Idempotent: the key is stable, so a
    repeat overwrites the same object rather than creating another.
    """
    size = os.path.getsize(file_path)
    if size <= 0:
        raise PublishError('The generated MP3 is empty.')
    bucket = app.config['R2_BUCKET']
    client = _r2_client()
    try:
        client.upload_file(
            file_path, bucket, object_key,
            ExtraArgs={'ContentType': 'audio/mpeg', 'CacheControl': R2_CACHE_CONTROL},
        )
        head = client.head_object(Bucket=bucket, Key=object_key)
    except Exception as exc:  # botocore errors vary; never leak details/keys to the UI
        logger.error('R2 upload failed for %s: %s', object_key, type(exc).__name__)
        raise PublishError('Uploading the MP3 to storage failed. Nothing was published; try again.')
    if head.get('ContentLength') != size:
        logger.error('R2 size mismatch for %s: local=%s remote=%s', object_key, size, head.get('ContentLength'))
        raise PublishError('Storage reported a different file size after upload. Try again.')
    return size


# --------------------------------------------------------------------------
# PodcastPal
# --------------------------------------------------------------------------

def _podcastpal_headers():
    return {'Authorization': f"Bearer {app.config['PODCASTPAL_API_TOKEN']}", 'Accept': 'application/json'}


def _api_message(response):
    try:
        message = response.json().get('message')
    except Exception:
        message = None
    return message if isinstance(message, str) else None


def list_feeds():
    """Ask PodcastPal which feeds this integration may publish to.

    Called on every Publish-form load (no caching), so feeds created after
    deployment appear immediately. Returns
    ``{'feeds': [{'id', 'name'}], 'can_create_feeds': bool}``; the server
    decides both, and enforces them again when publishing or creating.
    """
    try:
        response = requests.get(
            f"{app.config['PODCASTPAL_BASE_URL']}/api/integration/v1/feeds",
            headers=_podcastpal_headers(), timeout=PODCASTPAL_TIMEOUT,
        )
    except requests.RequestException as exc:
        logger.error('PodcastPal feed list failed: %s', type(exc).__name__)
        raise PublishError('Could not reach PodcastPal to load your feeds.')
    if response.status_code != 200:
        logger.error('PodcastPal feed list returned HTTP %s', response.status_code)
        raise PublishError('PodcastPal refused the feed list request (check the integration settings).')
    try:
        payload = response.json()
        feeds = [{'id': int(f['id']), 'name': str(f['name'])} for f in payload['feeds']]
        return {'feeds': feeds, 'can_create_feeds': payload.get('can_create_feeds') is True}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PublishError('PodcastPal returned an unexpected feed list.')


def create_feed(creation_id, name, description='', retention_days=DEFAULT_FEED_RETENTION_DAYS):
    """Create a feed in PodcastPal. Safe to repeat with the same ``creation_id``.

    Never publishes anything. All recurring is always sent as off. Returns
    ``{'id', 'name', 'rss_url', 'created'}``.
    """
    body = {
        'creation_id': creation_id,
        'name': name,
        'description': description or '',
        'retention_period': int(retention_days),
        'all_recurring': False,
    }
    try:
        response = requests.post(
            f"{app.config['PODCASTPAL_BASE_URL']}/api/integration/v1/feeds",
            json=body, headers=_podcastpal_headers(), timeout=PODCASTPAL_TIMEOUT,
        )
    except requests.RequestException as exc:
        logger.error('PodcastPal feed creation failed: %s', type(exc).__name__)
        raise PublishError(
            'Could not confirm the feed was created. It is safe to press Create feed again; '
            'it will not make a duplicate.'
        )
    if response.status_code == 403:
        raise PublishError('Creating feeds is not enabled in PodcastPal.')
    if response.status_code == 409:
        raise PublishError(f'A feed named "{name}" already exists in PodcastPal. Pick it from the list instead.')
    if response.status_code not in (200, 201):
        detail = _api_message(response)
        logger.error('PodcastPal feed creation returned HTTP %s', response.status_code)
        raise PublishError('PodcastPal did not create the feed' + (f': {detail}' if detail else f' (HTTP {response.status_code})') + '.')
    try:
        feed = response.json()['feed']
        return {'id': int(feed['id']), 'name': str(feed['name']),
                'rss_url': feed.get('rss_url'), 'created': response.status_code == 201}
    except (ValueError, KeyError, TypeError):
        raise PublishError('PodcastPal returned an unexpected response. Reload this page to see whether the feed exists.')


def register_episode(publication):
    """Create the episode in PodcastPal. Safe to repeat: same publishing id."""
    body = {
        'publishing_id': publication.publishing_id,
        'feed_id': publication.feed_id,
        'title': publication.title,
        'description': publication.description or '',
        'media_url': publication.media_url,
        'file_size': int(publication.file_size),
        'release_at': release_at_iso(publication),
        'is_recurring': bool(publication.is_recurring),
    }
    try:
        response = requests.post(
            f"{app.config['PODCASTPAL_BASE_URL']}/api/integration/v1/episodes",
            json=body, headers=_podcastpal_headers(), timeout=PODCASTPAL_TIMEOUT,
        )
    except requests.RequestException as exc:
        logger.error('PodcastPal registration failed: %s', type(exc).__name__)
        raise PublishError('Could not reach PodcastPal. The audio is uploaded; use Retry to finish.')

    if response.status_code not in (200, 201):
        detail = _api_message(response)
        logger.error('PodcastPal registration returned HTTP %s', response.status_code)
        raise PublishError(
            'PodcastPal did not save the episode'
            + (f': {detail}' if detail else f' (HTTP {response.status_code})')
            + '. The audio is uploaded; use Retry to finish.'
        )
    try:
        episode = response.json()['episode']
        episode_id = int(episode['id'])
    except (ValueError, KeyError, TypeError):
        raise PublishError('PodcastPal returned an unexpected response. Use Retry to confirm.')
    if episode.get('file_size') != body['file_size'] or episode.get('audio_url') != body['media_url']:
        # Only possible if the same publishing id was saved with different data.
        raise PublishError('PodcastPal has a different copy of this episode; check it in PodcastPal.')
    return episode_id


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------

def publish(publication, audio_path):
    """Advance ``publication`` as far as possible. Commits after each step.

    ``audio_path`` is only needed while the upload is outstanding. Raises
    PublishError (message safe for display) if a step fails; the row records
    how far it got.
    """
    publication.attempts = (publication.attempts or 0) + 1
    publication.last_error = None
    db.session.commit()

    if not publication.uploaded_at:
        if not audio_path or not os.path.exists(audio_path):
            publication.last_error = 'The generated MP3 is no longer on the server.'
            db.session.commit()
            raise PublishError(publication.last_error + ' Nothing was published.')
        try:
            publication.file_size = upload_to_r2(audio_path, publication.object_key)
        except PublishError as exc:
            publication.last_error = str(exc)
            db.session.commit()
            raise
        publication.uploaded_at = now_utc()
        db.session.commit()

    if not publication.registered_at:
        try:
            publication.podcastpal_episode_id = register_episode(publication)
        except PublishError as exc:
            publication.last_error = str(exc)
            db.session.commit()
            raise
        publication.registered_at = now_utc()
        publication.last_error = None
        db.session.commit()
    return publication
