# 07 — API contract

Base path `/api`. JSON unless stated. IDs are UUID strings. Times in seconds (float) relative to video or clip start. Timestamps in ISO 8601 UTC. FastAPI + Pydantic v2 models are the source of truth; `/openapi.json` must match this document.

## Error shape (all non-2xx)
```json
{ "error": { "code": "VIDEO_PRIVATE", "message": "This video is private.", "details": {} } }
```
Codes: `INVALID_URL`, `UNSUPPORTED_HOST`, `TOO_MANY_VIDEOS`, `VIDEO_PRIVATE`, `VIDEO_AGE_RESTRICTED`, `VIDEO_UNAVAILABLE`, `GEO_BLOCKED`, `DOWNLOAD_FAILED`, `DOWNLOADER_OUTDATED`, `FFMPEG_MISSING`, `LLM_NOT_CONFIGURED`, `LLM_AUTH_FAILED`, `LLM_RATE_LIMITED`, `LLM_BAD_RESPONSE`, `TRANSCRIBE_FAILED`, `MODEL_DOWNLOAD_FAILED`, `RENDER_FAILED`, `DISK_FULL`, `NOT_FOUND`, `VALIDATION_ERROR`, `CONFLICT`, `INTERNAL`.
Messages are human-readable and never contain keys, tokens, or full file-system paths.

## System
- `GET /api/health` → `{ "status": "ok", "version": "x.y.z" }`
- `GET /api/system` → `{ ffmpeg: {found, version, libass}, python, ram_gb, gpu: bool, whisper_auto_model, supported_hosts: ["youtube.com","youtu.be"], disk_free_gb, ytdlp_version, transcribe_engines }` (`transcribe_engines`: D-030)
- `GET /api/system/downloader-release` → `{ installed, latest, update_available }` (newest yt-dlp on PyPI, fetched at most every 6 h; `latest` null and `update_available` false when PyPI can't be reached; D-068)
- `POST /api/system/update-downloader` → `{ before, after }` (runs the yt-dlp upgrade)
- `POST /api/system/open-folder` body `{ "target": "exports" | "data" }` → opens the folder in the OS file manager (local use only; optional feature)

## LLM keys (several keys, one in use; saved ones encrypted, D-053, D-084)
- `GET /api/llm/providers` → `[{ id, label, needs_base_url }]` (gemini, anthropic, openai, openrouter, openai_compatible)
- `POST /api/llm/models` body `{ provider, api_key, base_url? }` → `{ models: [{id, label}] }` (fetched live from the provider; on failure, `LLM_AUTH_FAILED`)
- `POST /api/llm/test` body `{ provider, model, api_key, base_url? }` → `{ ok: true, latency_ms }`
- `GET /api/llm/keys` → `{ keys: [LlmKey], in_use: id | null }`, saved keys first, then session keys, each oldest first (D-084). `LlmKey` = `{ id, name, provider, model, base_url, kind: "saved" | "session", in_use }`; never the key or any part of it. Saved ids are `saved-<row id>`.
- `POST /api/llm/keys` body `{ provider, model, api_key, base_url?, kind, name? (≤ 40, default the provider's name), use? (default true), id? }` → `201 LlmKey`. Never removes another key. `kind: "saved"` stores it encrypted in `llm_credentials`; with `use` it also becomes the key loaded at the next start. `kind: "session"` keeps it in memory; `id` (8–64 of `a-z 0-9 -`, never `saved-<number>`) is only sent by a tab restoring its own session keys after a restart, and an id already kept answers `409 CONFLICT`. An `id` with `kind: "saved"` is `422`.
- `POST /api/llm/keys/{id}/use` → `200 LlmKey`: uses this key from now on; a saved key also becomes the one loaded at the next start, a session key does not change it. `404 NOT_FOUND` when the key is gone; a saved key that can no longer be decrypted is deleted and answers `404` with a message saying so.
- `DELETE /api/llm/keys/{id}` → `204` (`404` when gone). Deleting the key in use leaves no key in use.
- `GET /api/llm/session` → `{ configured, provider?, model?, saved: {provider, model} | null }`: the key in use (never the key itself); `saved` is the saved key loaded at start.
- Kept from D-053, with D-084 meanings: `PUT /api/llm/session` and `PUT /api/llm/saved` (body `{ provider, model, api_key, base_url? }` → `{ configured: true, provider, model, saved }`) add a session or saved key and use it; `DELETE /api/llm/session` → `204` stops using a key and forgets the session keys (saved keys stay); `DELETE /api/llm/saved` → `204` deletes every saved key (a saved key in use stays in use for this run as a session key).

## Videos
- `POST /api/videos/inspect` body `{ urls: string[] }` (1–3) → `{ results: [{ url, ok, video?: {platform, source_id, title, channel, duration_s, thumbnail_url, has_chat, is_live}, error? }] }`. Live (ongoing) streams are rejected with `VIDEO_UNAVAILABLE` ("Live streams are not supported yet").
- `POST /api/videos/{id}/retry` → `202 Batch` (D-054). Resumes a failed video from the step that failed: queues its last job again (pipeline, or more clips with the same count); finished steps are reused from their saved files and clips are never created twice. Errors: `NOT_FOUND`, `LLM_NOT_CONFIGURED`, `CONFLICT` (the video did not fail, or is queued/running).
- `POST /api/videos/{id}/more-clips` body `{ count }` (1–5) → `202 Batch` (D-034). Up to `count` more clips from the video's saved download: no new download or signals; candidates are found again with the existing clips (± 30 s) blocked; only parts of the new candidate spans that were never transcribed are transcribed; the LLM is told which moments already have clips; new clips follow the existing indexes. Finding nothing new is not a failure (the video's `note` says so). Errors: `NOT_FOUND`, `LLM_NOT_CONFIGURED`, `CONFLICT` (the video is queued/running, or its download was deleted), `VALIDATION_ERROR`.

## Batches (history)
- `POST /api/batches` body `{ urls: string[] (1–3), style?: StyleOverrides }` → `201 { id }`. Requires LLM session, else `LLM_NOT_CONFIGURED`. Snapshots the style into the batch.
- `GET /api/batches?cursor=&limit=` → `{ items: [BatchSummary], next_cursor }` where `BatchSummary = { id, created_at, last_activity_at, status, working, title, video_count, clip_count }`, ordered by `last_activity_at` (newest first). `last_activity_at` = creation, or the last More clips / Resume of one of its videos; `working` = a job of one of its videos or clips is queued or running (paused jobs do not count) (D-055)
- `GET /api/batches/{id}` → `Batch = { id, created_at, status, style, videos: [Video] }`
  - `Video = { id, url, platform, title, channel, duration_s, thumbnail_url, has_chat, status, stage, progress, error?, note?, can_add_clips, add_clips_blocked?, checkpoints: [Checkpoint], clips: [ClipSummary] }` (`can_add_clips` / `add_clips_blocked`: whether more clips can start now, else why, D-034)
  - `Checkpoint = { key: "download"|"chat"|"signals"|"candidates"|"transcribe"|"select"|"edit", label, state: "pending"|"running"|"paused"|"done"|"skipped"|"failed", detail?: string, engine?: string }` (`engine`: Transcribe step only, the engine that runs, D-030 temporary) (`detail` examples: "skipped, no chat replay", "2/5", or the error message). Always returned in the fixed order above. `paused` (D-049): in a paused batch, the step that was stopped or is still running.
  - `ClipSummary = { id, index, status, stage, progress, queue_position?, title, start_s, end_s, duration_s, thumbnail_url?, error?, edited: bool, has_preview: bool, has_export: bool }`
- `DELETE /api/batches/{id}?delete_files=true` → `204`
- `POST /api/batches/{id}/cancel` → `Batch` (also on a paused batch)
- `POST /api/batches/{id}/pause` → `Batch`: a `queued`/`running` batch becomes `paused`; the running step stops, finished steps are kept (D-049). No-op in other states
- `POST /api/batches/{id}/resume` → `Batch`: a `paused` batch is queued again (D-049). No-op in other states
- `GET /api/batches/{id}/events` → `text/event-stream`. Events: `video` and `clip` with `{id, status, stage, progress}`; `batch` with `{status}`; heartbeat comment every 15 s. Treat events as hints; refetch for truth.

## Clips
- `GET /api/clips/{id}` → `Clip = ClipSummary + { video_id, batch_id, metadata: Metadata, edit: EditState, words: [Word], source_bounds: {min_start_s, max_end_s} }`
  - `Metadata = { title, youtube_title, youtube_description, hashtags: string[], linkedin_post, reason }`
  - `EditState = { caption_style: "pop"|"karaoke"|"boxed", caption_language: "en"|"hinglish", crop_mode: "auto"|"face"|"full"|"facecam"|"center" (gaming layouts, D-052), blur: 0-60, start_s, end_s, blur_boxes: BlurBox[], parts: [start, end][], montage: bool }` (`parts`: the planned montage parts in source seconds, empty when the clip has none; `montage`: the clip plays only the parts inside its trim, D-051; then `words`, `blur_boxes` and `duration_s` are in the played clip's time); `BlurBox = { start, end, x, y, w, h }`: clip seconds and shares (0-1) of the 1080x1920 canvas, at most 20 (D-048)
  - `Word = { text, start, end }` (relative to clip start)
- `PATCH /api/clips/{id}` body: any subset of `{ metadata fields, edit fields, words, blur_boxes, montage, parts }` (D-059: `parts` = the source ranges to play, 1-20, each >= 0.5 s, replaces start_s/end_s/montage) → `Clip`. `montage` (D-051) switches a clip with parts between its montage and the whole range (`VALIDATION_ERROR` when it has no parts); a trim keeps the inner cuts and moves the first and last part; the words are re-timed unless sent. Text metadata edits do not mark the clip edited. Video-affecting fields set `edited=true` and clear `has_preview`/`has_export`. Validates: title ≤ 40 chars, trim inside `source_bounds`, resulting played length 5–90 s (warning field `length_warning` if outside 25–90).
- `POST /api/clips/{id}/preview` → `202` (queues a preview render)
- `POST /api/clips/{id}/render` → `202` (queues the full-quality export)
- `POST /api/clips/{id}/retry` → `202`
- `POST /api/videos/{id}/custom-clip` body `{ start_s, end_s }` (D-061) → `202 Batch`: one clip from a range picked by hand (5-90 s). Errors as More clips plus VALIDATION_ERROR for the length or a range past the end.
- `GET /api/videos/{id}/source` (D-061) → the saved download, video/mp4 with HTTP Range; `404 NOT_FOUND` when it was deleted.
- `GET /api/clips/{id}/media/{kind}` where kind ∈ `preview | export | base | thumbnail` → video/image with HTTP Range support. `404 NOT_FOUND` if not rendered. `base` (D-057) is the editor's live-preview video: the clip's layout at 540x960 without blur boxes, title and captions, written by every preview render; served only while it still matches the clip's trim, montage, crop and blur.
- `Clip.live` (D-057): `{ title_y, caption_y, show_title, version } | null`, non-null while `media/base` matches the clip. `title_y`/`caption_y` are the renderer's centers on the 1080x1920 canvas; `version` changes when a new base is rendered.
- `GET /api/clips/{id}/download` → the export file with `Content-Disposition: attachment; filename="<safe title>.mp4"`. `409 CONFLICT` if no current export.

## Settings
- `GET /api/settings` → `Settings`
- `PUT /api/settings` body partial `Settings` → `Settings`
  - `Settings = { theme: "light"|"dark"|"system", style_defaults: StyleOverrides, whisper_model: "auto"|"tiny"|"base"|"small"|"medium", transcribe_engine: "parakeet"|"whisper", source_policy: "ask"|"delete"|"keep", storage_warn_gb, thorough_mode: bool }`
  - `StyleOverrides = { caption_style, caption_language, clip_length_mode: "standard"|"extended", clips_per_video: 1-5, blur, crop_mode, show_title: bool }`

## Storage
- `GET /api/storage` → `{ total_bytes, folders: {downloads, exports, previews, work, models}, warn: bool }`
- `POST /api/storage/cleanup` body `{ scope: "source_videos" | "previews" | "work" | "batch", batch_id? }` → `{ freed_bytes }`

## Rules
- Pagination with opaque cursors for list endpoints.
- Media endpoints serve only files recorded in the DB under `DATA_DIR`; reject anything else (path traversal).
- Request/response validation by Pydantic; unknown fields rejected.
- All times validated; invalid → `VALIDATION_ERROR` with `details`.
