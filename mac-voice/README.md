# mac-voice: Michael, made on the Mac mini

A small local service that reads text aloud with Kokoro (MLX, voice `am_michael`) and returns an MP3.
TextToMP3Speech (on Railway) calls it through a Cloudflare tunnel. It is **not** part of the Railway
build: it has its own `pyproject.toml` and `uv.lock`.

```
Railway app -> Cloudflare Access (service token) -> tunnel -> 127.0.0.1:8770 -> Kokoro -> MP3
```

## API (OpenAI-shaped)
* `POST /v1/audio/speech` with `Authorization: Bearer <key>` and JSON `{"model": "...", "voice": "michael", "input": "..."}`.
  Only the voice `michael`, only `mp3`, at most 4,000 characters. Answers `audio/mpeg`.
* `GET /health` (no key): `{"status": "ok"}` once the model is loaded.
* Errors: 401 bad key, 400 bad request, 413 body too large, 503 busy or still loading, 500 synthesis failed.

## Behavior
* Listens on `127.0.0.1` only (port 8770, `MAC_VOICE_PORT` to change). The address is not configurable.
* The model loads once. One worker thread owns it and makes one request at a time; others wait (at most 8 waiting).
* Numbers and Bible references are spoken as words (`voice_text.py`, copied from the owner's standalone script).
* Every MP3 is mono, 24 kHz, 128 kbps, and ends with half a second of quiet, so pieces joined with
  `ffmpeg -c copy` have no clicks or gaps.
* The bearer key lives only in the macOS Keychain (service `mac-voice-key`). The text, the audio and the key are never
  logged or kept. Logs show method, path, status and duration.

## Install on the Mac (one time)
```sh
# 1. Create the key (it is never printed):
security add-generic-password -U -a "$USER" -s mac-voice-key -w "$(openssl rand -hex 32)"
# 2. Install and start the LaunchAgent (starts at sign-in, restarts if it stops). First it downloads the
#    model if needed and checks that it loads offline; if that fails, nothing is installed or restarted:
mac-voice/install.sh
# 3. Check:
curl -s http://127.0.0.1:8770/health
```
To copy the key into Railway without showing it: `security find-generic-password -s mac-voice-key -w | pbcopy`.
After a restart the service comes back once you have signed in (FileVault asks for your password first).
Logs: `~/Library/Logs/mac-voice/mac-voice.log`. Stop: `launchctl bootout gui/$(id -u)/local.mac-voice`.

## Tests
`cd mac-voice && python3 -m unittest test_server` (uses a fake engine; no model needed).
