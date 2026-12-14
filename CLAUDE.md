# Instructions for AI coding agents
This file is the same as `AGENTS.md`, so every AI tool (Claude Code, Cursor, Copilot, Codex) finds it.

Kliprix is a local-only app that turns video links into vertical shorts (blurred background,
face-cropped video, title on top, animated captions). `backend/` is FastAPI (Python 3.12),
`frontend/` is Next.js, and `scripts/` holds the launcher. `docs/PROGRESS.md` says where the
project stands: read it first, and update it before you stop.

## Hard rules (never break)
1. **No gimmicks.** No fake progress, simulated results, sample clips shown as real output,
   placeholder text, buttons for features that are not built, or silent `except: pass`.
2. **Stay in scope.** Add no features, pages or dependencies the owner did not ask for.
3. **Local only, free only.** No hosting, accounts, paid services or telemetry. The only network
   calls: downloading the source video, fetching chat replay, the user's own LLM provider,
   model/package downloads at setup, and the yt-dlp release check while Settings is open.
4. **API keys live in memory only**, except the ones the user saves on Configure API, which are
   stored encrypted. Never write a key in plain text anywhere: disk, logs, database, env files or
   error messages.
5. **Frontend and backend are separate.** They talk only over HTTP (the backend's OpenAPI schema;
   `npm run gen:api` rebuilds `frontend/src/lib/api-types.ts`). No shared code, no cross imports.
6. **Do not guess library APIs from memory.** Read the installed version's docs or source. Pin
   versions in lockfiles.
7. **Everything must run on 4 GB RAM.** Stream video frames; never load a whole video into memory.
8. **Real verification.** Run the checks below and show the output before calling work done.

## Working protocol
- Start: read `docs/PROGRESS.md`, run `git status` and `git log -5`.
- Branches: work on `dev` or a feature branch. `main` gets a merge only after the owner confirms
  the work runs. Never commit straight to `main`.
- Small steps, a commit after each working step: `type(scope): summary` (feat, fix, docs,
  refactor, test, chore).
- Code comments cite decisions as `D-0xx`. The decisions log that explained them was removed in
  the 2026-12 cleanup; `git log -S "D-0xx"` and the history of `docs/14-decisions-log.md` still
  have them.
- End: update `docs/PROGRESS.md` (state, exact next step, what is unverified, session log row).

## Checks (CI runs the same)
```
cd backend && .venv/Scripts/ruff.exe check . && .venv/Scripts/ruff.exe format --check . && .venv/Scripts/mypy.exe && .venv/Scripts/python.exe -m pytest
cd frontend && npm run lint && npm run format:check && npm run typecheck && npm test
```
