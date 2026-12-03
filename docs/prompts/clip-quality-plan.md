# Prompt: improve Kliprix clip quality (2 good clips of 5 → at least 4)

Copy everything below the line into a new AI chat opened in this repo.

---

You are working on **Kliprix** (repo: `yt-clipper`), a local-only app that turns up to 3 YouTube links into up to 5 vertical shorts each (Python/FastAPI backend in `backend/`, Next.js frontend in `frontend/`).

## Before any code
1. Read `docs/00-README-FOR-AI.md` and follow it exactly (reading order, hard rules, working protocol). Then `docs/PROGRESS.md`, `docs/14-decisions-log.md`, `docs/04-pipeline.md`, `docs/10-llm-prompts.md`, `docs/05-video-layout-spec.md`.
2. Work on the `dev` branch only. Never commit to `main`; it is merged only after the owner confirms the work runs.
3. Each phase below changes documented behavior, so first add a decision row to `docs/14-decisions-log.md` (next free id after D-070) and update the affected spec doc, then build.
4. Hard rules that matter most here: no gimmicks (never show weak or fake output as real), local only (only network call is the user's own LLM), must run on 4 GB RAM (stream frames, never load whole videos), do not guess library APIs, run real checks before saying something is done, update `PROGRESS.md` before stopping.

## The problem
From 5 clips per video, only 1–2 are good enough for YouTube Shorts; the rest feel like placeholders. **Goal: at least 4 of 5 clips are Shorts-quality whenever the video has that many good moments, and fewer, honest clips when it does not.**

## How the pipeline works today (verify in code before changing)
`backend/app/jobs/video_pipeline.py`: inspect → download (yt-dlp) → chat replay → audio + motion (parallel) → candidates → transcribe → select (LLM) → clips, then each clip renders in `backend/app/jobs/clip_jobs.py`: cut → face_crop → captions → render.

- **Candidates** (`backend/app/pipeline/candidates.py` `find_candidates`, helpers in `pipeline/scoring.py`, constants in `backend/app/config.py`):
  - Per-second signals: `chat` 0.35, `sound` (CED-mini sound events: gunfire, shouting, laughter, cheering) 0.35, `audio` (loudness + spectral flux) 0.15, `motion` (frame difference) 0.15.
  - Smoothed 5 s, robust z-score normalized 0–1, weighted sum × `agreement` (one signal alone → score cut to as low as 0.5×) × `screen_factor` (menus/loading lowered). Edges (first 3%, last 1.5%) excluded; chat ignored near stream start/end.
  - `pick_peaks`: top **12** peaks (`CANDIDATE_COUNT`), ≥ 60 s apart; window = peak −25 s to +35 s (chat-led peaks look back for the cause).
  - Plus **coverage** windows spread evenly: 4 on videos > 20 min, up to 12 on shorter ones.
- **Transcribe** (`pipeline/transcribe.py` `plan_spans`): whole video if ≤ 20 min or thorough mode, else only candidate windows ± 30 s.
- **Select** (`pipeline/select.py` `run_select`, prompts in `backend/app/llm/prompts.py`): LLM sees only the candidate regions' transcript (+ up to 90 s before) and evidence (screen type, sounds, chat, on-screen text). Round 1 drafts 2× the clips wanted (max 10, `REVIEW_DRAFT_*`); a reviewer (`pipeline/review.py`) checks each draft with frames; the context engine (`pipeline/context/engine.py`, `boundaries.py`) places setup → core → payoff and snaps to sentences; `write_titles` writes metadata.
- **Reframing** (`pipeline/face_crop.py`, `face_track.py`, gaming layouts in `facecam.py`/`gaming.py`): MediaPipe follows the **largest** face (switches only at 1.4× larger for 1 s); no face → hold, then drift to center.

## Root causes found
1. **Forced fill to 5.** `build_selection` (`select.py`) tops up with `fallback_clip` windows the LLM never chose; reviewer-dropped clips (`PoolEntry` tier 3) stay in the pool and `engine.pick(placed, count)` still takes them. There is no minimum quality bar; the LLM `score` (0–1) only sorts.
2. **Detection misses talk moments.** Candidates come only from chat/sound/loudness/motion peaks plus a few coverage windows. On a 1 h video the LLM never sees ~45–50% of it; on 2 h ~70–75%. Thorough mode transcribes everything but candidates still come only from signals, so it does not help.
3. **Small pool, weak ranking.** 16–24 candidates, 2× drafts in one call, clips scored one at a time with no explicit Shorts criteria.
4. **Reframing** ignores who is speaking with 2+ people and has no plan for faceless content (screen, slides, product).

## The owner's five requirements (the target)
1. **Highlight detection:** find genuinely interesting moments whatever they are (action, funny, emotional, insightful talk, story).
2. **Context:** never cut sentences or remove needed setup; the clip must make sense on its own.
3. **Boundaries:** start and end at natural sentence/thought edges; a strong opening line.
4. **Ranking:** choose the 5 best, not just 5 moments.
5. **Reframing:** keep the important visual context in the 9:16 frame.

## Plan (one phase at a time, in order; commit after each working step)

### Phase 1 — Quality bar + rating harness (do first)
- Stop forced fill: drop `fallback_clip` filling and reviewer-rejected (tier 3) clips from the final pick; keep only clips with LLM score ≥ a threshold (start 0.7, put it in `config.py`). If fewer pass, return fewer clips and set the video's note (e.g. "3 clips met the quality bar. Try More clips."). Keep "More clips" working.
- The clip count becomes **"up to N clips that pass the bar"**, not "exactly N" (Clips Kitty does the same: `min_score` plus "keep every clip that passes").
- Make sure the UI shows fewer clips cleanly (no empty slots, no fake cards) and the requested count still means "at most".
- Rating harness: a dev CLI (in `backend/app/cli/`) that lists a batch's clips with their LLM score, reviewer verdict and quality summary, and stores the owner's good/bad rating per clip in a small local JSON/CSV under the data dir, plus a report: good-clip ratio per video and score vs rating, to tune the threshold.
- Done when: tests cover the gate (clip under threshold dropped, fallback not added, note written); a real run on the owner's videos shows no placeholder clips.

### Phase 2 — Better highlight detection
- Add a **transcript candidate source**: when the whole video is transcribed, score ~60 s sentence-aligned chunks for interest (cheap text features: punchlines/laughter cues, questions + answers, strong claims, numbers, story markers, speech energy) and optionally one cheap LLM pass over short chunk summaries; feed the top chunks in as candidates (`source="transcript"`).
- **YouTube's own captions as a free full transcript (key to long videos):** Whisper over a 2 h video on a 4 GB CPU is too slow, so when the video has captions (manual first, else YouTube's automatic ones, in the batch's caption language), fetch them with yt-dlp (`writesubtitles` / `writeautomaticsub`, the same way `backend/app/sources/youtube.py` already fetches `live_chat`) and use them **only to find candidates** across the whole video (transcript candidates above). Whisper/Parakeet still transcribe the chosen spans for accurate caption timing, so captions shown in clips never come from YouTube's text. No captions → fall back to today's behavior. This is a new request to YouTube for the video being downloaded: log it as a decision and confirm it fits hard rule 3 ("downloading the source video").
- **Most-replayed heatmap as a new signal:** yt-dlp's info dict has a `heatmap` field (list of `start_time`/`end_time`/`value`) on many YouTube videos. Today our `info.json` (`pipeline/download.py`) does not keep it: save it at inspect/download, turn it into a per-second `signals/heatmap.json` like the other signals, and add it to `SIGNAL_WEIGHTS` with a **small, capped** weight (start around 0.15, renormalized; it is coarse, ~1% of the video per point, and missing on many videos). Missing heatmap → signal absent, weights renormalize as they already do. Show it to the LLM as evidence ("viewers replayed this part often").
- Soften the `agreement` penalty (`pipeline/scoring.py`, `AGREEMENT_FLOOR`) once transcript candidates exist, so a strong single-signal moment (chat exploding over a quiet screen) is not halved.
- Count **unique chatters** per window instead of raw messages (or cap messages per author) so one spammer or a gift storm cannot fake hype.
- Raise `CANDIDATE_COUNT` 12 → ~20 (keep 60 s spacing) and consider making whole-video transcription the default for talk-heavy videos (detected from screen type: mostly "people"/talking head). Measure the time cost on a 1 h video and record it.
- Done when: on the owner's rated videos, more of the owner's "good" moments appear among the candidates (report recall before/after).

### Phase 3 — Better ranking
- Add an explicit **Shorts checklist** to the selection/review prompts (`llm/prompts.py`, update `docs/10-llm-prompts.md`): hook in first 3 s, understandable without the rest of the video, clear payoff, emotion or surprise, tight length. Ask for a score per criterion and derive the final score from them.
- Draft ~3× the clips wanted (about 15) and add a **comparative final pick** (LLM ranks the finalists against each other) instead of scoring each alone.
- Score candidates in **batches of about 8** per LLM call, not all at once: with many candidates in one call, models squeeze scores into a narrow band (everything near 50) and later moments of long videos get crowded out.
- Calibrate the prompt: "be critical: most moments score below 50".
- Done when: good-clip ratio on the rated set rises (target ≥ 4/5 where the video has ≥ 4 good moments); report the numbers.

### Phase 4 — Opening check on boundaries
- In the context engine, score the first sentence of each clip; if the hook is weak and a later sentence start inside the setup gives a stronger opening without losing needed context, move the start there. Keep existing sentence snapping, `with_context`, setup/payoff logic and the critic.

- **Tighten suggestions:** find dead air with FFmpeg `silencedetect` (not gaps between transcript words: a gap is not always quiet, and cutting music, laughter or a held reaction is worse than a pause) and filler words (only pure fillers: um, uh, erm, hmm; never "like", "so", "you know"). Keep a short breath at each cut; skip cuts under ~0.2 s; never leave a sliver under ~0.3 s. **Only suggest:** show them on the editor timeline as normal parts the user can accept, change or undo; never cut silently. Prioritise the first 3 seconds.

### Phase 5 — Reframing
- **Shot-aware framing first (cheap):** we already detect scene ends; on a cut, move the crop to the subject of the new shot on that exact frame instead of sliding over from the last shot's position, and open each clip on the face. Shot with nobody in it: center (or hold) until a subject clearly appears.
- **Active speaker:** do NOT use mouth-region motion; Clips Kitty measured speaker vs listener only 7% apart while their sizes differed 45%, so it ends up following the bigger face. The real fix is an audio-visual model such as TalkNet-ASD (checks whether a face's mouth movement matches the sound). Its forward pass is cheap; the cost is getting frames to it, so reuse the existing face boxes and interpolate them instead of re-detecting at 25 fps. **Before committing to it, measure CPU-only time and peak RAM on a 60 s clip against the 4 GB limit and record the result in the decisions log;** if it does not fit, keep largest-face tracking and say so.
- No face: center on motion or on-screen text regions instead of plain center.
- Two people talking: optional stacked split layout (follow the gaming split pattern in `layout.py`).
- Keep 4 GB RAM streaming rules; check the installed MediaPipe API before using it.

### Later (needs its own owner decision first, not part of this plan)
- **Clip direction box:** the user types what they want ("make sure there's a clip of when I died to the boss, more funny moments, around 1:35"). It only ADDS candidates and points (topics, time ranges, styles); never removes anything; a must-have whose words are never said is reported as not found, never invented.

## Reference, ideas only
Clips Kitty (github.com/ColinGPT9/clips-studio) is **AGPL-3.0: read it for ideas, never copy its code.** Summary of what it does is in `docs/COMPETITOR-IDEAS.md`.

## Each phase ends with
Ruff, format, mypy, pytest for touched areas, frontend typecheck/lint/Vitest if UI changed, a real run on the owner's videos, the decision log + spec docs updated, `PROGRESS.md` updated with what was checked and what the owner must check. Then stop and report the numbers to the owner before starting the next phase.
