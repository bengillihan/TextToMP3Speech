# Publish to Podcast (TextToMP3Speech → R2 → PodcastPal)

From **My Conversions**, a completed conversion has **Publish to Podcast**: preview the MP3, choose a PodcastPal feed, then *Publish now* or *Schedule* (America/Los_Angeles), optionally *Repeat annually*. The converter uploads the **already-generated** MP3 to Cloudflare R2 and registers the episode in PodcastPal. No new TTS run, no download, no Dropbox, no link paste.

**Off by default.** Nothing is shown or callable until `PODCAST_PUBLISHING_ENABLED=true` *and* every required variable below is set *and* the signed-in email is in `PODCAST_PUBLISHER_EMAILS`.

## How it works

1. The form creates a `podcast_publication` row first (fresh `publishing_id` UUID, fixed release time, stable object key `podcasts/<publishing_id>.mp3`).
2. Upload to R2 as `audio/mpeg` (`Cache-Control: public, max-age=31536000, immutable`), then `HEAD` to confirm the stored size equals the local byte count. Recorded as `uploaded_at`.
3. `POST /api/integration/v1/episodes` on PodcastPal with feed id, title, description, `media_url` (`R2_MEDIA_BASE_URL` + key), exact `file_size`, Pacific-offset `release_at`, `is_recurring`, and the `publishing_id` as idempotency key. "Saved in PodcastPal" is shown **only** after PodcastPal returns 200/201.
4. If step 3 fails the row stays *Uploaded, not yet saved*. **Retry** repeats only step 3 (the local MP3 isn't even needed). Same key → no second R2 object; same `publishing_id` → PodcastPal returns the same episode, never a duplicate. Re-submitting the form for the same conversion + feed resumes the existing row with its original title/description/time.
5. Publication rows have no foreign key to conversions, so the converter's retention cleanup and temp-file cleanup never affect published audio (the R2 copy is independent).

R2 write credentials and the PodcastPal token exist only in the server environment. The browser never sees them.

## Environment variables (names only)

Converter (this repo / Railway):

| Name | Required | Notes |
| --- | --- | --- |
| `PODCAST_PUBLISHING_ENABLED` | yes | `true` to turn the feature on. Leave unset/false in production until the pilot passes. |
| `PODCAST_PUBLISHER_EMAILS` | yes | Comma-separated emails allowed to publish. **Required because anyone can sign in with Google**; without it any account could write to your bucket and feeds. |
| `PODCASTPAL_BASE_URL` | yes | e.g. `https://<podcastpal-host>` (https; http only for localhost). |
| `PODCASTPAL_API_TOKEN` | yes | Must equal PodcastPal's `PODCASTPAL_INTEGRATION_TOKEN`. |
| `R2_ACCOUNT_ID` (or `R2_ENDPOINT_URL`) | yes | Builds `https://<id>.r2.cloudflarestorage.com`. |
| `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | yes | R2 API token limited to the one bucket, *Object Read & Write*. |
| `R2_BUCKET` | yes | Dedicated podcast-audio bucket. |
| `R2_MEDIA_BASE_URL` | yes | `https://audio.<your-domain>` — the stable public hostname for the bucket. |
| `R2_KEY_PREFIX` | no | Default `podcasts`. |

PodcastPal: `PODCASTPAL_INTEGRATION_TOKEN`, `PODCASTPAL_INTEGRATION_USER_EMAIL`, `PODCASTPAL_MEDIA_HOSTS` (must contain the hostname of `R2_MEDIA_BASE_URL`), optional `PODCASTPAL_INTEGRATION_FEED_IDS` (see PodcastPal README).

## Database

New table `podcast_publication` (no existing table changes). Created automatically at startup by `ensure_database_schema()` even with `AUTO_CREATE_TABLES=false`; or run `python -m flask --app main ensure-db-schema`.

## Access model — decision for you

Podcast apps fetch audio with no login, so published audio must be reachable by anyone holding the link. The design assumes:

- A **dedicated R2 bucket** used only for podcast audio, reachable **only through a custom domain** (`audio.<your-domain>`). Do **not** enable the bucket's `r2.dev` public URL and do not put other files in the bucket — a custom domain exposes every object in it.
- Object keys are random UUIDs (not guessable, but **not secret** once in an RSS feed).
- Each publish requires ticking *"I approve making this audio available to anyone with its link"*.
- RSS enclosures use the plain stable URL, never expiring signed URLs.

If you'd rather have a different model (e.g. signed URLs, Cloudflare Access), tell me before the pilot; leave `PODCAST_PUBLISHING_ENABLED` off until then. Not built: unpublishing/deleting R2 objects from the UI.

## Pilot checklist (non-production feed only)

Prerequisites: a throwaway PodcastPal feed (e.g. "ZZ Pilot") whose ID is the only value in `PODCASTPAL_INTEGRATION_FEED_IDS`; a pilot bucket + `audio.` hostname; both apps deployed from the feature branches to a **staging** service or run locally. Subscribe a podcast app to the pilot feed's RSS URL.

1. **Publish now.** Convert short text → preview → Publish to Podcast → pick the pilot feed → *Publish now*. Expect "Saved in PodcastPal". Within the feed's cache window (invalidated immediately on save; fetch `/feed/<slug>/rss` to confirm) the item appears with `pubDate` ≈ now in `-0700`/`-0800`.
2. **Future release (Pacific).** Schedule for ~2 hours ahead in Pacific time. Dashboard shows that wall-clock time; item is absent from RSS now and appears at the first hourly refresh after the time (feeds refresh at the top of each hour — a 10:30 release appears at 11:00). Repeat once with a date after the next DST change to confirm the offset flips.
3. **Annual repeat.** Publish with *Repeat annually* and a release time just before now → item listed with GUID `episode_<id>_<this year>`. In PodcastPal's feed page the stored date is the anchor; set a second one a few days ahead and confirm it shows last year's occurrence until its time (existing behavior).
4. **Upload OK, registration fails, retry.** Temporarily set the converter's `PODCASTPAL_API_TOKEN` to a wrong value (or `PODCASTPAL_BASE_URL` to an unreachable host), publish. Expect a red error and the card "Uploaded, not yet saved". Restore the variable, restart, click **Retry**. Verify: exactly one object in the R2 bucket for that conversion, exactly one episode in PodcastPal, no new TTS run (OpenAI usage unchanged). Optionally delete the local MP3 before retrying — retry still succeeds.
5. **Accurate enclosure size.** `curl -sI https://audio.<domain>/podcasts/<id>.mp3 | grep -i content-length` must equal `<enclosure length="…">` in the RSS and `ls -l` of the downloaded MP3.
6. **HEAD and byte ranges.**
   ```sh
   U=https://audio.<domain>/podcasts/<id>.mp3
   curl -sI "$U"                                  # 200, Content-Type: audio/mpeg, Accept-Ranges: bytes
   curl -s -o /dev/null -D- -r 0-99 "$U"          # 206, Content-Range: bytes 0-99/<size>
   curl -s -o /dev/null -D- -r 100000- "$U"       # 206 (seek mid-file)
   ```
   Then play it in the podcast app and scrub forward/back.
7. **Dropbox episodes unaffected.** Open an existing Dropbox-based feed's RSS before and after deploying PodcastPal: items, GUIDs, enclosure URLs and lengths unchanged; play one. (Use a copy of production data or the staging DB for the pilot; the migration only adds a nullable column.)
8. **Guard rails.** Wrong/absent bearer token → 401; a feed ID outside the allowlist → 404; a `media_url` on another host → 400.

Automated tests: converter `TEST_DATABASE_URL=… python -m unittest test_podcast_publish`; PodcastPal `TEST_DATABASE_URL=… python -m unittest tests.test_integration_api`. Both need a throwaway Postgres.
