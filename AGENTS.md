# AGENTS.md

## Project and source map

Python 3.10+ CLI for downloading Telegram document media, including audio, through
Telethon. Channels are scanned sequentially; downloads run in concurrent `asyncio`
tasks. Runtime state is per-channel JSON. User setup and options are in [README.md](README.md).

| File | Responsibility |
|---|---|
| `src/main.py` | Argument parser, command dispatch, top-level results and errors |
| `src/app.py` | `SessionRunner`, client/component lifecycle, session limits, statistics and cleanup |
| `src/config.py` | YAML merge, required-field validation, getters and directory creation |
| `src/telegram.py` | Authentication, entity resolution, chronological message parsing, document locator reconstruction, `DownloadConnections` |
| `src/channels.py` | Channel paths, pre-download filters, scan/queue orchestration and checkpoint callbacks |
| `src/download.py` | Skip checks, naming, download, duration validation, normalization and file registration |
| `src/renamer.py` | Pure filename cleanup functions |
| `src/runtime.py` | Priority queue, retries, rate limiter, workers, coordinator, progress data and the final summary |
| `src/models.py` | Typed messages, requests, outcomes and persisted-state models; dictionary adapters |
| `src/state.py` | Atomic JSON writes, scan checkpoints, downloaded-file registry, blacklist and state discovery |
| `src/logger.py` | Shared logger, rotating file handler, safe console output and transcript helpers |
| `src/webapp.py` | FastAPI app (`create_app`, `run_web`), `/api/*` routes, error bodies, Host/Content-Type guards, static UI |
| `src/web_session.py` | `WebSessionManager`: one background `SessionRunner`, start/stop, status, statistics, cleanup |
| `src/web_logs.py` | `LogBuffer` ring buffer handler with SSE subscriber fan-out; `attach_log_buffer()` |
| `src/web_config.py` | `WebConfigService`: masked config read, validated partial update, local/base YAML writes |
| `src/web_auth.py` | `TelegramAuthService`: phone/code/2FA login, cancel, log out, cached status, channel titles/usernames/ids |
| `src/web_static/` | Vanilla ES module frontend (`index.html`, CSS, JS, fonts); no build step |

Check the responsible implementation and its callers before documenting behavior.
Defaults in getters can differ from the values supplied by `src/config.yaml`.

## Working conventions

- Inspect `git status --short` and the existing diff before editing; preserve unrelated work.
- Keep the flat import model: `from config import ConfigLoader`, not isolated `from src...` imports.
- Match existing formatting: four spaces, type hints for meaningful interfaces, `Path` for paths.
- Preserve `DownloadRequest` context (`file_tracker`, `download_dir`, `outcome_callback`)
  and `extra_fields` when converting between typed objects and dictionaries.
- Keep Telegram I/O asynchronous and preserve the shared tracker/rate-limiter locks.
- Use the existing `requirements.txt` and `unittest` workflow. Reuse `venv` when available;
  installation instructions are in README. No formatter or linter is configured in this repo.
- Keep tests focused on download/filter behavior, file preservation and persisted paths.
  Reuse existing tests; check cosmetic filename rules with read-only examples/corpus runs
  rather than adding a test file or a large case list for every cleanup pattern.

## Configuration and side effects

- CLI default: `src/config.yaml`. `ConfigLoader` loads the selected base file, then
  deep-merges a sibling `local_config.yaml`; lists and scalar values are replaced.
  A local file that exists but cannot be read or parsed raises `ConfigError`: the base
  alone would run with its example channels.
- For a partial local override, run with the base config (or no `--config`). Passing
  `--config src/local_config.yaml` makes that file the base; required sections must
  then exist in it. There is no automatic load of `src/config.yaml` in that case.
- Required keys: `telegram.api_id` (integer), `telegram.api_hash`, `channels`,
  `download.output_dir`, `filters.file_types`, `filters.formats`.
- Relative config/output paths use the working directory. Run commands from the repo root.
  The Telethon session path is fixed relative to the source tree: `<repo>/telegram.session`.
- `ConfigLoader` creates directories. `SessionRunner` also opens/appends the log, including
  in utility modes. Use temporary configs/output directories for synthetic checks.
- `--workers` changes the in-memory config for the current run only. Use positive values.
- Worker-pool shutdown has a hard-coded five-second timeout.
- Never print or commit local credentials, session files, logs or downloaded media.
  `.gitignore` covers `local_config.yaml`, sessions, `*.log` and `data/`; custom output
  locations and rotated log suffixes are not universally covered.
- Keep the log destination derived from `download.output_dir`; do not add `logging.file`.

## Runtime and persistence contracts

### Scan and queue

- `MessageParser.parse_messages()` uses `reverse=True`, then `min_id` for a saved
  checkpoint or `offset_date` for the configured start date. Checkpoints take precedence:
  `MediaFilter` also ignores `filters.date.from` while resuming, otherwise it would skip
  new messages and move the checkpoint past them. Sessions never rewrite the date.
  `filters.date.to` is applied here, not in `MediaFilter`: the scan ends at the first later
  message without yielding it, so the checkpoint stays before it.
- Before the coordinator starts, `SessionRunner._count_files()` runs the same scan and
  filters over all channels with `counting=True` to get the total. It must not register
  messages or keep requests: file references expire, so the real scan reads them again.
  Percent and time left are estimates from message IDs (`runner.counting`, `counting` in
  `/api/session`). A failed count only logs a warning. `expected_files` is dropped once
  scanning ends, so progress then uses the real queued total.
- A scan error raises `ScanError`. `run_download_session()` continues with the other
  channels, finishes queued downloads, fills in the totals and then raises one `ScanError`
  naming every unfinished channel. Any other error stops the session at once.
- `ChannelProcessor` registers messages in scan order. No media, invalid locator and
  pre-download filter rejection produce `skipped`; queued messages finish via callbacks.
- Session limits count newly queued tasks across all channels, including tasks later
  skipped or failed. The smaller positive config/CLI limit applies; zero adds no limit.
- Queue identity is `(channel_id, message_id)`; priority starts at message ID.
  Every download allows up to three attempts. The worker repeats them itself after
  `RETRY_DELAY_SECONDS`; do not requeue instead: a scan keeps the bounded queue full, so
  workers waiting for a free place in it would block each other and the scanner.
  `is_session_error()` separates failures of the network, account or disk (also a missing
  base download directory), which end as `critical`, from failures of one file, which end
  as `failed`. Do not add errors one file can cause on its own: they would block the
  channel at that file for ever. Accounting must balance queue `put`, `task_done` and
  `join`: one `task_done` per queued file, after its last attempt.
- The shared rate limiter runs before each worker download attempt; a `skipped` outcome
  returns its token. It does not limit every Telethon request or file-transfer chunk.
- Queue rejection raises in `ChannelProcessor`. Recorded queue critical failures raise in
  `DownloadCoordinator.add_download_task()` and `wait_completion()`, so a scan stops at the
  next file it would queue, not immediately.

### State files

- Each channel has `scan_state.json`, `download_state.json` and a `downloads/` directory
  under `{sanitized_title}_{config_channel_id}`. Only the title is sanitized; the
  configured identifier is preserved. Discovery uses immediate children of `output_dir`.
  Folders are never renamed: `TrackerManager` uses the current title's folder if it holds
  a state file, otherwise the most recently modified folder with the same stored
  `channel_id`. Get channel paths from `TrackerManager`, not from the title.
- Both state stores currently default to `schema_version: 2`. Legacy
  `message_tracker.json` / `file_tracker.json` are not discovered or migrated.
- `MessageTracker` commits only the contiguous prefix of registered messages whose
  outcomes are `completed`, `skipped` or `failed`. Pending/`critical` messages block
  advancement. Preserve this ordering when changing callbacks or worker behavior.
- The persisted checkpoint is `last_safe_message_id`, not the last message scanned.
  A normal terminal failure can be passed by the next run; resume is not an automatic
  retry of every unsuccessful download.
- `downloaded_files` is keyed by file-content MD5, hashed in `asyncio.to_thread` outside
  the tracker lock so a large file does not stall the other workers, and stores
  message/path metadata;
  `blacklisted_message_ids` is per-channel. Do not describe it as a global deduplicator.
  Stored `filename`/`file_path` describe the registered file after naming/normalization;
  the original Telegram filename is not stored separately.
- JSON writes use a sibling `.tmp`, `fsync` and `Path.replace()`. Keep atomic replacement.
  Reads and the replace retry briefly on `PermissionError`: on Windows `/api/stats` and a
  running session block each other. Loading merges defaults with JSON; it does not validate
  schema versions. A missing file means empty state; a damaged one raises `StateFileError`
  and is never overwritten. Statistics and cleanup log it and leave that channel out.
- `--cleanup` only removes missing-file registry entries, after copying the registry to
  `download_state.json.<timestamp>.bak`. It does not delete media, clear the blacklist,
  reset scan checkpoints or schedule re-downloads. `GET /api/cleanup` returns the counts
  (`missing`, `total`) without changing anything, or 409 while a session runs.
- `--stats` reads stored counts from all discovered channel folders, including channels
  absent from the current config; it does not validate file integrity. The web UI's resume
  point (`last_track`, `files_after_checkpoint`, `last_activity`) is derived from the same
  files, so cleanup can remove the track it names without affecting the checkpoint.

### Download, naming and filters

- Type/extension/size/date filters run before queueing. `filters.duration` also checks
  Telegram audio duration before queueing. `get_audio_duration_seconds()` accepts
  positive, finite numeric values, excluding booleans. Usable metadata bypasses the
  post-download probe. Missing or invalid duration falls back to `ffprobe` on `PATH`
  (run through `asyncio.to_thread`, 60-second timeout) against the `.part` file, before
  promotion, normalization and tracking. Both duration limits unset means no probe. The fallback
  deletes and skips out-of-range files; probe or deletion errors return `failed`.
  Existing-file skip paths bypass the fallback.
- Transfers are atomic. `_transfer_to_part_file()` downloads into a sibling
  `<stem>.<message_id><ext>.part`, compares the written size against the Telegram
  `file_size` and only then does `os.replace()` publish the generated destination.
  If the destination appeared during the transfer, the file is published as
  `<stem>__<message_id><ext>`; keep that check and the replace free of `await`.
  A short transfer returns `failed` (the worker retries); a `finally` removes the
  scratch file on every failure path, so a partial file never reaches a final path.
  Keep the promotion atomic and keep the scratch cleanup. No byte-offset resume exists:
  an interrupted transfer restarts from zero.
- Before transfer, skip checks use the blacklist, tracked message/path and ordinary
  generated destination path. Existing files can be registered without re-downloading.
  Both `FileTracker.should_skip_file()` and the destination check treat a file shorter
  than its recorded/declared `file_size` as incomplete and re-download it; size is the
  only completeness signal, content is not re-verified. Exception: a destination published
  in this session for, or registered to, another message with a different size is left
  alone, and `<stem>__<message_id><ext>` is checked and used instead.
- An existing normalized destination alone does not skip a transfer. After downloading,
  normalization collisions compare file sizes and bytes in a worker thread. Only a
  verified identical download is deleted and reported as skipped; different content or
  comparison errors keep the new file under its generated name. Preserve detected
  rename-collision handling and register the actual retained path.
- `normalize_track_names` defaults to false. `analyze_track_name` is pure and receives
  the actual extension and message ID. It cleans terminal `__digits`, underscores,
  release/key markers, technical/mastering suffixes and recognized separated `Copy`
  suffixes. Known mixes/version groups move to the end before square-bracket labels.
  Standalone vinyl positions (`A`-`D` plus one or two digits), including a trailing
  dot/parenthesis, move to the beginning. In `04 B2. Title`, the numeric ordinal is
  removed only when the pair starts the name or a dash-separated field; `B2` is retained. Ordinary
  numeric positions otherwise remain.
- Split version repair joins only `Original`, `Extended`, `Radio` or `Original Extended`
  immediately before a bare parenthesized `Mix`, `Edit`, `Remix`, `Version` or `Rework`.
  It leaves complete groups such as `(Original Mix)` and title words such as `Full`,
  `Long`, `Deep` intact. Preserve musical versions and punctuation in initials/ellipsis;
  unknown or ambiguous fragments must not be removed by broad substring rules.
- The analyzer returns the name plus change/warning identifiers; unsafe results fall
  back to the input stem. The downloader calls it once per attempt before transfer (again
  only if the destination name changes) and reuses the predicted path after duration checks.
  Internal cleanup repeats to a fixed point. `normalize_track_name(str)` remains the context-free string wrapper.
- Filename template errors fall back to `file_<message_id><extension>`. Audio template
  fields are only provided when Telegram audio metadata is available.
- Download errors never blacklist a message; nothing in `src/` writes the blacklist now.
  `add_blacklisted_file()` / `remove_from_blacklist()` remain the operator-facing API and stored entries are still
  honored by `should_skip_file()`.
- `DownloadConnections` gives each running transfer its own `MTProtoSender` (reused when
  idle, dropped after an error) because Telegram limits speed per connection (about
  5 MB/s measured) and Telethon's `download_media` shares one per data center. It
  requests 512 KB parts in order and waits out `FLOOD_WAIT`/`FLOOD_PREMIUM_WAIT` up to
  60 seconds each. Opening a connection and each reply are limited to `REPLY_TIMEOUT`; the
  limit wraps the sender, not `_call`, because Telethon sleeps through short flood waits
  inside `_call`. It relies on private Telethon APIs; recheck it when changing the
  pinned version. `SessionRunner.close()` closes these connections.
- `TelegramDocumentLocator` reconstructs a `Document` from request fields, reusing the
  document's real `dc_id` (`1` only when the field is absent) so downloads do not pay a
  `FileMigrateError` round trip per file. It does not fetch a fresh message or refresh an
  expired file reference.

### Web UI

- `src/main.py --web [--host] [--port]` calls `run_web()` (default `127.0.0.1:8766`).
  There is no authentication. `TrustedHostMiddleware` allows `127.0.0.1`, `localhost`,
  `[::1]` plus the bound host when it isn't a wildcard. POST/PUT/DELETE under `/api`
  require `Content-Type: application/json` (else 415) as the CSRF guard; no CORS.
- Web sessions call `initialize_client(interactive=False)`; an unauthorized session raises
  `TelegramNotAuthorizedError` (state `failed`, code `not_authorized`), never `input()`.
  `/api/session/start` checks auth first and returns 412. Login goes through
  `TelegramAuthService` only.
- `GET /api/channels` returns the title, username and id of configured channels, keyed by
  the configured value. `TelegramAuthService.channels()` resolves them once and keeps them
  in memory; during a session or pending login only known entries are returned. Views fall
  back to the configured value, so failures here must never block a page.
- `WebSessionManager` runs one session at a time. Start, cleanup, config writes and auth
  changes return 409 while it is `connecting`/`running`/`stopping`. Stop cancels the task;
  the checkpoint only covers the committed prefix, so the next run resumes from it.
- `SessionRunner` construction resets logger handlers, so `attach_log_buffer()` must run
  again after it (and after a failure). Keep `attach_log_buffer()` idempotent.
- `WebConfigService.update()` validates first, then writes to the sibling
  `local_config.yaml` only values that differ from the base (equal values are removed).
  `filters.date.from` is never stored locally: it goes to the base via
  `ConfigLoader.set_date_from()`. Writes are
  atomic (`.tmp` + `replace`); a reload failure restores both files. The plain
  `api_hash` is never returned; an empty one keeps the current value.
- Tests inject fake services/clients and temporary configs; they must never open, copy or
  delete `<repo>/telegram.session*` or connect to Telegram. `httpx` isn't installed, so
  don't use `fastapi.testclient`; `tests/test_webapp.py` calls the ASGI app directly.

## Logging

- Obtain `telegram_music_downloader` via `get_logger()`; configure handlers centrally.
- `console.log` uses UTF-8, append mode, 10 MiB rotation and five backups. Runtime
  events and summaries obey `logging.level`.
- Keep event markers ASCII (`[OK]`, `[SKIP]`, `[FILTER]`, `[FAIL]`, `[CRITICAL]`,
  `[COUNT]`, `[QUEUE]`, `[RENAME]`, `[WORKER_N]`). Use `format_critical_message()` for critical output.
  Existing diagnostics and summary lines do not all have a marker.
- Use `emit_session_message` / `emit_session_lines` for output that belongs in the
  transcript. They can still print when `logging.console` is false; that option only
  removes the console log handler. Blank lines are omitted from the log.
- Keep queue/token internals at DEBUG; retain useful channel/message/file context on errors.

## Verification

Run from the repository root with the existing environment (PowerShell):

```powershell
.\venv\Scripts\python.exe src/main.py --help
.\venv\Scripts\python.exe -m unittest tests.test_app
.\venv\Scripts\python.exe -m unittest tests.test_runtime
.\venv\Scripts\python.exe -m unittest tests.test_state
.\venv\Scripts\python.exe -m unittest tests.test_logging
.\venv\Scripts\python.exe -m unittest tests.test_web_session tests.test_web_config tests.test_web_auth tests.test_webapp
# Full suite when scope warrants it; do not repeat each module and then the suite.
.\venv\Scripts\python.exe -m unittest discover -s tests
.\venv\Scripts\python.exe -m compileall src tests
git diff --check
```

| Tests | Contract focus |
|---|---|
| `tests/test_app.py` | Disk-backed stats/cleanup, duration config |
| `tests/test_runtime.py` | Whole sessions (session errors, broken scans, end date), channel queueing/checkpoints, request conversion, metadata duration/fallback, normalization collision and retained paths, download integrity (truncated/interrupted transfers, incomplete-file replacement, same-name tracks), reply timeouts, retries, rate-limit refunds, shutdown, locator |
| `tests/test_state.py` | Persisted fields, damaged-file errors, locked-file retries, renamed-channel folders, safe checkpoint prefix and restart outcomes |
| `tests/test_logging.py` | Shared handlers, session transcript, concurrent writes, component log messages |
| `tests/test_web_session.py` | Single active session, non-interactive auth failure, stop/cancel, statistics, cleanup count and backup |
| `tests/test_web_config.py` | Validation errors, local-only diff writes, `filters.date.from` base rule, masked `api_hash` |
| `tests/test_web_auth.py` | Phone/code/2FA flow, error codes and channel details with a fake client |
| `tests/test_webapp.py` | Host and Content-Type guards, cleanup count route, asset caching, config errors |

Choose the smallest relevant check. Documentation-only changes need source/example
validation, not new tests. Existing tests use temporary state and fake Telegram clients;
duration tests stub the probe, so they do not prove a real `ffprobe` installation works.
Do not run live Telegram authentication/downloads unless the task requires them.
