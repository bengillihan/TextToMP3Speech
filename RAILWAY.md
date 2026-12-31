# Railway Operations

## Web Service

Railway can use the included `Procfile`:

```sh
/opt/venv/bin/python -m gunicorn -c gunicorn.conf.py main:app
```

`.python-version` pins deploys to Python 3.12, and `nixpacks.toml` sets the same start command. `nixpacks.toml` installs `ffmpeg-headless` for the audio combiner at runtime; it is not included by default.

The default Gunicorn settings favor low idle cost:

- `WEB_CONCURRENCY=1`
- `GUNICORN_THREADS=2`
- `LOG_LEVEL=info`

Increase `WEB_CONCURRENCY` only if request traffic needs it. Each extra worker adds memory usage.

`GUNICORN_MAX_REQUESTS` defaults to `0` (no worker recycling). Conversions run in background threads inside the web worker, so a recycled worker would kill in-flight conversions.

## Required Environment Variables

- `DATABASE_URL`: Railway Postgres connection URL
- `SESSION_SECRET`: Flask session signing secret
- `OPENAI_API_KEY`: OpenAI API key
- `GOOGLE_OAUTH_CLIENT_ID`: Google OAuth client ID
- `GOOGLE_OAUTH_CLIENT_SECRET`: Google OAuth client secret
- `OAUTH_REDIRECT_DOMAIN`: Public app domain without protocol, for example `your-app.up.railway.app`

## Optional Environment Variables

- `CONVERSION_RETENTION_DAYS`: Conversion retention window. Defaults to `90`.
- `STUCK_CONVERSION_MINUTES`: Minutes without a conversion update before it is considered interrupted. Defaults to `15`.
- `RECOVER_STUCK_CONVERSIONS_ON_STARTUP`: Requeue stale `processing` conversions on app startup. Defaults to `true`.
- `TTS_MAX_PARALLEL_CHUNKS`: Max parallel OpenAI TTS chunk requests per conversion. Defaults to `3` and is capped at `4`.
- `DB_POOL_SIZE` / `DB_MAX_OVERFLOW`: Postgres connection pool per worker. Default to `3` and `2`.
- `AUTO_CREATE_TABLES`: Set to `false` on Railway after the database schema exists.
- `DIAGNOSTICS_ENABLED`: Set to `true` only when diagnostics are needed.
- `DIAGNOSTIC_ADMIN_EMAILS`: Comma-separated admin emails allowed to use diagnostics.

## Podcast Publishing (optional, off by default)

One-click publishing to PodcastPal via Cloudflare R2. Set these **only on a staging service** for the pilot (restricted to the throwaway feed); leave them unset in production until the pilot passes; see [PODCAST_PUBLISHING.md](PODCAST_PUBLISHING.md) for the access model and test plan.

- `PODCAST_PUBLISHING_ENABLED`: `true` enables the feature (default off)
- `PODCAST_BATCH_ENABLED`: `true` enables the optional manifest batch importer (default off); enable only after staging validation. The server-side job uses one PostgreSQL session advisory lock and explicitly resumes after container restarts.
- `PODCAST_PUBLISHER_EMAILS`: comma-separated emails allowed to publish (required; any Google account can otherwise sign in)
- `PODCASTPAL_BASE_URL`, `PODCASTPAL_API_TOKEN`: PodcastPal integration API location and bearer token
- `R2_ACCOUNT_ID` (or `R2_ENDPOINT_URL`), `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`: R2 write credentials (server-side only)
- `R2_MEDIA_BASE_URL`: stable public audio hostname, e.g. `https://audio.example.com`
- `R2_KEY_PREFIX`: optional, defaults to `podcasts`

The `podcast_publication` table is created by the startup schema check (or `python -m flask --app main ensure-db-schema`). Published audio lives in R2 and is not touched by `cleanup-conversions`.

## Michael: a voice made on the Mac mini (optional, off by default)

Michael is read aloud by Kokoro on the owner's Mac mini (`mac-voice/`, see its README) and reached through a Cloudflare
tunnel protected by Cloudflare Access. The other voices are unchanged. Michael is **not offered at all** until the first four
variables are set, and then only to the e-mail addresses in `MAC_VOICE_EMAILS` (checked on the page, when the form is
submitted, and again when the conversion is processed). Michael does not need `OPENAI_API_KEY`.

| Variable | Value |
|---|---|
| `MAC_VOICE_URL` | Base URL of the voice service, ending in `/v1` (for example `https://voice.example.com/v1`) |
| `MAC_VOICE_KEY` | The service's bearer key (from the Mac's Keychain; secret) |
| `MAC_VOICE_CF_ID` | Cloudflare Access service token Client ID |
| `MAC_VOICE_CF_SECRET` | Cloudflare Access service token Client Secret (secret; shown only once in Cloudflare) |
| `MAC_VOICE_EMAILS` | Comma-separated sign-in e-mail addresses allowed to use Michael |

Behavior: pieces of up to 4,000 characters are sent **one at a time across all conversions** (about 16 s each on the mini) with a
90 s client limit and no hidden client retries; the converter's own 3 retries still apply. If the mini, the tunnel or Cloudflare
is down (connection failure, timeout, or a Cloudflare 502/503/504/52x/530 page), the conversion fails with
"The Mac mini can't be reached. Is it on and signed in?". If Cloudflare Access or the service refuses the credentials, it says so
instead. Rollback: unset `MAC_VOICE_URL`; Michael disappears. Existing Michael conversions stay downloadable.

## Scheduled Cleanup

Run this command from a Railway cron/scheduled job, typically once per day:

```sh
python -m flask --app main cleanup-conversions
```

This deletes expired unpinned conversions, related logs/metrics, and generated audio files. Users can pin conversions to keep them or select shorter auto-delete windows. Keeping this as a scheduled job avoids doing cleanup work during normal web requests.

## Database Indexes

After restoring or migrating a database, run this one-time idempotent command:

```sh
python -m flask --app main ensure-db-schema
python -m flask --app main ensure-db-indexes
```

Schema additions are also checked at app startup. Indexes keep dashboard, history, progress-log, and cleanup queries cheaper as data grows.
