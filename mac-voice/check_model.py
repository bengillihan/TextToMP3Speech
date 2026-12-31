"""Make sure the voice model is on this Mac and actually works.

    python check_model.py            downloads the model if needed (needs internet), loads it, speaks one sentence
    python check_model.py --offline  the same, but forbids any download: exactly how the service runs

install.sh runs both, in that order, before the offline service is started. Exits non-zero with a plain
message if anything fails. Nothing is written except the model cache.
"""
import os
import sys


def main():
    offline = '--offline' in sys.argv[1:]
    if offline:
        os.environ['HF_HUB_OFFLINE'] = '1'
    else:
        os.environ.pop('HF_HUB_OFFLINE', None)
    try:
        from engine import MODEL, KokoroEngine
        print(f"{'Checking' if offline else 'Downloading and checking'} {MODEL} ...", flush=True)
        engine = KokoroEngine()
        engine.load()
        mp3, stats = engine.synthesize("This is a test of the voice.")
    except Exception as exc:       # report the kind of failure, never any text
        mode = 'offline (as the service runs it)' if offline else 'online'
        print(f"FAILED while checking the model {mode}: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
    if len(mp3) < 2000 or stats.get('audio_seconds', 0) < 0.5:
        print(f"FAILED: the model loaded but made almost no sound ({len(mp3)} bytes).", file=sys.stderr)
        sys.exit(1)
    print(f"OK ({'offline' if offline else 'online'}): {stats['audio_seconds']} s of audio in {stats['render_seconds']} s.")


if __name__ == '__main__':
    main()
