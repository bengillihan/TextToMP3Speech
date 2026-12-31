# Publish to Podcast (TextToMP3Speech → R2 → PodcastPal)

From **My Conversions**, a completed conversion has **Publish to Podcast**: preview the MP3, choose a PodcastPal feed, then *Publish now* or *Schedule* (America/Los_Angeles), optionally *Repeat annually*. The converter uploads the **already-generated** MP3 to Cloudflare R2 and registers the episode in PodcastPal. No new TTS run, no download, no Dropbox, no link paste.

**Off by default.** Nothing is shown or callable until `PODCAST_PUBLISHING_ENABLED=true` *and* every required variable below is set *and* the signed-in email is in `PODCAST_PUBLISHER_EMAILS`.

> **Rollout rule for the pilot:** enable publishing **only in staging**, restrict PodcastPal to the **throwaway feed** (`PODCASTPAL_INTEGRATION_FEED_IDS=<that feed's id>`), and **leave production off** (`PODCAST_PUBLISHING_ENABLED` unset/false on the production converter, and `PODCASTPAL_INTEGRATION_TOKEN` unset on production PodcastPal so its API returns 503). Production is switched on only after the pilot passes and you say so.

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

PodcastPal: `PODCASTPAL_INTEGRATION_TOKEN`, `PODCASTPAL_INTEGRATION_USER_EMAIL`, `PODCASTPAL_MEDIA_HOSTS` (must contain the hostname of `R2_MEDIA_BASE_URL`), then either `PODCASTPAL_INTEGRATION_FEED_IDS` (restricted mode, the default) **or** `PODCASTPAL_INTEGRATION_FEED_SCOPE=all_owned` (+ optional `PODCASTPAL_INTEGRATION_ALLOW_FEED_CREATION=true`). See the PodcastPal README.

## Database

New table `podcast_publication` (no existing table changes). Created automatically at startup by `ensure_database_schema()` even with `AUTO_CREATE_TABLES=false`; or run `python -m flask --app main ensure-db-schema`.

## Feeds: automatic discovery and creating a feed

- The **Podcast feed** list is fetched from PodcastPal every time the Publish page opens, so a feed created anywhere (PodcastPal's dashboard, or here) is there immediately. PodcastPal enforces ownership again on every publish.
- If PodcastPal allows it, the list ends with **Create new feed…**. Enter a name, optional description and retention days (default 30) and press **Create feed**. *All recurring* is always off for a feed created here (change it in PodcastPal if you want). Creating a feed **does not publish**: the page reloads with your episode title, description and release settings intact and the new feed selected, and you must tick the link-access approval and press **Publish** as a separate step.
- A double-click, page resubmit or timeout can't create two feeds (each form carries a one-time creation ID; PodcastPal replays the same feed). If a feed with that name already exists you're told to pick it instead.
- Feed creation is available only to the allowlisted publisher accounts (same gate as publishing) and only when PodcastPal has opted in (`PODCASTPAL_INTEGRATION_ALLOW_FEED_CREATION`); there is **no new converter variable**.

## Access model (confirmed)

These episodes don't need to be private. Audio is served from a **dedicated R2 bucket** at a **stable custom-domain URL** (`R2_MEDIA_BASE_URL`), with plain URLs in the RSS: no signed URLs, no private playback layer. Do not enable the bucket's `r2.dev` URL, and keep other files out of the bucket (a custom domain exposes every object in it). The publisher allowlist, the feature flag, and the per-publish *"anyone with the link"* checkbox stay. No unpublish/delete UI for the pilot.

## Annual episodes and feed hygiene

- **One record, one MP3.** *Repeat annually* creates a single PodcastPal episode pointing at a single R2 object. Each year's occurrence is computed from that record's stored month/day/time (Pacific wall time); nothing is re-uploaded, re-registered, or duplicated.
- **Before the release**, the feed shows only the prior occurrence (previous year's date and GUID `episode_<id>_<prev year>`). **At the first hourly refresh after the release**, it shows only the new occurrence (`episode_<id>_<year>`). There is never more than one item for the episode.
- **Ordinary episodes** keep the feed's existing retention window (`retention_period`, default 90 days) and simply drop out of the RSS when they age past it. Aging out never deletes the PodcastPal row or the R2 audio. Annual episodes ignore retention by design.
- Existing feed URLs, episode IDs, and Dropbox links are untouched.
- **Pilot feed must have "all recurring" off.** A feed with `all_recurring` on treats *every* episode as annual (so nothing ages out). New feeds default to off; confirm it on the throwaway feed.
- The feed refreshes at the top of each hour, which is fine: a 10:30 release appears at 11:00.

## Pilot checklist (non-production feed only)

Prerequisites: a throwaway PodcastPal feed (e.g. "ZZ Pilot", retention 30 days, *all recurring* off) whose ID is the only value in `PODCASTPAL_INTEGRATION_FEED_IDS`; a pilot bucket + `audio.` hostname; both apps deployed from the feature branches to a **staging** service or run locally. Production services stay untouched. Subscribe a podcast app to the pilot feed's RSS URL.

1. **Publish now.** Convert short text → preview → Publish to Podcast → pick the pilot feed → *Publish now*. Expect "Saved in PodcastPal". Within the feed's cache window (invalidated immediately on save; fetch `/feed/<slug>/rss` to confirm) the item appears with `pubDate` ≈ now in `-0700`/`-0800`.
2. **Future release (Pacific).** Schedule for ~2 hours ahead in Pacific time. Dashboard shows that wall-clock time; item is absent from RSS now and appears at the first hourly refresh after the time (feeds refresh at the top of each hour — a 10:30 release appears at 11:00). Repeat once with a date after the next DST change to confirm the offset flips.
3. **Annual repeat.** Publish with *Repeat annually*, scheduled a couple of hours ahead, using the throwaway feed. Confirm there is exactly one PodcastPal episode and one R2 object. Before the release the feed shows a single item (last year's date, GUID `episode_<id>_<last year>`); after the first hourly refresh past the release it shows a single item (today's date, GUID `episode_<id>_<this year>`) with the **same** enclosure URL and length. (Edit nothing in between; the year change is automatic.)
   *Ordinary aging:* an ordinary episode dated older than the feed's retention window is absent from the RSS, but its row and R2 object remain.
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

Automated coverage of the above (annual rollover, aging, retry, no duplicates, Dropbox untouched) lives in PodcastPal `tests/test_feed_lifecycle.py` and `tests/test_integration_api.py`, and the converter's `test_podcast_publish.py`. Run: converter `TEST_DATABASE_URL=… python -m unittest test_podcast_publish`; PodcastPal `TEST_DATABASE_URL=… python -m unittest tests.test_integration_api tests.test_feed_lifecycle`. Both need a throwaway Postgres (never production).

## Batch importer (Michael, existing feeds)

The optional batch importer uses the same authenticated, allowlisted publishing workflow. Set `PODCAST_BATCH_ENABLED=true` only on staging first; the default is off. Two new additive tables are created idempotently by schema initialization. No changes to existing episodes, credentials, volume paths, or TTS dependency versions are needed.

1. In **Podcast batches**, upload the prepared ZIP (`batch_manifest.csv` and `transcripts/*.txt`). It accepts up to 400 rows, 5 MB compressed / 12 MB expanded. A preview stores the validated text and metadata; no conversion or external write occurs until the user explicitly approves link access and TTS usage and presses Start.
2. Manually reconcile the target feed catalog in PodcastPal before starting. Duplicates previously published through the converter at the same release time and title are skipped; publications outside the converter's database cannot be discovered through its current integration API. The importer cannot create new feeds. Feed ID must be permitted by the authenticated publishing integration.
3. The worker renders and publishes serially, with one batch running at a time (a PostgreSQL advisory lock prevents multiple Gunicorn workers running overlapping jobs). The UI displays progress; browser closure does not stop the worker. Pause stops after the current episode. If a container restarts or the worker stops, use Start/resume explicitly. A completed conversion and a partially uploaded publication reuse their original IDs; a new TTS attempt on failed/interrupted audio requires the separate checkbox. Any error halts the batch for review. Past release dates and conflicting publication metadata are rejected, never silently rescheduled or overwritten.
4. The import expects columns `date`, `time_local` (`HH:MM`), `timezone` (`America/Los_Angeles`), `feed_id`, `title`, `description`, `voice` (`michael`; `quality` may be present but is ignored), `repeat_annually` (`true`/`false`), `transcript_file` (relative `transcripts/*.txt`), and `sha256` (of exact UTF-8 bytes). Extra columns are allowed; release times must be unique, and only one existing feed per archive. No files are extracted or copied out of the ZIP.
5. Test with a two-row throwaway-feed manifest first, using fake services in tests and an authorized staging account for any real TTS. After successful resumption, verify both titles, times, audio duration/length, exact R2 bytes and no duplicates in the actual feed. This is a server-side job, not a browser automation loop.

## Batches saved by the old Onyx importer

A batch saved before Jan 6 2027 (or with any episode already linked to a non-Michael conversion) is never switched to Michael silently. Its page says the voice would change and offers an extra "I approve the voice change" box; the Start button and the runner both refuse without it. Once one episode has a Michael conversion the batch is treated as approved. Finished Onyx episodes are never touched.
