# OpenAI transcription pilot — prepared, NOT started

## Reviewable selection and estimate

`manifest.json` is the execution manifest; `manifest.csv` is the human-readable 50-row review copy, including titles, feed durations, seconds, per-episode estimates and enclosure URLs. They were generated from a short read-only SQLite transaction using `mode=ro` and `query_only`, without importing the server code. No live database tables were created or updated.

Selection: first 50 episodes with audio and valid positive feed durations in ascending SQLite episode ID, excluding active batch episode IDs at the snapshot. Selected IDs: **2–51**. Excluded active ID **1**, “ANTIC Interview 470 - Wendy Gorski, Newsbytes News Network.” This is deterministic for that metadata/active-state snapshot, not a random or representative sample of all 609 episodes. The live queue may advance afterward; this pilot never coordinates with or edits it.

- Total: **212,155 seconds = 3,535.916666… minutes = 58:55:55**.
- Estimate at the documented rate supplied by the user, **$0.0045/minute**: **$15.911625**, approximately **$15.91**.
- At 30-second chunk boundaries: **7,098 requests** for the feed durations, before any explicit retries.
- This is an audio-minute planning estimate, not a billing guarantee. Per-request overhead, actual token billing, rounding, model differences and retries can change real charges. `--max-cost` caps the script's cumulative estimate for attempted uploads, including uncertain ones; it cannot cap the provider's actual bill. Set an appropriate provider-side project budget before execution.

## API verification and approval gate

The user supplied the official [gpt-transcribe model page](https://developers.openai.com/api/docs/models/gpt-transcribe), identifying API model ID **`gpt-transcribe`** and **$0.0045 per audio minute**. The review manifest and execution workflow now pin that exact model and rate. The supplied [file transcription guide](https://developers.openai.com/api/docs/guides/speech-to-text) documents **POST /v1/audio/transcriptions**, files up to **25 MB**, and `timestamp_granularities` only for deprecated `whisper-1`. These documentation facts were supplied by the user; the pages were not fetched during this offline task.

The adapter uses multipart `POST https://api.openai.com/v1/audio/transcriptions`, bearer authentication, `model=gpt-transcribe`, `file` (WAV), `response_format=json`, and a JSON `text` response. It rejects empty files and files above **25,000,000 bytes** before constructing a network request, using a conservative decimal interpretation of 25 MB. The 30-second mono 16 kHz chunks are ordinarily far below that cap. It sends no `timestamp_granularities`, streaming, diarization or undocumented timestamp options. Approximate chunk-start positions remain explicitly labeled; neither word nor segment timestamps are claimed. Multipart/response handling is fixture-tested, not live-service tested. `--confirm-api-contract` remains an explicit operator attestation before paid execution, not an unresolved model-selection gate.

No credentials were read or created, and no network requests, uploads or pilot execution occurred during preparation or this documentation update.

Before any run, obtain explicit approval to upload the selected public episode audio to OpenAI and incur charges, review the documented contract and estimate, and have the operator supply an OpenAI API key with suitable access and billing. Sending public audio to OpenAI is still external processing: only the stored metadata, results and search index remain local. No promise is made about provider retention. This preparation is not permission to run the pilot.

## Enable only after approval

Default is offline preview; it does not read the API key:

```sh
python3 -m scripts.openai_pilot
```

After all approval and verification steps, the operator supplies `OPENAI_API_KEY` securely in the process environment (no key file or credential creation is implemented), then may run the following **template**, choosing the estimate ceiling. This command has NOT been run:

```sh
python3 -m scripts.openai_pilot --execute \
  --approve-upload-and-charges --confirm-api-contract \
  --model gpt-transcribe --max-cost 16 --workers 1
```

There is no network run by default and no integration with the live server buttons. Concurrency is bounded to **1 (default) or 2** episode workers, one upload at a time per worker. Run only one pilot process: an advisory lock prevents a second pilot writer. On any worker failure, new work stops; another request already in flight may finish and incur charges. No automatic HTTP retries occur, including rate-limit errors. Respect any provider limits before manually retrying. The existing installed ffmpeg/ffprobe are required; there is no installer or model download.

## Isolation, resumability and approximate playback

All pilot state is under `data/openai-pilot/`: its own `pilot.sqlite3`, FTS index, response JSON files, per-episode source audio and temporary WAVs. It never reads or writes `data/audio/`, Whisper models, `data/work/`, or the live SQLite database during execution. It downloads a separate copy of each approved enclosure only during explicit execution. This avoids file races with Whisper, at the cost of additional disk space and network usage. CPU/network contention with the live worker is still possible; default concurrency is deliberately one.

The pilot DB is bound to the reviewed manifest hash and chosen model. Changing either refuses to reuse that run. A maximum of **50 distinct episodes** is enforced. The planning command refuses to overwrite the existing review manifest. This offline update changed only its previously unresolved model field to `gpt-transcribe`; the 50 selected episodes, durations and cost are unchanged. This changes the manifest hash; a previously initialized pilot DB would refuse a mismatched manifest rather than overwrite data. No pilot DB was initialized or migrated here. Completed chunks are skipped on resume and their FTS rows are unique per episode/start. Each upload has a durable attempt reservation recorded before transmission. An interruption can leave an **uncertain** chunk: it may already have been processed and billed. A normal resume refuses to resend it. Inspect the local response files and account usage before explicitly adding `--retry-uncertain`; that may bill twice, and each attempt counts toward the estimate ceiling. Raw response JSON is saved before the chunk's DB commit, so a crash in between can leave a local response available for review.

Reissue the same approved execution command to resume; it never resumes automatically at startup. Pilot errors and saved text are recorded locally; console progress identifies episode and approximate chunk range. Interrupted downloads restart as whole files. Actual probed duration must be within two seconds of the feed duration; otherwise execution stops for review instead of silently expanding the approved audio scope. Files are kept; no automatic cleanup deletes audio or models.

Chunks are at most **30 seconds**, mono 16 kHz WAV. Search matches point to the **chunk start**, which may precede the matching words by up to approximately 30 seconds. They are not Whisper segment boundaries, word timestamps, or verified quote positions. Splitting can lose context or cut words; no overlap, synthesized timing or alignment is invented.

To generate a standalone searchable local results page after some pilot results exist:

```sh
python3 -m scripts.openai_pilot --report
```

Open `pilot/results.html`. It searches saved pilot text locally and labels approximate chunk ranges. Clicking Listen loads the publisher's episode audio and seeks to that chunk offset. Audio-host/browser seek support applies. Export uses the pilot database read-only and makes no requests. It is an explicit snapshot, not live updating. Existing app metadata and Whisper search remain unchanged; pilot text is not merged into the live index. A unified search integration is a separate future change. **No migration or live-server restart is needed.**

## Offline tests

```sh
python3 -m unittest discover -s tests -p test_openai_pilot.py -v
```

Fixtures verify deterministic selection and read-only DB access, limits, manifest/model binding, chunk deduplication, estimated attempt budget, explicit handling of uncertain uploads, multipart fields without timestamp options, safe local report rendering, and credential/network-free default behavior, pinned model/rate, and upload-size rejection before a request. These tests do not validate real service availability, pricing, recognition quality or model compatibility.

## Offline audit and preflight

See [AUDIT.md](AUDIT.md) for the exact launch order, secure operator credential pattern, isolation checks, measured-WAV budget accounting, in-flight/uncertain attempt behavior, and limitations. `python3 -m scripts.openai_pilot --preflight` checks the manifest, tools, paths and any existing pilot state without credentials or network. The pilot remains unstarted; no live app migration or restart is required.

## Sanitized failure diagnostics (future attempts only)

Future HTTP failures now print and store a curated diagnostic, for example:

```text
http_error; HTTP 401; error_type=authentication_error; code=invalid_api_key
```

The status is numeric. Error `type` and `code` are included only if they exactly match fixed identifiers in `SAFE_ERROR_TYPES` / `SAFE_ERROR_CODES` in the script. Unknown, missing, malformed or non-string identifiers become `unavailable_or_unrecognized`; arbitrary identifier-shaped strings are not accepted. The allowlist includes common authentication/permission, model-access, quota/rate-limit, parameter/audio and server-error identifiers. They are evidence reported by the server, not proof that a request was unbilled or that a specific corrective action will succeed.

At most 64 KiB of an HTTP error body is parsed in memory to extract those two fields. Oversized, malformed or unreadable error bodies yield status-only diagnostics. The response is closed. The key, headers (including request IDs), response messages, URLs, raw error bodies and audio are never added to diagnostics. Other failures use fixed local categories such as `timeout`, `connection_error` or `invalid_response`, without exception text. Normal successful transcript JSON storage remains unchanged.

The sanitized diagnostic uses the existing `chunks.error` column; no migration or state update occurs just by changing this code. The existing uncertain chunk and earlier attempt reservations have not been modified. Future failures remain uncertain, stop new work and retain every reservation. There is no automatic retry, including for HTTP 429. A future explicitly authorized retry adds another full reservation to the cumulative estimate; use **`--max-cost 25`**, not a fresh per-run allowance.

Safe next steps:

1. Run the offline command `python3 -m scripts.openai_pilot --preflight`. It does not read the key or make requests.
2. Existing evidence cannot reveal the original HTTP status. Do not delete/edit the uncertain chunk or its reservation to bypass the guard. Wait for account logs if you prefer not to risk another billed attempt.
3. Only when choosing a new paid attempt, use the previous hidden-prompt Terminal procedure and add **`--retry-uncertain`** to the launch, retaining **`--max-cost 25 --workers 1`**:

   ```sh
   python3 -m scripts.openai_pilot --execute \
     --approve-upload-and-charges --confirm-api-contract \
     --model gpt-transcribe --max-cost 25 --workers 1 \
     --retry-uncertain
   ```

   The key must already have been supplied through the hidden prompt in that process environment; never paste it into chat or the command. This is a launch template, not a command executed during this change. **It is not a one-request probe:** if the retry succeeds, normal pilot processing continues until completion, a failure, interruption, or the estimate ceiling. An uncertain retry could be billed again. To avoid further paid work, do not launch it.
4. If another failure occurs, stop and review the sanitized status/type/code. Those diagnostic fields can be shared without sending the key, headers, audio or raw responses. Do not repeatedly retry 429/quota/access failures. The reported estimate remains separate from actual account charges.

This change was verified only against synthetic responses and temporary project databases. No network call, credential access, download, pilot execution, live database/queue change, or mutation of existing pilot state occurred. No restart of the existing app is needed.
