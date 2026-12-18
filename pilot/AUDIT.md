# Offline pre-execution audit

The pilot was **not started**. This audit made no requests, accessed no credentials, and did not open the real archive database, change the live queue, or inspect/change the audio cache. All executable verification used fixtures in temporary project directories.

## Launch and preflight

From the project root, the offline commands are:

```sh
python3 -m scripts.openai_pilot
python3 -m scripts.openai_pilot --preflight
```

The first validates the reviewed manifest and prints its estimate. The second additionally checks ffmpeg/ffprobe availability, rejects symlinks and hard-linked pilot files, and (if a pilot database exists) reads it read-only to verify its manifest/model binding and that recorded episode IDs are a subset of the reviewed selection. Neither command accesses the API key, downloads/probes audio, creates the pilot DB, or opens the live archive. Preflight cannot establish account access, upstream audio availability, real file duration or recognition quality offline.

The manifest remains 50 episodes, IDs 2–51, totaling 212,155 feed seconds (58:55:55), estimated at $15.911625. ID 1 was active and excluded at the original snapshot. The live queue may have advanced; there is no live-queue inspection or coordination during execution. The hard limit is at most 50 distinct episode IDs per manifest/run; a changed manifest/model is rejected against saved state, and saved episodes outside that selection are rejected. Do not remove pilot state to reset the accounting.

Only after explicit approval for uploads/charges, and operator provisioning of a billed API account, may the operator use this launch command (not run during the audit):

```sh
python3 -m scripts.openai_pilot --execute \
  --approve-upload-and-charges --confirm-api-contract \
  --model gpt-transcribe --max-cost 16 --workers 1
```

Execution repeats preflight before reading the key. It then creates only the dedicated pilot directory, acquires a nonblocking process lock, binds the separate pilot DB to the manifest/model and starts at most one worker by default (two only with `--workers 2`). Approval flags are explicit operator attestations; they are not interactive confirmation dialogs. No execution action is attached to the existing app UI.

## Credentials

Only approved execution reads `OPENAI_API_KEY` from its environment. It does not load dotenv files, keychain entries or credential files, and does not print/store the key. Avoid placing the literal key in a command line, shell history, chat, logs or the manifest. One optional **operator-only** Bash pattern is a subshell with hidden input:

```bash
(
  read -r -s -p 'OpenAI API key: ' OPENAI_API_KEY
  printf '\n'
  export OPENAI_API_KEY
  python3 -m scripts.openai_pilot --execute \
    --approve-upload-and-charges --confirm-api-contract \
    --model gpt-transcribe --max-cost 16 --workers 1
)
```

This pattern has not been run. The key exists in the pilot process environment/memory and is sent as an Authorization header to OpenAI; it is not invisible to privileged/local process inspection. The subshell avoids leaving it exported in the parent shell. The audit fixed ffmpeg/ffprobe inheritance: those child environments explicitly omit `OPENAI_API_KEY`. API redirects are rejected, and API failure bodies/headers are not persisted in error messages.

## Audio and storage

Audio comes from the exact public enclosure URLs recorded in `pilot/manifest.json` and `manifest.csv`. On approved execution the pilot downloads its own copies into `data/openai-pilot/<id>/source.audio`. It never reuses or modifies the live `data/audio/` cache. Publisher/CDN audio redirects may occur through the standard HTTP client; they carry no OpenAI key. An interrupted download leaves `source.partial` and restarts from zero on the next explicit run; completed pilot copies are reused. There is no download-size/disk-quota enforcement or content checksum, so operator disk space and trusted source availability remain necessary.

ffprobe checks each downloaded file before that episode's first upload. Actual duration must be finite, positive and within two seconds of its feed duration; otherwise the pilot stops. This check is per episode, not an upfront probe of all 50: earlier episodes can already have incurred charges before a later mismatch is discovered. Within tolerance, the actual media duration determines chunk boundaries. ffmpeg generates no-overlap mono 16 kHz PCM16 chunks of at most 30 seconds.

The audit added measured WAV checks: file size, sample format, frame count, truncation and maximum 30-second duration. Requested versus actual chunk duration must agree within 0.05 seconds. Approximate saved end positions and attempt estimates use **actual WAV frame duration**, not the feed estimate. Files over 25,000,000 bytes are rejected before request construction.

Only `data/openai-pilot/` holds execution state: pilot SQLite + FTS, attempt ledger, source copies and response JSON. The standalone report is `pilot/results.html`. The live app, metadata SQLite, Whisper chunks/models, queue and work directory are unchanged. File alias checks now reject symlink/hardlink routes into those resources. This is a local single-operator guard, not a security boundary against a malicious process racing path replacement. Running two transcription workloads can still compete for CPU, bandwidth and disk.

## What the budget does and does not guarantee

For each attempted upload:

`estimated USD = actual WAV frames / 16000 / 60 × 0.0045`

Before transmission, under the worker lock, the pilot sums **all persisted attempts** and checks whether adding the new reservation would exceed `--max-cost`. It writes the reservation and uncertain chunk status durably before releasing the lock and calling OpenAI. Thus a second worker sees the first worker's in-flight reservation. There is no rounding down or per-invocation reset.

- Completed chunks are skipped and consume no new reservation.
- Failed, timed-out, interrupted and otherwise uncertain uploads retain their full reservation, even when the provider may not have charged. Reservations are not refunded automatically.
- Ordinary resume refuses an uncertain chunk. After reviewing local response files and provider usage, `--retry-uncertain` permits another attempt, adding a new full reservation; it may be billed twice.
- If a crash happens after saving response JSON but before committing completion, the chunk remains uncertain. The local JSON can be reviewed; it is not silently re-uploaded or automatically reconciled.
- `--max-cost` applies to the cumulative attempt estimate in that pilot DB. Raising it authorizes additional estimated spend. Deleting/replacing state defeats historical accounting and is not a supported budget reset.
- On failure, no new queued work starts once the stop flag is observed. Already-reserved in-flight requests may finish, incur charges, and save results. Their estimates were already counted. No automatic retries occur, including for 429 responses.

**This cannot guarantee a total dollar charge.** It guarantees only that reservations at the supplied audio-minute rate do not exceed the selected estimate ceiling. Provider billing rules, rounding, minimums, price changes, duplicate processing and uncertain outcomes may differ. Do not treat provider budget alerts as hard enforcement without verifying their behavior. A $16 ceiling leaves only $0.088375 above the feed-duration estimate, so retries or actual-duration differences can cause the pilot to stop before all 50 finish. Check actual account usage; choose any additional budget explicitly.

## Search and playback

The pilot persists text both as chunks and in its own SQLite FTS index. Results **do not appear in the existing app** and are not merged into live metadata/Whisper search. Export explicitly, without network or credentials:

```sh
python3 -m scripts.openai_pilot --report
```

Open `pilot/results.html` locally. Its current search is a case-insensitive substring filter across exported titles/text, not a query against FTS. It is a snapshot: re-export after more results complete. Clicking Listen streams the original publisher URL, seeking to the approximate chunk start; it does not play the separate local audio file. Nothing streams until a click. Matching words may occur later in the 30-second chunk; no word/segment timestamps or verified quote alignment are claimed. Browser/audio-host seeking support still applies.

## Fixes, tests and remaining blockers

Fixed: linked-file isolation escapes; subprocess key inheritance; unmeasured chunk-duration accounting; and missing validation of saved episode membership before resuming. Added an explicit offline `--preflight` command. The original manifest/model binding, unique episode limit, no-default-run behavior and separate database design remain intact.

Fixture tests cover read-only planning, the 50-episode bound, manifest/model mismatch, out-of-selection saved episodes, file-alias rejection without target changes, measured chunk costs, two-worker in-flight reservation, failed/uncertain retries, deduplication, upload-size limits, API field serialization, safe approximate report output, credential-free defaults/preflight and sanitized subprocess environments.

Remaining execution prerequisites: explicit upload/charge approval, operator-supplied API credentials and account access, installed tool availability confirmed by local preflight, disk space, and acceptance of estimated rather than guaranteed spend. Current model/API facts are based on documentation supplied by the user; live endpoint compatibility, audio availability, accuracy and actual billing have not been tested. No restart or migration of the existing app is required.

## Follow-up: diagnostic visibility

The original failure preserved only `HTTPError`, which cannot establish its HTTP status or cause. Future attempts now sanitize HTTP failures into numeric status and exact allowlisted error type/code; unknown values are replaced with a fixed marker. Raw errors, headers and exception messages are excluded. See the diagnostics section in [README.md](README.md) for the bounded parser, redaction rules and explicit future retry procedure. This update does not retroactively alter the uncertain chunk, refund reservations, or initiate a retry. The approved launch ceiling is now **$25 cumulative estimated attempts**; the $16 examples earlier in this audit describe the original preparation, not the latest approved amount.
