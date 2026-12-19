# ANTIC listening archive

A local Python + SQLite web app for ANTIC The Atari 8-bit Podcast. No Python packages, JavaScript dependencies, external fonts, or build step required.

## Run

```sh
python3 app.py
```

Open http://127.0.0.1:8765 and click **Refresh official feed**. Or import separately:

```sh
python3 app.py --import-feed
python3 -m unittest discover -s tests -v
```

Use `--port 8766` if needed. The server listens only on loopback. Stop with Ctrl-C.

## Visual Node-and-Edge Search Graph & Public Hosting

- **Interactive node-and-edge graph (`/api/graph`)**: Searching a topic, person, hardware, or game (e.g., **FujiNet**, **POKEY**, **Star Raiders**, **Joe Decuir**) maps the query as a central hub connected by curved edges to every matching episode. Multi-mention episodes fan out clickable timestamped satellite clip nodes, each displaying a centered blurb right around the matched mention.
- **Click-to-play & hover zoom**: Hovering any node pops and expands it (zoom-compensated) so images and blurbs are easy to read; clicking any episode or spoken clip bubble immediately starts playback at that timestamp and opens the floating inspector card. Switch between **Graph** and **List** views anytime.
- **Automatic image loading & local caching (`image_cache.py`)**: Every visual bubble shows a semantic vector icon immediately and automatically resolves and caches images of people, Atari hardware/games, publisher episode artwork, and linked show-note pages into `data/images/` (indexed in SQLite `image_cache` and served via `/api/image/<key>`). All fetched images are SSRF-checked, magic-byte-validated, and size-capped.
- **Public read-only deployment (`--read-only`)**: Run `python3 app.py --port 8765 --read-only` to disable mutating admin/indexing `POST` endpoints and hide local Whisper controls when hosting behind a reverse proxy. Ready-to-use templates live in [`deploy/antic.service`](deploy/antic.service) and [`deploy/Caddyfile.example`](deploy/Caddyfile.example). Audio streams directly from Libsyn HTTPS when `data/audio/` is omitted on the server.
- **Re-creating the archive from scratch**:
  1. `python3 app.py --import-feed` to pull the official RSS feed into `data/archive.sqlite3` and `data/feed.xml`.
  2. Place a local `whisper.cpp` GGML `.bin` model (e.g., `ggml-large-v3-turbo-q5_0.bin`) in `data/models/` and run **Index all** from the **Tools** panel (or `app.run_batch(...)`). All subprocess calls (`ffprobe`, `ffmpeg`, `whisper-cli`) use `posix_spawn` to avoid multi-threaded `fork()` crashes on macOS.

## Recent updates (Metal GPU transcription, audio playback queue & merged pilot index)

- **Apple Silicon GPU transcription (`whisper.cpp`)**: `app.py` now discovers `.bin` GGML models in `data/models/` (preferring them over legacy CPU `.pt` models) and runs `whisper-cli` on Apple Metal GPU. With `data/models/ggml-large-v3-turbo-q5_0.bin` on an M3 Pro, local transcription runs at ~15–20× realtime ($0 API cost). Tail-chunk timestamp overshoot (which previously stalled Episode 1) is now clamped safely.
- **Audio playback queue**: Every episode and timestamped search result has **Listen ▶**, **+ Play next**, and **+ Queue** controls, plus **Queue all shown ▶+** to line up an entire search query back-to-back. The docked player includes prev/next, −15s/+30s, speed (1×–2×), auto-advance, optional **Clip skim (45s)** mode, drag-and-drop reordering in the **Up Next** drawer, `localStorage` persistence, and HTTP `Range` streaming (`/api/audio/<id>`) for locally cached audio.
- **Upgraded transcription/indexing queue**: Queue individual episodes from cards (**+ Index queue** / **Prioritize index ↑**), prioritize/remove/retry individual queued items, skip episodes already transcribed by another model (such as merged OpenAI pilot episodes), or **Reset queue** to switch models cleanly.
- **Merged OpenAI pilot transcripts**: `python3 -m scripts.merge_pilot` reads `data/openai-pilot/pilot.sqlite3` strictly read-only and idempotently merges completed chunks into `data/archive.sqlite3` (labeled as approximate 30-second chunks). Re-indexing any merged episode locally replaces overlapping chunks without duplicates.
- **Search filters & transcript modal**: Filter by **All matches**, **Spoken transcripts**, **Episode notes**, or **Indexed episodes**, with highlighted query matches and a clickable **Transcript** viewer on indexed episodes.

## Data and search

The importer reads every item in https://rss.libsyn.com/shows/45000/destinations/146000.xml in one transaction. Stable GUIDs (with enclosure/link/hash fallbacks) make repeated imports idempotent. Metadata edits replace the searchable record. The app retains older items if they disappear from a later feed. It cannot discover episodes omitted by the publisher's feed.

SQLite lives in `data/archive.sqlite3`. Episode titles, descriptions (including guest and feature notes), dates, page links, audio URLs and durations are stored. Publisher categories and explicit “Interview with …” title labels have relational links to episodes; names are not guessed from arbitrary prose. This is searchable publisher metadata, not a complete independently verified guest directory. The last successful RSS response is saved as `data/feed.xml`.

FTS5 searches words across episode metadata and transcripts. Multiple words require all words to match within a record. Results show up to 100 matches per type; the initial view shows 100 episodes. Narrow the query to find more. Metadata results explicitly say **no verified timestamp** and play from the beginning. Transcript results seek to the saved segment start. Browser seeking depends on the audio host's range support. Episode page links open the publisher site only when clicked.

## Local transcription

Requires the already installed `whisper`, `ffmpeg` and `ffprobe`. The app discovers `.pt` models in `$XDG_CACHE_HOME/whisper` (default `~/.cache/whisper`) and `data/models/`. It never requests a model by name or downloads one. If you already possess a trusted compatible model, copy it into `data/models/`, then refresh the page. Do not use untrusted model files.

Choose a model, then **Index audio** on an episode. Only one import/transcription runs at a time. Audio is downloaded from that episode's feed enclosure into `data/audio/`. Downloads use a partial file and atomic rename; interrupted audio downloads restart. Local ffmpeg creates five-minute chunks. Whisper emits real segment times; the app adds the chunk's offset and atomically commits segments, FTS rows, and completion markers. Successful chunks survive app restarts and failures. Click Index audio again with the same model to resume. Model content hashes identify work; a new model replaces chunks as it progresses. Temporary files and subprocess caches stay under `data/`.

Recognition and timestamps are machine estimates, not human verification. Chunk boundaries may split sentences. The progress panel reports the active chunk and errors; detailed Whisper output is in `data/work/whisper.log`. Collection-wide transcription requires the explicit Index all workflow below; it never starts automatically. Downloaded audio remains for reuse; removing an audio file frees space without removing its transcript. Back up `data/archive.sqlite3` while the server is stopped.

## Index all: explicit, resumable collection indexing

1. Choose an existing cached model in **Transcription & archive status**.
2. Read the resource notice and check the collection download/indexing checkbox.
3. Click **Index all**. This snapshots the currently imported episodes into a durable SQLite queue. It runs one episode and one chunk at a time. Episodes without audio are marked skipped; episodes already complete for this model are skipped without downloading or invoking Whisper.
4. Click **Pause batch** to stop at the next safe checkpoint. An active download or Whisper chunk must finish first; this can take a long time. A successful chunk is committed before pausing.
5. Click **Resume batch** to continue. After an app restart the queue stays paused; restarting never initiates downloads or transcription. Resume retains the original model and verifies its content hash.

The UI reports total, completed, pending, skipped and failed episodes, the active episode, and current chunk progress. A failure stops the entire batch and persists the error. Fix the underlying problem and explicitly Resume to retry the failed episode using saved chunks. There is no automatic retry loop. Interrupted audio downloads restart; completed audio downloads and transcription chunks are reused. An interruption between the last chunk and episode completion is safe: the next attempt skips committed chunks and records completion. Segments and their search index are replaced atomically per chunk, avoiding duplicates.

Per-episode **Index audio** remains available when no task is running, including while a batch is paused. Import, batch and per-episode jobs share one worker lock. If per-episode indexing changes models, old completion flags are invalidated when chunks are replaced; resuming the batch rechecks completed episodes against its model. Once a batch completes, another Index all snapshots the collection again to include newly imported episodes. Existing incomplete queues must be resumed before starting a new batch. There is currently no abandon/reset queue control.

## Limitations and verification

The public import succeeded outside the sandbox with **609 feed items**. This change preserves that database; new queue tables are created additively when the app opens it. Tests use isolated temporary databases inside the project, never the imported archive.

The saved feed contains about 569 hours of audio. The initial chunk was observed processing at roughly real time or slower, so plan for weeks: at real time, 569 hours is about 24 days of continuous processing, and slower processing or pauses extend that. This is a planning estimate, not a measured full-run ETA. Allow substantial audio storage. Keep the server running and your Mac awake while indexing. Completed chunks are saved; after restarting the server, explicitly click **Resume batch** to continue from saved progress. An interrupted, unfinished chunk may need to run again. There is no disk quota, ETA, automatic cleanup, or process-level coordination between multiple app instances: run **one server process** against this database. Keep the chosen model unchanged during a run. Pause is cooperative, not subprocess cancellation. Progress after a restart is reconstructed from queue/chunk records; the in-memory descriptive progress message resets. Audio download resume uses whole-file retries, not HTTP ranges. Whisper timestamps remain machine estimates and chunk boundaries can split sentences. Search returns up to 100 results per type, so narrow broad queries.

Automated tests exercise metadata ingestion, timestamp distinctions, missing-model protection, chunk interruption/resumption without duplicate segments, sequential worker exclusion, persistent batch pause/restart/retry, completed-episode skipping and changed-model rejection. Whisper and network operations in these tests are simulated. No batch was started against the imported collection, no model was downloaded, and real collection transcription was not run. The previous sandbox denied local server binding, so live browser verification remains a local follow-up.

## Visual archive and publisher artwork

The saved 609-item feed was inspected locally: **56 items contain explicit iTunes episode artwork; zero items contain embedded `<img>` images in description/content show notes**. The feed also has a shared show icon. No external episode pages were fetched. Some artwork may depict people or objects, but filenames/titles are not evidence of identity: all 56 are labeled **episode artwork**, never verified subject photographs. This source therefore cannot provide a reliable people/item photo gallery.

Each artwork is associated by the exact RSS GUID, not name similarity. The UI supplies the original image URL, publisher episode link when available, and a source attribution. The feed does not supply photographer/artist credits; the UI explicitly says so instead of inventing one. The remaining 553 episodes use a decorative, locally rendered retro graphic labeled **Archive graphic · not a subject image**. Image failures also fall back to that graphic.

**Load publisher images** is off by default. Enabling it lets the browser request publisher-provided HTTPS image URLs (lazy-loaded, without referrer); no image downloader, model, package or database writes are involved. External hosts still receive normal image requests. Original artwork and publisher links open only when clicked. Show-note HTML is never injected into the page.

The catalog is embedded in `static/index.html`, generated from the saved feed by:

```sh
python3 scripts/build_artwork.py
```

This command reads `data/feed.xml` and updates only the static HTML catalog. It does not contact the network, open SQLite, or affect transcription. Run it after a future feed refresh to update artwork; currently it intentionally handles explicit episode artwork only, not inferred subject photos or arbitrary linked pages.

**No migration or server restart is needed.** The existing server reads static assets per request. Reload the browser page to see the visual changes while the batch continues running. This UI update does not change search APIs, queue APIs, transcript data, or playback seeking. Tests use small feed fixtures and temporary databases, covering exact associations, missing images, URL filtering, and safe JSON embedding. Real remote image availability and visual browser rendering have not been verified in this sandbox.

## Exact-link Wikipedia reference imagery

The saved show notes contain eligible Wikipedia article links in **68 of 609 episodes**, covering **86 distinct article URLs**. These are extracted from actual HTML anchor targets in the saved description/content fields. Names in titles and prose are never searched or guessed. Links are normalized only for HTTPS, underscores/spaces, encoding and fragments; the population API may resolve Wikipedia article redirects. This is a source association, not proof that the article's lead image depicts an interview guest or every topic in the episode.

The UI now offers **Linked references** alongside existing publisher artwork. Each available image is labeled **linked reference imagery**, with the exact linked article, API-resolved article title, artist, additional credit if supplied, Commons file page and license link. External images remain off by default under **Load external images**. Neither Wikipedia API requests nor thumbnail requests happen automatically on page load. Once enabled, images are fetched by the browser from Wikimedia or publisher hosts without referrers. Article/source links require a click.

The separate population script only accepts the exact article's API-selected free lead image, and only when the matching Commons file returns a thumbnail, artist attribution, source page, license name and a recognized Creative Commons BY/BY-SA, CC0 or public-domain-mark license URL. Disambiguation pages, absent images, local/non-Commons files, unsupported licenses and missing attribution are skipped. This conservative filter may exclude usable images. It does not choose among arbitrary article images, infer identities, verify the factual content of a photo, or fetch external pages linked from attribution HTML. Attribution markup is reduced to plain text; the Commons source page preserves the full record. Review the linked source before reusing an image beyond this local display.

**Reported population status:** the real run outside the sandbox attempted 86 article lookups and gave 1 episode an attributed image; 80 responses were HTTP 429 Too Many Requests. Those failures do not mean the articles lack usable images. No network requests were made while fixing rate-limit handling, and the real cache was not rewritten or re-populated. The UI distinguishes unfetched metadata from an unavailable lookup. Real image rendering remains unverified here.

To populate on a network-enabled machine, from this project folder:

```sh
python3 -m scripts.build_references --fetch --retry-errors
```

For a small retry pass, add `--limit 5`. This limits article lookups, each of which can issue two API requests. Requests are sequential with a short delay between articles; API redirects are rejected. The script downloads **JSON metadata only**, not image files. It caches each attempted lookup in `data/reference-images.json`, so rerunning resumes without repeating successful lookups. `--retry-errors` retries failures, including network failures. Successful attribution is a dated-in-practice cache snapshot, not a guarantee that upstream attribution will never change; the source links remain available for review.

To inspect/rebuild from existing metadata without any network access:

```sh
python3 -m scripts.build_references
```

Both commands read the saved feed and update the separate static reference catalog embedded in `static/index.html`; the fetch command additionally updates the JSON cache. They do not import `app.py`, connect to SQLite, touch the transcription queue, alter audio/models, or restart anything. Publisher artwork has its own independent embedded catalog and is preserved. **No migration or server restart is required**: reload the page after population. Plain `/wiki/Article` links on language Wikipedia hosts are supported; namespace, mobile-host, index.php and other ambiguous URL forms are intentionally excluded.


### Retrying after Wikimedia rate limits

The script now stops the entire population pass immediately on the first HTTP 429, whether from Wikipedia or Commons. It does not retry automatically, move on to another article/host, or change request identity to evade the limit. Successful entries (including those saved earlier in the same pass) are preserved. Remaining entries are left unchanged; the rate-limited article is marked unavailable for explicit retry.

`Retry-After` is honored as either seconds or an HTTP date. The deadline is saved separately in `data/reference-cooldown.json`. A subsequent `--fetch` invocation makes **zero requests** before that deadline, including when `--retry-errors` is supplied. Missing or malformed Retry-After defaults to a conservative **one-hour cooldown**. A past date allows a later manual retry, but the current pass still stops. The command prints the earliest retry time and exits with status **2** when stopped or blocked by the cooldown. It rebuilds the static catalog from cached data so existing successes remain visible. The deadline is a minimum wait, not a promise that the provider will accept the next request.

For the old 80 failures, Retry-After headers were not retained, so their original deadlines cannot be reconstructed. Wait until later before retrying; do not repeatedly rerun the old script. When ready, use the fixed script:

```sh
python3 -m scripts.build_references --fetch --retry-errors --limit 5
```

After a new 429, wait until the printed time (or longer) before issuing that command again. Do not delete the cooldown file to bypass it. Run only one enrichment process at a time; the script does not coordinate concurrent invocations. Successful records are skipped, and legacy unavailable/429 entries are retried only with `--retry-errors`. Running without `--fetch` remains an offline rebuild and never makes requests. No live-server restart, queue change, or database migration is needed.

## Prepared OpenAI pilot (not started)

A separate, explicitly gated 50-episode pilot is documented in [pilot/README.md](pilot/README.md), with review manifests in [pilot/manifest.csv](pilot/manifest.csv) and [pilot/manifest.json](pilot/manifest.json). It preserves the live Whisper pipeline and database. Selected audio totals 58:55:55, estimated at $15.911625 using the requested $0.0045/minute rate. The pilot is pinned to `gpt-transcribe` using the official model ID and $0.0045/minute rate supplied by the user. It enforces a 25 MB file limit and uses approximate 30-second chunk positions, not word/segment timestamps. Explicit upload/charge approval and operator credentials are still required; no pilot calls were made during preparation.
