# Railway Operations

## Web Service

Railway can use the included `Procfile`:

```sh
/app/.venv/bin/python -m gunicorn -c gunicorn.conf.py main:app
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
- `PODCAST_PUBLISHER_EMAILS`: comma-separated emails allowed to publish (required; any Google account can otherwise sign in)
- `PODCASTPAL_BASE_URL`, `PODCASTPAL_API_TOKEN`: PodcastPal integration API location and bearer token
- `R2_ACCOUNT_ID` (or `R2_ENDPOINT_URL`), `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`: R2 write credentials (server-side only)
- `R2_MEDIA_BASE_URL`: stable public audio hostname, e.g. `https://audio.example.com`
- `R2_KEY_PREFIX`: optional, defaults to `podcasts`

The `podcast_publication` table is created by the startup schema check (or `python -m flask --app main ensure-db-schema`). Published audio lives in R2 and is not touched by `cleanup-conversions`.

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

## OpenAI speech migration

New conversions use `gpt-realtime-2.1-mini` over the OpenAI Realtime WebSocket.
Railway needs outbound WebSocket access to OpenAI, model access for its existing
`OPENAI_API_KEY`, and FFmpeg with the `libmp3lame` encoder. No new secret or database
migration is required. The earlier Fast and Quality modes are retained as labels
on historical recordings only. Previously queued jobs or old forms map Onyx to
Cedar, Fable to Ballad, and Nova to Marin. These are different voices.

Before approving a production deploy, try a synthetic text conversion in staging:
check the chosen voice and listen for omitted, repeated, reordered, or added text,
especially across a chunk boundary. The Realtime model is told to narrate verbatim
but is not a deterministic speech engine. Check the download plays as MP3. The
admin-only speech diagnostics use the same provider and encoder. For an explicitly
authorized live provider smoke test with synthetic text, run:

```sh
uv run --frozen python smoke_realtime_tts.py /tmp/synthetic-speech.mp3
```

The smoke script uses the OpenAI API and may incur charges. For local testing with no
provider use, run `uv run --frozen python -m unittest test_realtime_tts`.
