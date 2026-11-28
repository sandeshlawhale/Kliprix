# Ideas from competitors

Ideas only. **Nothing here is decided or approved.** Before building one, move it into
`14-decisions-log.md` as a decision (with a D-number) and update the specs. Until then,
the specs and the decisions log win.

Last reviewed: 2026-11-28.

## Clips Kitty (github.com/ColinGPT9/clips-studio)

Free, open source (AGPL-3.0), Windows only, about 750 stars. Runs its AI locally
(Gemma through Ollama, faster-whisper), so it needs no API key. OpenRouter sign-in is
an optional cloud path. Needs 16 GB RAM and recommends an RTX 2060 or better.

### Where we are already better
- Runs on 4 GB RAM with no GPU (they need 16 GB).
- Windows, macOS and Linux (they are Windows only).
- Simpler: paste, process, download. No accounts, no publishing.
- Pause, resume and cancel; resume a failed video; More clips / Custom clip without a
  new download.
- Caption styles, word censoring, blur boxes, encrypted key storage.
- Signals they lack or have less of: sound tagging (CED), screen type (CLIP), on-screen
  text (OCR), chat delay measured per stream, contextual clip edges (D-050), montage
  clips (D-051).

### How they pick clips (what is different from ours)
1. **Two candidate pools.** (a) The LLM reads the *whole* transcript in 20-minute chunks
   (60 s overlap) and suggests moments on its own. (b) Signal peaks (audio + visual) are
   scored by the LLM in batches of 8. Both pools compete after dedup.
   *Ours:* signals choose the top 12 windows first, and only those spans are
   transcribed (except videos ≤ 20 min or Thorough mode). A great calm story with no
   loud spike or chat burst can never become a clip.
2. **Rerank pass.** The finalists go to one more LLM call that orders them against each
   other (`{"order": [2, 0, 1]}`). Comparing is far more reliable than 0-100 scores,
   which small models squeeze into a narrow band.
   *Ours:* the review round (D-046) keeps, fixes or drops drafts but does not rank them
   against each other.
3. **Sharper scoring prompt.** A named checklist (hook, emotional peak, opinion bomb,
   revelation, conflict, quotable line, setup-payoff, practical value), a separate
   `engagement` score for "would someone stop scrolling in 2 s", a `trending` flag that
   boosts moments about other creators, drama or current events, and "be critical: most
   moments score below 50".
4. **Audience data.** YouTube's "most replayed" heatmap (yt-dlp `heatmap` field, no
   extra network service) and Twitch chat counted by **unique chatters**, not messages,
   so one spammer or a sub-gift storm can't fake hype. The bonus is small and capped.
5. **Learns from the user.** Per creator, it nudges signal weights from what the user
   keeps, edits and exports (at most a 20% shift, renormalized).

### Ideas for us, most useful first

| # | Idea | Effort | Fits our rules? |
|---|------|--------|-----------------|
| 1 | **No-key mode**: pick clips from signals only and write a simple title from the transcript (the fallback path already exists for when the LLM fails). Makes the API key optional. | Small | Yes |
| 2 | **Local AI made easy**: auto-detect Ollama / LM Studio on their default ports, list their models, one-click "use local". Recommend a small model for 8 GB+ PCs. | Small | Yes (user's own local server) |
| 3 | **Rerank call**: after selection, one call that orders the final clips against each other; use the order for which N to keep. | Small | Yes |
| 4 | **Most-replayed heatmap** as a new signal with a small, capped weight. Comes from the yt-dlp metadata we already fetch. | Small | Yes (no new network call) |
| 5 | **Count unique chatters** instead of messages (or cap messages per author per window). | Small | Yes |
| 6 | **Prompt upgrades**: virality checklist, separate engagement score, "be critical" calibration, trending/drama flag. | Small | Yes |
| 7 | **Transcript-led candidates**: on long videos, also let the LLM scan a cheap transcript (e.g. whisper `tiny`, or YouTube's own captions when present) to add talk-only candidates to the signal pool. Must stay within 4 GB and a sane time budget. | Medium | Check against the 4 GB limit |
| 8 | **One-click install**: winget package or a packaged build so users don't install Python, Node and FFmpeg by hand. | Medium | Yes |
| 9 | **More inputs**: local file upload, Twitch VODs, Kick VODs (yt-dlp handles the last two). | Medium | Yes (spec change: today YouTube links only) |
| 10 | **Learn from the user**: small, capped weight shifts from kept/deleted/edited clips. | Medium | Yes, all local |
| 11 | **README marketing**: demo GIF, "vs Opus Clip / Klap / Vizard" price table, clear "free, no watermark, nothing uploaded" line. | Small | Yes |

### Not for us (and why)
- **Speaker detection (TalkNet), YOLO pose, sports ball tracking, AI dubbing**: too heavy
  for 4 GB RAM.
- **Publishing to YouTube / TikTok / Instagram, auto-posting a watched channel**: needs
  accounts and outbound uploads; against "local only" (rule 3).
- **In-app feedback with collected diagnostics**: that's telemetry; against rule 3.
