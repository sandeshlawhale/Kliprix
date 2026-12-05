"""Transcript scan (D-077): the LLM reads the whole video in chunks and names its moments.

Signal peaks only find moments that are loud, busy or flood the chat. A streamer telling a
story, a joke that lands quietly or a tense moment before the shooting never reaches the
LLM that way. So every `SCAN_CHUNK_S` of the video (overlapping by `SCAN_OVERLAP_S`) goes to
the LLM as one timeline: the transcript lines clip finding reads, with what was heard (sound
events), what chat did, and menus or loading screens, every `SCAN_STEP_S`. It names up to
`SCAN_PER_CHUNK` moments per chunk with their times; they become candidates next to the
signal peaks (`candidates.find_candidates`).

The answers are saved in `transcript_scan.json` after every chunk, so a stopped run, a
second run and "more clips" never ask again for a chunk already read.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config import (
    LLM_SCAN_TEMPERATURE,
    SCAN_CHAT_MIN,
    SCAN_CHUNK_CHARS,
    SCAN_CHUNK_S,
    SCAN_MIN_SCORE,
    SCAN_OVERLAP_S,
    SCAN_PER_CHUNK,
    SCAN_SOUND_MIN,
    SCAN_STEP_S,
)
from app.core.errors import AppError
from app.core.files import write_json_atomic
from app.llm.client import LlmClient
from app.llm.prompts import SCAN_PROMPT_VERSION, scan_system, scan_user
from app.llm.schemas import ScanAnswer
from app.pipeline.screen import ScreenFile, describe, dull_share, window_shares
from app.pipeline.signals import message_groups
from app.pipeline.sound import SoundEvents, timeline
from app.pipeline.transcribe import TranscriptFile
from app.sources.base import ChatMessage

logger = logging.getLogger(__name__)

SCAN_FILE_NAME = "transcript_scan.json"
# A chunk shorter than this at the end of the video is joined to the one before it.
_MIN_LAST_CHUNK_S = 60.0

ScanProgress = Callable[[float], None]


class ScanMoment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: float = Field(ge=0)
    end: float = Field(gt=0)
    score: float = Field(ge=0, le=1)
    kind: str = ""
    why: str = ""


class ScanFile(BaseModel):
    """`transcript_scan.json`: the moments named per chunk, keyed by the chunk's start. `key`
    ties the answers to the transcript and prompt they came from."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    key: str
    chunks: dict[str, list[ScanMoment]]


@dataclass(frozen=True)
class ScanInputs:
    """What the scan shows besides the transcript; every part is optional."""

    events: SoundEvents | None = None
    chat: Sequence[ChatMessage] = ()
    screen: ScreenFile | None = None


def chunk_ranges(duration_s: float) -> list[tuple[float, float]]:
    """[start, end) ranges of `SCAN_CHUNK_S` that overlap by `SCAN_OVERLAP_S`; a short last
    piece is joined to the one before it."""
    ranges: list[tuple[float, float]] = []
    start = 0.0
    step = SCAN_CHUNK_S - SCAN_OVERLAP_S
    while start < duration_s:
        end = min(duration_s, start + SCAN_CHUNK_S)
        if ranges and end - start < _MIN_LAST_CHUNK_S:
            ranges[-1] = (ranges[-1][0], end)
            break
        ranges.append((start, end))
        if end >= duration_s:
            break
        start += step
    return ranges


def scan_key(transcript: TranscriptFile) -> str:
    """Changes when the transcript or the scan prompt changes."""
    text = f"{SCAN_PROMPT_VERSION}|{transcript.spans}|{len(transcript.segments)}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _stamp(t: float) -> str:
    whole = int(t)
    return f"[{whole // 60:02d}:{whole % 60:02d} | {whole} s]"


def timeline_lines(
    transcript: TranscriptFile, inputs: ScanInputs, start: float, end: float
) -> list[str]:
    """The chunk as timed lines, in time order: what was said, and every `SCAN_STEP_S` what
    was heard, what chat did and when the screen was a menu or loading."""
    rows: list[tuple[float, int, str]] = [
        (segment.start, 1, segment.text.strip())
        for segment in transcript.segments
        if start <= segment.start < end and segment.text.strip()
    ]
    t = start
    while t < end:
        high = min(end, t + SCAN_STEP_S)
        notes: list[str] = []
        if inputs.events is not None:
            heard = timeline(inputs.events, t, high, minimum=SCAN_SOUND_MIN, limit=2)
            if heard:
                notes.append("heard: " + "; ".join(text for _, text in heard))
        chat = [m for m in inputs.chat if t <= m.t < high]
        reactions = [m for m in chat if message_groups(m.text)]
        if len(chat) >= SCAN_CHAT_MIN:
            notes.append(f"chat: {len(chat)} messages, {len(reactions)} reactions")
        if inputs.screen is not None:
            shares = window_shares(inputs.screen, t, high)
            if shares and dull_share(shares) >= 0.5:
                notes.append(f"screen: {describe(shares)}")
        if notes:
            rows.append((t, 0, "(" + "; ".join(notes) + ")"))
        t = high
    rows.sort(key=lambda row: (row[0], row[1]))
    return [f"{_stamp(t)} {text}" for t, _, text in rows]


def _chunk_text(lines: Sequence[str]) -> str:
    """The lines, cut at `SCAN_CHUNK_CHARS` by dropping every other line from the middle out
    (the chunk keeps its whole time span instead of losing its end)."""
    text = "\n".join(lines)
    kept = list(lines)
    while len(text) > SCAN_CHUNK_CHARS and len(kept) > 2:
        kept = kept[::2]
        text = "\n".join(kept)
    return text


def _load(video_dir: Path, key: str) -> ScanFile:
    path = video_dir / SCAN_FILE_NAME
    if path.is_file():
        try:
            saved = ScanFile.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError):
            saved = None
        if saved is not None and saved.key == key:
            return saved
    return ScanFile(key=key, chunks={})


def _moments(answer: ScanAnswer, start: float, end: float) -> list[ScanMoment]:
    """The answer's moments inside the chunk, best first, at most `SCAN_PER_CHUNK`."""
    found: list[ScanMoment] = []
    for raw in sorted(answer.moments, key=lambda m: -m.score):
        low, high = max(start, raw.start), min(end, raw.end)
        if high - low < 1.0 or raw.score < SCAN_MIN_SCORE:
            continue
        found.append(
            ScanMoment(
                start=round(low, 2),
                end=round(high, 2),
                score=round(min(1.0, raw.score), 3),
                kind=raw.kind.strip().lower()[:30],
                why=raw.why.strip()[:200],
            )
        )
    return found[:SCAN_PER_CHUNK]


def run_scan(
    video_dir: Path,
    transcript: TranscriptFile,
    duration_s: float,
    title: str,
    client: LlmClient,
    inputs: ScanInputs,
    *,
    guidance: str = "",
    on_progress: ScanProgress | None = None,
) -> list[ScanMoment]:
    """Every chunk's moments, reading saved answers first. A chunk whose call fails is logged
    and skipped (tried again next run); the scan never stops the video."""
    key = scan_key(transcript)
    saved = _load(video_dir, key)
    ranges = chunk_ranges(duration_s)
    system = scan_system(SCAN_PER_CHUNK, guidance)
    failed = 0
    for number, (start, end) in enumerate(ranges):
        name = f"{start:.0f}"
        if name not in saved.chunks:
            lines = timeline_lines(transcript, inputs, start, end)
            if not lines:
                saved.chunks[name] = []
            else:
                user = scan_user(title, duration_s, start, end, _chunk_text(lines))
                try:
                    answer = client.complete_json(system, user, ScanAnswer, LLM_SCAN_TEMPERATURE)
                except AppError as exc:
                    failed += 1
                    logger.warning("scan chunk %s-%s failed: %s", start, end, exc.code.value)
                    answer = None
                if answer is not None:
                    saved.chunks[name] = _moments(answer, start, end)
            write_json_atomic(video_dir / SCAN_FILE_NAME, saved)
        if on_progress is not None:
            on_progress((number + 1) / len(ranges))
    moments = [m for items in saved.chunks.values() for m in items]
    logger.info("scan chunks=%s failed=%s moments=%s", len(ranges), failed, len(moments))
    return sorted(moments, key=lambda m: m.start)


def saved_moments(video_dir: Path, transcript: TranscriptFile) -> list[ScanMoment]:
    """The moments a scan of this transcript already found, without asking the LLM (for
    the replay CLI); none when there is no matching saved scan."""
    saved = _load(video_dir, scan_key(transcript))
    return sorted((m for items in saved.chunks.values() for m in items), key=lambda m: m.start)
