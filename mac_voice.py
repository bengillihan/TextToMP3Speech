"""Michael: a voice made on the owner's Mac mini (Kokoro), reached through Cloudflare.

Everything is off unless MAC_VOICE_URL, MAC_VOICE_KEY, MAC_VOICE_CF_ID and
MAC_VOICE_CF_SECRET are all set, and Michael is only offered to (and accepted
for) the e-mail addresses in MAC_VOICE_EMAILS. Other voices never touch this
module. Configuration is read from flask.current_app, so callers need an app
context (the converter threads already run inside one).
"""
import asyncio
import logging
import threading

from flask import current_app
from openai import APIConnectionError, APIStatusError, AsyncOpenAI, Timeout

logger = logging.getLogger(__name__)

MICHAEL = 'michael'
MICHAEL_LABEL = 'Michael - made on my Mac mini'
MICHAEL_MODEL_LABEL = 'Mac mini voice'
VOICE_MODEL_NAME = 'kokoro'  # sent for OpenAI-shape compatibility; the service ignores it

UNREACHABLE_MESSAGE = "The Mac mini can't be reached. Is it on and signed in?"
REFUSED_MESSAGE = "The Mac mini voice service refused the request. Its keys may be out of date."
NOT_AVAILABLE_MESSAGE = "Michael isn't available for this account."

# Michael's chunks are sent one at a time with a client limit of 90 s; a 4,000
# character piece takes about 16 s on the mini. Cloudflare gives up at 100-125 s.
CLIENT_TIMEOUT_SECONDS = 90.0
CONNECT_TIMEOUT_SECONDS = 10.0

# Cloudflare answers with these when the tunnel or the service behind it is down.
UNREACHABLE_STATUSES = {502, 503, 504} | set(range(520, 531))
REFUSED_STATUSES = {401, 403}

# One piece at a time across ALL conversions in this process (the mini renders
# serially anyway; waiting here keeps the 90 s limit about rendering, not queueing).
_render_lock = threading.Lock()


class MacVoiceError(Exception):
    """An error whose message is already plain enough to show to the user."""


class MacVoiceUnavailable(MacVoiceError):
    pass


def failure_text(prefix, exc):
    """Log/display text: plain for Michael's own errors, unchanged for everything else."""
    return str(exc) if isinstance(exc, MacVoiceError) else f"{prefix}{exc}"


def configured():
    cfg = current_app.config
    return all(cfg.get(key) for key in ('MAC_VOICE_URL', 'MAC_VOICE_KEY', 'MAC_VOICE_CF_ID', 'MAC_VOICE_CF_SECRET'))


def allowed_for_email(email):
    return bool(configured() and email and email.strip().lower() in current_app.config.get('MAC_VOICE_EMAILS', ()))


def allowed_for(user):
    return bool(user is not None and getattr(user, 'is_authenticated', True) and allowed_for_email(getattr(user, 'email', None)))


def make_client():
    cfg = current_app.config
    return AsyncOpenAI(
        base_url=cfg['MAC_VOICE_URL'],
        api_key=cfg['MAC_VOICE_KEY'],
        default_headers={
            'CF-Access-Client-Id': cfg['MAC_VOICE_CF_ID'],
            'CF-Access-Client-Secret': cfg['MAC_VOICE_CF_SECRET'],
        },
        max_retries=0,  # the converter already retries
        timeout=Timeout(CLIENT_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
    )


async def _acquire(should_cancel):
    while not await asyncio.to_thread(_render_lock.acquire, True, 0.5):
        if should_cancel():
            return False
    return True


async def stream_chunk_to_file(client, *, text, output_path, should_cancel=lambda: False):
    """Render one piece on the Mac mini and write the MP3 to output_path.

    Raises MacVoiceError with a user-ready message when the mini, the tunnel or
    Cloudflare Access can't deliver audio.
    """
    if not await _acquire(should_cancel):
        return None
    try:
        async with client.audio.speech.with_streaming_response.create(
            model=VOICE_MODEL_NAME, voice=MICHAEL, input=text,
        ) as response:
            content_type = response.headers.get('content-type', '').lower()
            if not content_type.startswith('audio/'):
                # e.g. a Cloudflare Access sign-in page returned with status 200
                raise MacVoiceError(REFUSED_MESSAGE)
            await response.stream_to_file(output_path)
            return response.status_code
    except MacVoiceError:
        raise
    except APIStatusError as exc:
        logger.warning("Mac voice answered HTTP %s", exc.status_code)
        if exc.status_code in UNREACHABLE_STATUSES:
            raise MacVoiceUnavailable(UNREACHABLE_MESSAGE) from None
        if exc.status_code in REFUSED_STATUSES:
            raise MacVoiceError(REFUSED_MESSAGE) from None
        raise
    except Exception as exc:
        # Connection failures and timeouts, including transport errors raised
        # while the audio streams (the SDK's HTTP library is not imported here).
        transport = type(exc).__module__.split('.')[0] in ('httpx', 'httpx2', 'httpcore', 'h11')
        if not (isinstance(exc, (APIConnectionError, OSError)) or transport):
            raise
        logger.warning("Mac voice connection failed: %s", type(exc).__name__)
        raise MacVoiceUnavailable(UNREACHABLE_MESSAGE) from None
    finally:
        _render_lock.release()
