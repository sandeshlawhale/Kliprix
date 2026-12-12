# 08 — Data models and storage

## Data directory (`DATA_DIR`, default `./data`, gitignored, created on startup)
```
data/
├── db/app.sqlite            # SQLite (WAL mode)
├── downloads/<video_id>/    # source.mp4, info.json, chat.json, audio.wav
│   └── signals/             # audio.json, motion.json, chat.json (1-second grids)
│   └── candidates.json, transcript.json, selection.json
│   └── clip_picks.json (D-071), selection_trace.json (D-082)   # for the dev check tools
├── work/<clip_id>/          # cut.mp4, crop.mp4, captions.ass (temp, deletable)
├── previews/<clip_id>.mp4
├── thumbnails/<clip_id>.jpg
├── exports/<batch_id>/<video_slug>/clip_01_<slug>.mp4
├── models/                  # whisper + mediapipe model cache
├── ratings/                 # dev tools only: clip_ratings.json (D-071), moments/<platform>-<source id>.txt (D-082)
└── logs/app.log             # rotating, never contains keys
```
`video_id` is the internal UUID. Folder and file names are slugified (ASCII, no spaces). Paths stored in the DB are **relative to DATA_DIR**.

## SQLite (SQLAlchemy 2.0 + Alembic migrations; every schema change = a migration)
Pragmas on connect: `journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=5000`.

```
settings(key TEXT PK, value_json TEXT)

llm_credentials(id INT PK, name, provider, model, base_url, api_key_enc TEXT, use_at_start INT, saved_at)
  one row per saved key (D-084, migration 0008 added name and use_at_start); api_key_enc: Fernet token; the
  encryption key is DATA_DIR/secret.key (DPAPI-wrapped on Windows) (D-053). use_at_start = 1 on at most one
  row: the saved key used last, loaded at start. name '' means "show the provider's name".

batches(id PK, created_at, status, title, style_json, last_activity_at)   (last_activity_at: D-055, set on create, More clips and Resume; history order)
  status: queued | running | paused | done | partial | failed | cancelled   (paused: D-049)

videos(id PK, batch_id FK, position INT, url, platform, source_id, title, channel,
       duration_s REAL, thumbnail_path, has_chat INT, status, stage, progress REAL,
       error_code, error_message, source_path, created_at, updated_at)
  status: queued | running | done | failed | cancelled
  stage: inspect | download | chat | audio | motion | candidates | transcribe | select | clips

clips(id PK, video_id FK, batch_id FK, idx INT, status, stage, progress REAL,
      start_s REAL, end_s REAL, title, youtube_title, youtube_description,
      hashtags_json, linkedin_post, reason, score REAL,
      caption_style, caption_language, crop_mode, blur INT,
      words_json,                      -- [{text,start,end}] relative to clip start (a montage: its played time)
      blur_boxes_json,                 -- [{start,end,x,y,w,h}] manual blur boxes (D-048, migration 0004)
      parts_json,                      -- [[start,end],...] planned montage parts, source s (D-051, migration 0005)
      montage INT,                     -- 1: play only the parts (inside the trim); 0: the whole range
      edited INT, thumbnail_path, preview_path, export_path,
      error_code, error_message, created_at, updated_at)
  status: queued | running | done | failed | cancelled
  stage: cut | face_crop | captions | render | preview

jobs(id PK, kind, ref_id, status, attempts INT, priority INT, payload_json,
     error_code, error_message, created_at, started_at, finished_at)
  kind: video_pipeline | clip_render | clip_preview
  status: queued | running | paused | done | failed | cancelled   (paused: D-049)
```
Indexes: `videos(batch_id)`, `clips(video_id)`, `clips(batch_id)`, `jobs(status, priority, created_at)`.
Deleting a batch cascades to videos, clips, jobs; files are removed when `delete_files=true`.

## State machines
- Job: `queued → running → done | failed | cancelled`. On startup `running → queued`. Pause (D-049): `queued | running → paused`, resume `paused → queued`.
- Batch pause (D-049): `queued | running → paused → queued | running`; a paused batch stays paused until resume or cancel, even across a restart.
- Video: `queued → running(stage…) → done | failed`. A video is `done` when its clips exist; clips render afterwards as their own jobs.
- Clip: `queued → running(cut→face_crop→captions→render) → done | failed`. Editing a done clip sets `edited=1`; preview/export create new jobs.
- Batch status is derived: all videos done and ≥1 clip done → `done`; some failed → `partial`; all failed → `failed`.
- Queue order: batch creation order, then video position, then clip index. Edit/preview jobs have higher priority than the remaining background clips so the user is not left waiting. **D-072:** all clip jobs go before any video job (even a resumed one), so a video's clips are rendered before the next video starts.

## File formats (JSON, UTF-8, versioned with `"version": 1`)
`signals/<name>.json`: `{ "version":1, "hz":1, "values":[...] }`
`candidates.json`: `{ "version":1, "items":[{ "peak_t":312, "start":287, "end":347, "score":0.82, "signals":{"chat":0.9,"audio":0.7,"motion":0.6} }] }`
`transcript.json`: `{ "version":1, "language":"en", "engine":"parakeet"|"whisper" (D-028; missing = whisper), "segments":[{ "start":290.1, "end":294.8, "text":"...", "words":[{"text":"no","start":290.1,"end":290.3}] }] }`
`selection.json`: `{ "version":1, "clips":[{ "start":288.4, "end":340.2, "title":"...", "youtube_title":"...", "youtube_description":"...", "hashtags":["..."], "linkedin_post":"...", "reason":"...", "score":0.9, "needs_extended":false, "from_llm":true, "moment_type":"clutch", "quality":["setup includes clutch_call (E3)"], "parts":[[288.4,300.1],[312.0,340.2]], "setup_at":null }] }` (D-051: `parts`, the montage's source ranges (empty for one piece), and `setup_at`, the LLM's far setup line; D-050: `score` is the combined quality score; `moment_type` and `quality`, the context engine's notes, are optional and default to empty in older files)
`selection_trace.json` (D-082, appended by every selection run): `{ "version":1, "runs":[{ "origin":"first run"|"more clips", "at":"2026-12-12T10:00:00+00:00", "drafts":[{ "start":4650.0, "end":4710.0, "score":0.85, "note":"prompt id 3" }], "pool":[...], "review":[{ ..., "note":"kept by reviewer; passed the bar" }], "checked":[{ "start":4665.0, "end":4720.3, "score":null, "note":"passed after moving to the setup" }], "chosen":[...] }] }`. `checked` (D-083): every final-check decision, "passed", "passed after moving to the setup", "dropped: setup outside the clip", "dropped: touches another clip after an edge move", "not judged (no answer), kept"; review notes may also say "kept in reserve for the floor". Read only by `app.cli.check_moments`.

## Retention
`source_policy`: `delete` removes `downloads/<video_id>/source.mp4` and `audio.wav` after all clips of the video finish (keeps signals, transcript, selection so edits still work) **and keeps each clip's `work/<clip_id>/cut.mp4`** (which includes 5 s handles before and after). Trimming beyond those handles needs the source, so with `delete` the editor limits trim to the handles and says so (`source_bounds` in the API reflects this). `keep` leaves everything. `ask` shows a dialog when a batch finishes. Show the warning banner when total size > `storage_warn_gb`. Never delete anything without a user action or an explicit policy.
