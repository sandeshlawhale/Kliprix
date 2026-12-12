"""Stage 8, select: one LLM call per video picks up to N clips with metadata, then the backend
validates and repairs them. N is a maximum (D-071): open slots are never filled with clips
the LLM did not choose, and only clips with an LLM score of at least CLIP_QUALITY_MIN stay.

Repairs: times inside the video and the candidate region, whole sentences (D-033), length
25-90 s (target 30-60, up to 90 only with `needs_extended` in extended mode), no overlap and
a 30 s gap between clips, no duplicates, text lengths, emoji-free titles, and hashtag format.
Before the LLM call, candidates are re-ranked by how much is said in them (D-033).

Last, the contextual engine (D-050, `app.pipeline.context`) turns every clip into the
smallest coherent window around its moment (utterance edges, setup, payoff, one round),
validates and repairs it, rejects what cannot be repaired, and ranks what is left.
"""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config import (
    AUTO_CLIP_MIN_S,
    CLIP_CONTEXT_BEFORE_S,
    CLIP_EXTENDED_MAX_S,
    CLIP_FLOOR,
    CLIP_FLOOR_SCORE_MIN,
    CLIP_LEAD_PAD_S,
    CLIP_MIN_GAP_S,
    CLIP_MIN_S,
    CLIP_QUALITY_MIN,
    CLIP_REGION_MARGIN_S,
    CLIP_STANDARD_MAX_S,
    CLIP_TAIL_PAD_S,
    CLIP_TARGET_MIN_S,
    CONTEXT_FIX_REACH_S,
    CONTEXT_FIX_SENTENCES,
    DANGLING_STARTS,
    LLM_SELECT_TEMPERATURE,
    REVIEW_DRAFT_FACTOR,
    REVIEW_DRAFT_MAX,
    REVIEW_DULL_MIN,
    REVIEW_MIN_S,
    REVIEW_STEP_S,
    REVIEW_WORKERS,
    REVIEW_ZONE_S,
    SELECT_BATCH_PICKS,
    SELECT_BATCH_SIZE,
    SELECT_SPARES,
    SENTENCE_SNAP_S,
    SPEECH_FLOOR,
    SPEECH_FULL_WPS,
    SPEECH_VIDEO_MIN_WPS,
)
from app.core.errors import AppError, ErrorCode
from app.core.files import write_json_atomic
from app.llm.client import LlmClient
from app.llm.prompts import (
    PromptCandidate,
    TitleClip,
    clock,
    review_system,
    review_user,
    select_system,
    select_user,
    title_system,
    title_user,
)
from app.llm.schemas import (
    LlmClip,
    ReviewAnswer,
    ReviewClip,
    SelectionAnswer,
    TitleAnswer,
)
from app.pipeline.candidates import Candidate
from app.pipeline.context.boundaries import Limits
from app.pipeline.context.engine import ContextEngine, Moment, MomentRefs, Placed
from app.pipeline.context.strategies import GENERIC, GameStrategy, detect_strategy
from app.pipeline.context.timeline import describe_context
from app.pipeline.parts import total
from app.pipeline.review import ClipAnalysis
from app.pipeline.review import describe as describe_analysis
from app.pipeline.screen import ScreenFile, describe, window_shares
from app.pipeline.screen_text import ScreenText, texts_between
from app.pipeline.selection_trace import TraceClip, TraceRun, record_run
from app.pipeline.sentences import (
    first_between,
    last_between,
    nearest,
    sentence_edges,
    words_per_second,
)
from app.pipeline.signals import message_groups
from app.pipeline.sound import SoundEvents, timeline
from app.pipeline.transcribe import TranscriptFile, Word
from app.sources.base import ChatMessage

logger = logging.getLogger(__name__)

SELECTION_FILE_NAME = "selection.json"
# (start, end) seconds of a clip already made.
Window = tuple[float, float]
TITLE_MAX_CHARS = 40
TITLE_MAX_WORDS = 7
YOUTUBE_TITLE_MAX_CHARS = 100
DESCRIPTION_MAX_CHARS = 300
LINKEDIN_MAX_CHARS = 600
REASON_MAX_CHARS = 300
HASHTAGS_MIN = 3
HASHTAGS_MAX = 6
# Added (in order) when the LLM gives fewer than HASHTAGS_MIN valid hashtags.
DEFAULT_HASHTAGS = ("#shorts", "#highlights", "#clips")
# Quote characters stripped from the ends of titles: ASCII, curly, and guillemets.
_QUOTES = "\"'`" + "".join(map(chr, (0x201C, 0x201D, 0x2018, 0x2019, 0xAB, 0xBB)))
_HASHTAG_BODY = re.compile(r"[^\w]", re.UNICODE)
TIME_DECIMALS = 2
# Rule fixes of a draft (D-046): action later than AUTO_LATE_S after the start moves the
# start to AUTO_LEAD_S before it; action within AUTO_REACH_S after the end extends the
# end to AUTO_TAIL_S after that burst (actions at most AUTO_GAP_S apart).
AUTO_LATE_S = 8.0
AUTO_LEAD_S = 5.0
AUTO_REACH_S = 10.0
AUTO_GAP_S = 6.0
AUTO_TAIL_S = 3.0
# Moving the start to late action never leaves less than this (a real 60 s talk-over clip
# was cut to 13 s otherwise).
AUTO_KEEP_S = 25.0
# Chat shown to the LLM (D-043): messages from 3 s before to 8 s after the reaction (or the
# peak), at most 10, reactions first.
CHAT_SAMPLE_BEFORE_S = 3.0
CHAT_SAMPLE_AFTER_S = 8.0
CHAT_SAMPLE_COUNT = 10
# Zero-width joiner and emoji variation selector, left over when emoji are removed.
_JOINERS = (chr(0x200D), chr(0xFE0F))
# Stripped from a word before it is compared with DANGLING_STARTS.
_WORD_EDGES = ".,!?;:\"'()[]…-—"


class SelectionClip(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: float = Field(ge=0)
    end: float = Field(gt=0)
    title: str
    youtube_title: str
    youtube_description: str
    hashtags: list[str]
    linkedin_post: str
    reason: str
    score: float = Field(ge=0, le=1)
    needs_extended: bool = False
    # False for a clip filled from a candidate without the LLM; its text then comes from the
    # title step (D-043).
    from_llm: bool = True
    # The kind of moment and the context engine's notes (D-050): what it changed and the
    # soft issues left (for the log and for debugging; not shown in the app).
    moment_type: str = ""
    quality: list[str] = Field(default_factory=list)
    # Montage (D-051): the source ranges played back to back ([] = one piece), and the setup
    # line the LLM named well before the clip (seconds, or None).
    parts: list[tuple[float, float]] = Field(default_factory=list)
    setup_at: float | None = None
    # For the rating harness (D-071): the LLM score the quality bar was checked against (the
    # final `score` is the context engine's) and what the review said about the draft.
    llm_score: float | None = None
    verdict: str = ""


class SelectionFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    clips: list[SelectionClip]


@dataclass(frozen=True)
class VideoFacts:
    title: str
    channel: str | None
    duration_s: float


def load_cached(video_dir: Path) -> SelectionFile | None:
    path = video_dir / SELECTION_FILE_NAME
    if not path.is_file():
        return None
    try:
        return SelectionFile.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError):
        return None


# ---------- text repair ----------


def truncate_words(text: str, max_chars: int, max_words: int | None = None) -> str:
    """Cut at a word boundary so the result fits; never mid-word unless one word is too long."""
    words = text.split()
    if max_words is not None:
        words = words[:max_words]
    result = " ".join(words)
    if len(result) <= max_chars:
        return result
    cut = result[: max_chars + 1]
    space = cut.rfind(" ")
    return (cut[:space] if space > 0 else result[:max_chars]).rstrip(" ,;:-")


def strip_emoji(text: str) -> str:
    """Remove emoji and other pictographic symbols (Unicode category So/Cs) and joiners."""
    kept = [
        char
        for char in text
        if unicodedata.category(char) not in ("So", "Cs", "Sk") and char not in _JOINERS
    ]
    return " ".join("".join(kept).split())


def clean_title(text: str) -> str:
    title = strip_emoji(text).strip().strip(_QUOTES).strip()
    return truncate_words(title, TITLE_MAX_CHARS, TITLE_MAX_WORDS)


def clean_hashtags(tags: Sequence[str]) -> list[str]:
    result: list[str] = []
    for tag in tags:
        body = _HASHTAG_BODY.sub("", tag.strip().lstrip("#"))
        if not body:
            continue
        hashtag = f"#{body}"
        if hashtag.lower() not in {existing.lower() for existing in result}:
            result.append(hashtag)
    result = result[:HASHTAGS_MAX]
    for default in DEFAULT_HASHTAGS:
        if len(result) >= HASHTAGS_MIN:
            break
        if default not in result:
            result.append(default)
    return result


# ---------- time repair ----------


def _word_at(t: float, words: Sequence[Word]) -> Word | None:
    for word in words:
        if word.start < t < word.end:
            return word
    return None


def snap_start(t: float, words: Sequence[Word]) -> float:
    """Move a start that falls inside a word back to that word's start."""
    word = _word_at(t, words)
    return word.start if word is not None else t


def snap_end(t: float, words: Sequence[Word]) -> float:
    """Move an end that falls inside a word forward to that word's end."""
    word = _word_at(t, words)
    return word.end if word is not None else t


def snap_end_before(t: float, words: Sequence[Word]) -> float:
    """Move an end that falls inside a word back to before that word (used when trimming)."""
    word = _word_at(t, words)
    return word.start if word is not None else t


def fit_window(
    start: float, end: float, duration_s: float, max_len: float, words: Sequence[Word]
) -> tuple[float, float] | None:
    """Clamp to the video, snap to whole sentences (D-033; word edges where no sentence edge
    is near), and bring the length into [CLIP_MIN_S, max_len]: a long clip ends at the last
    sentence that fits, a short one grows to the first sentence end past CLIP_TARGET_MIN_S
    (or to CLIP_TARGET_MIN_S when there is none). Then a little room around the words.
    None if impossible."""
    start = max(0.0, min(start, duration_s))
    end = max(0.0, min(end, duration_s))
    if end <= start:
        return None
    edges = sentence_edges(words)
    snapped_start = nearest(edges.starts, start, SENTENCE_SNAP_S)
    snapped_end = nearest(edges.ends, end, SENTENCE_SNAP_S)
    start = snapped_start if snapped_start is not None else snap_start(start, words)
    end = min(duration_s, snapped_end if snapped_end is not None else snap_end(end, words))
    if end - start > max_len:
        fitting = last_between(edges.ends, start + CLIP_TARGET_MIN_S, start + max_len)
        end = fitting if fitting is not None else snap_end_before(start + max_len, words)
    if end - start < CLIP_MIN_S:
        longer = first_between(
            edges.ends, start + CLIP_TARGET_MIN_S, min(duration_s, start + max_len)
        )
        if longer is not None:
            end = longer
        else:
            end = min(duration_s, start + CLIP_TARGET_MIN_S)
            start = max(0.0, end - CLIP_TARGET_MIN_S)
    start, end = pad_window(start, end, duration_s, max_len, words)
    length = end - start
    if length < CLIP_MIN_S or length > max_len + 1e-6:
        return None
    return round(start, TIME_DECIMALS), round(end, TIME_DECIMALS)


def pad_window(
    start: float, end: float, duration_s: float, max_len: float, words: Sequence[Word]
) -> tuple[float, float]:
    """Widen by CLIP_LEAD_PAD_S / CLIP_TAIL_PAD_S so the first and last words are not
    clipped, never into a neighbouring word, past the video, or beyond `max_len`. Without
    words there is nothing to protect, so the window stays as it is."""
    if not words:
        return start, end
    before = max((w.end for w in words if w.end <= start), default=0.0)
    after = min((w.start for w in words if w.start >= end), default=duration_s)
    padded_start = max(0.0, before, start - CLIP_LEAD_PAD_S)
    padded_end = min(duration_s, after, end + CLIP_TAIL_PAD_S)
    if padded_end - padded_start > max_len:
        return start, end
    return padded_start, padded_end


def _first_word(words: Sequence[Word], at: float) -> str:
    following = [word for word in words if word.start >= at - 1e-6]
    if not following:
        return ""
    first = min(following, key=lambda word: word.start)
    return first.text.strip().lower().strip(_WORD_EDGES)


def with_context(
    start: float, end: float, max_len: float, words: Sequence[Word]
) -> tuple[float, float]:
    """Move the start back to the setup when the clip opens mid-thought (D-044): while the
    first word is a continuation ("so", "and", "exactly", "toh", ...), start at the previous
    sentence if it begins within CONTEXT_FIX_REACH_S and the clip stays within `max_len`;
    at most CONTEXT_FIX_SENTENCES times. The end never moves."""
    if not words:
        return start, end
    starts = sentence_edges(words).starts
    for _ in range(CONTEXT_FIX_SENTENCES):
        if _first_word(words, start) not in DANGLING_STARTS:
            break
        earlier = last_between(starts, start - CONTEXT_FIX_REACH_S, start - 0.01)
        if earlier is None or end - earlier > max_len:
            break
        start = earlier
    return round(start, TIME_DECIMALS), end


def conflicts(
    start: float, end: float, accepted: Sequence[SelectionClip], taken: Sequence[Window] = ()
) -> bool:
    """True when the window overlaps an accepted clip or an already made one (`taken`), or
    comes within the minimum gap of it."""
    windows = [*((clip.start, clip.end) for clip in accepted), *taken]
    return any(
        start < high + CLIP_MIN_GAP_S and end > low - CLIP_MIN_GAP_S for low, high in windows
    )


# ---------- building clips ----------


def all_words(transcript: TranscriptFile | None) -> list[Word]:
    if transcript is None:
        return []
    return [word for segment in transcript.segments for word in segment.words]


def words_between(words: Sequence[Word], start: float, end: float) -> list[Word]:
    return [word for word in words if word.end > start and word.start < end]


def repair_clip(
    raw: LlmClip,
    candidates: Sequence[Candidate],
    facts: VideoFacts,
    words: Sequence[Word],
    extended: bool,
) -> SelectionClip | None:
    """A valid clip from the LLM's answer, or None when its times cannot be repaired."""
    start, end = raw.start, raw.end
    candidate_id = raw.candidate_id
    candidate = None
    if candidate_id is not None and 0 <= candidate_id < len(candidates):
        candidate = candidates[candidate_id]
        low = max(0.0, candidate.start - CLIP_CONTEXT_BEFORE_S)
        high = min(facts.duration_s, candidate.end + CLIP_REGION_MARGIN_S)
        start, end = max(start, low), min(end, high)
    allow_long = extended and raw.needs_extended
    max_len = CLIP_EXTENDED_MAX_S if allow_long else CLIP_STANDARD_MAX_S
    window = fit_window(start, end, facts.duration_s, max_len, words)
    if window is None and candidate is not None:
        # The LLM named the moment but its times miss it (a real answer gave 16645 s in a
        # 10454 s video): use the candidate's window; the review and the context engine
        # then place the clip inside it (D-073).
        logger.info(
            "llm clip times %.1f-%.1f miss candidate %s (%.1f-%.1f): using its window",
            raw.start, raw.end, candidate_id, candidate.start, candidate.end,
        )  # fmt: skip
        window = fit_window(candidate.start, candidate.end, facts.duration_s, max_len, words)
    if window is None:
        return None
    start, end = with_context(window[0], window[1], max_len, words)
    title = clean_title(raw.title) or fallback_title(start)
    return SelectionClip(
        start=start,
        end=end,
        title=title,
        youtube_title=truncate_words(raw.youtube_title.strip() or title, YOUTUBE_TITLE_MAX_CHARS),
        youtube_description=truncate_words(raw.youtube_description.strip(), DESCRIPTION_MAX_CHARS),
        hashtags=clean_hashtags(raw.hashtags),
        linkedin_post=truncate_words(raw.linkedin_post.strip(), LINKEDIN_MAX_CHARS),
        reason=truncate_words(_reason_text(raw), REASON_MAX_CHARS),
        score=min(1.0, max(0.0, raw.score)),
        needs_extended=end - start > CLIP_STANDARD_MAX_S,
        moment_type=(raw.moment_type or raw.category).strip().lower()[:30],
        setup_at=_setup_at(raw.setup_at, start),
    )


def _setup_at(value: float | None, start: float) -> float | None:
    """The LLM's setup time when it lies before the clip, inside the video (D-051)."""
    if value is None or not math.isfinite(value) or not 0 <= value < start:
        return None
    return round(value, 2)


def _reason_text(raw: LlmClip) -> str:
    """The LLM's reason, led by its category when it gave one: "Funny: ..." (D-035)."""
    reason = raw.reason.strip()
    category = strip_emoji(raw.category).strip().strip(".:").capitalize()[:20]
    return f"{category}: {reason}" if category and reason else reason or category


def fallback_title(start: float) -> str:
    """An honest plain title for a clip without LLM text (D-043: never the transcript's first
    words, which read like a random caption)."""
    return f"Highlight at {clock(start)}"


def rank_by_speech(candidates: Sequence[Candidate], words: Sequence[Word]) -> list[Candidate]:
    """Weigh each candidate by how much is said in its window (D-033) and sort best first.

    The factor runs from SPEECH_FLOOR (silence) to 1 (SPEECH_FULL_WPS words per second or
    more) and is recorded as the `speech` signal. Videos where the windows together hold
    little speech (music, gameplay without commentary) keep their order and scores.
    """
    if not words or not candidates:
        return list(candidates)
    rates = [words_per_second(words, c.start, c.end) for c in candidates]
    seconds = sum(c.end - c.start for c in candidates)
    overall = sum(r * (c.end - c.start) for r, c in zip(rates, candidates, strict=True))
    if seconds <= 0 or overall / seconds < SPEECH_VIDEO_MIN_WPS:
        return list(candidates)
    ranked: list[Candidate] = []
    for candidate, rate in zip(candidates, rates, strict=True):
        speech = min(1.0, rate / SPEECH_FULL_WPS)
        factor = SPEECH_FLOOR + (1.0 - SPEECH_FLOOR) * speech
        ranked.append(
            candidate.model_copy(
                update={
                    "score": round(candidate.score * factor, 3),
                    "signals": candidate.signals.model_copy(update={"speech": round(speech, 3)}),
                }
            )
        )
    return sorted(ranked, key=lambda c: -c.score)


def prompt_candidates(
    candidates: Sequence[Candidate],
    transcript: TranscriptFile | None,
    evidence: Evidence | None = None,
) -> list[PromptCandidate]:
    """Candidates with their transcript lines in [start - 90, end + 30] (D-044) and what the
    other stages found there (D-043) for the prompt."""
    segments = transcript.segments if transcript is not None else []
    seen = evidence or Evidence()
    result = []
    for index, candidate in enumerate(candidates):
        low = candidate.start - CLIP_CONTEXT_BEFORE_S
        high = candidate.end + CLIP_REGION_MARGIN_S
        lines = [(s.start, s.text) for s in segments if s.end > low and s.start < high and s.text]
        signals = {
            name: value
            for name, value in candidate.signals.model_dump().items()
            if value is not None
        }
        facts = moment_facts(seen, candidate.start, candidate.end, candidate.screen)
        if candidate.found:
            # D-077: what the transcript scan saw here, as a hint, not a verdict.
            facts.insert(0, f"Found when reading the whole transcript: {candidate.found}")
        facts += chat_facts(seen, candidate)
        chat = chat_sample(seen, candidate.reaction_t or candidate.peak_t)
        result.append(
            PromptCandidate(
                index, candidate.start, candidate.end, candidate.score, signals, lines,
                facts, chat,
            )
        )  # fmt: skip
    return result


@dataclass(frozen=True)
class Evidence:
    """What the other stages found in the whole video (D-043): screen type, sound events and
    the chat replay. Every part is optional."""

    screen: ScreenFile | None = None
    events: SoundEvents | None = None
    chat: Sequence[ChatMessage] = ()
    # Text read on screen around the candidates (D-045).
    text: ScreenText | None = None


def moment_facts(
    evidence: Evidence, start: float, end: float, shares: dict[str, float] | None = None
) -> list[str]:
    """ "On screen: ..." and "Sounds: ..." lines for [start, end) (D-043)."""
    facts: list[str] = []
    if shares is None and evidence.screen is not None:
        shares = window_shares(evidence.screen, start, end) or None
    if shares:
        facts.append(f"On screen: {describe(shares)}")
    if evidence.events is not None:
        moments = timeline(evidence.events, start, end)
        if moments:
            facts.append("Sounds: " + "; ".join(f"{clock(t)} {text}" for t, text in moments))
    if evidence.text is not None:
        texts = texts_between(evidence.text, start, end)
        if texts:
            facts.append("On-screen text: " + ", ".join(f'"{text}"' for text in texts))
    return facts


def _group_counts(messages: Sequence[ChatMessage]) -> str:
    counts: dict[str, int] = {}
    for message in messages:
        for group in message_groups(message.text):
            counts[group] = counts.get(group, 0) + 1
    return ", ".join(f"{group} {n}" for group, n in sorted(counts.items(), key=lambda p: -p[1]))


def chat_facts(evidence: Evidence, candidate: Candidate) -> list[str]:
    """How chat reacted in the candidate (D-042, D-043)."""
    if not evidence.chat:
        return []
    inside = [m for m in evidence.chat if candidate.start <= m.t < candidate.end]
    if candidate.reaction_t is None:
        if not inside:
            return []
        groups = _group_counts(inside)
        return [f"Chat: {len(inside)} messages here" + (f" ({groups})" if groups else "")]
    near = [
        m
        for m in evidence.chat
        if candidate.reaction_t - CHAT_SAMPLE_BEFORE_S
        <= m.t
        < candidate.reaction_t + CHAT_SAMPLE_AFTER_S
    ]
    groups = _group_counts(near)
    line = f"Chat reacts at {clock(candidate.reaction_t)}" + (f" ({groups})" if groups else "")
    if candidate.cause_t is not None:
        line += f"; the likely cause is at {clock(candidate.cause_t)}, so start before it"
    return [line]


def chat_sample(evidence: Evidence, at: float) -> list[str]:
    """Up to CHAT_SAMPLE_COUNT distinct chat messages around `at`, reactions first."""
    near = [m for m in evidence.chat if at - CHAT_SAMPLE_BEFORE_S <= m.t < at + CHAT_SAMPLE_AFTER_S]
    ordered = sorted(near, key=lambda m: (not message_groups(m.text), m.t))
    sample: list[str] = []
    seen: set[str] = set()
    for message in ordered:
        key = message.text.strip().lower()
        if key and key not in seen:
            seen.add(key)
            sample.append(message.text.strip())
        if len(sample) >= CHAT_SAMPLE_COUNT:
            break
    return sample


def video_facts(evidence: Evidence) -> list[str]:
    """One line on what the whole video mostly shows (D-043), e.g. "Mostly on screen:
    gameplay 78%, people talking 15%"."""
    if evidence.screen is None or not evidence.screen.shares:
        return []
    shares = window_shares(evidence.screen, 0, len(evidence.screen.shares) * evidence.screen.step_s)
    text = describe(shares)
    return [f"Mostly on screen: {text}"] if text else []


def write_titles(
    clips: Sequence[SelectionClip],
    facts: VideoFacts,
    transcript: TranscriptFile | None,
    evidence: Evidence,
    client: LlmClient,
) -> list[SelectionClip]:
    """The title step (D-043): clips filled without the LLM get their text from one LLM call
    with their transcript and evidence. Clips that already have LLM text are returned as they
    are. If the call fails, the fallback text stays (an honest "Highlight at mm:ss" title)
    and the failure is logged: the clips are still good, only their text is plain."""
    todo = [index for index, clip in enumerate(clips) if not clip.from_llm]
    if not todo:
        return list(clips)
    segments = transcript.segments if transcript is not None else []
    items = []
    for index in todo:
        clip = clips[index]
        lines = [(s.start, s.text) for s in segments if s.end > clip.start and s.start < clip.end]
        chat = chat_sample(evidence, (clip.start + clip.end) / 2)
        items.append(
            TitleClip(
                index,
                clip.start,
                clip.end,
                lines,
                moment_facts(evidence, clip.start, clip.end),
                chat,
            )
        )
    try:
        answer = client.complete_json(
            title_system(), title_user(facts.title, facts.channel, items), TitleAnswer,
            LLM_SELECT_TEMPERATURE,
        )  # fmt: skip
    except AppError as exc:
        logger.warning("title step failed: %s", exc.code)
        return list(clips)
    result = list(clips)
    for text in answer.clips:
        if text.id not in todo:
            continue
        clip = result[text.id]
        title = clean_title(text.title)
        if not title:
            continue
        result[text.id] = clip.model_copy(
            update={
                "title": title,
                "youtube_title": truncate_words(
                    text.youtube_title.strip() or title, YOUTUBE_TITLE_MAX_CHARS
                ),
                "youtube_description": truncate_words(
                    text.youtube_description.strip() or clip.youtube_description,
                    DESCRIPTION_MAX_CHARS,
                ),
                "hashtags": clean_hashtags(text.hashtags),
                "linkedin_post": truncate_words(
                    text.linkedin_post.strip() or clip.linkedin_post, LINKEDIN_MAX_CHARS
                ),
                "reason": truncate_words(text.reason.strip() or clip.reason, REASON_MAX_CHARS),
                "from_llm": True,
            }
        )
    logger.info(
        "title step clips=%s written=%s",
        len(todo),
        sum(c.from_llm for c in result) - (len(clips) - len(todo)),
    )
    return result


def build_selection(
    answer: SelectionAnswer,
    candidates: Sequence[Candidate],
    facts: VideoFacts,
    transcript: TranscriptFile | None,
    count: int,
    extended: bool,
    taken: Sequence[Window] = (),
) -> SelectionFile:
    """Validate and repair the LLM's clips, at most `count` of them. Nothing may overlap or
    come within the gap of a `taken` window (clips already made). Open slots stay open
    (D-071): no clip is made from a candidate the LLM did not choose."""
    words = all_words(transcript)
    accepted: list[SelectionClip] = []
    # Most important first (D-035): the LLM's own score, then the order it listed them in.
    ranked = sorted(enumerate(answer.clips), key=lambda pair: (-pair[1].score, pair[0]))
    for _, raw in ranked:
        if len(accepted) >= count:
            break
        clip = repair_clip(raw, candidates, facts, words, extended)
        if clip is None:
            logger.info(
                "llm clip dropped: times cannot be repaired (%.1f-%.1f, candidate %s)",
                raw.start, raw.end, raw.candidate_id,
            )  # fmt: skip
            continue
        if conflicts(clip.start, clip.end, accepted, taken):
            logger.info("llm clip dropped: overlaps another clip (%.1f-%.1f)", clip.start, clip.end)
            continue
        accepted.append(clip)
    logger.info("selection clips=%s answered=%s", len(accepted), len(answer.clips))
    return SelectionFile(clips=accepted)


def ask_drafts(
    facts: VideoFacts,
    candidates: Sequence[PromptCandidate],
    drafts: int,
    strategy: GameStrategy,
    extended: bool,
    client: LlmClient,
    *,
    taken: Sequence[Window] = (),
    video_facts: Sequence[str] = (),
) -> SelectionAnswer:
    """Round 1 (D-080): one call per SELECT_BATCH_SIZE candidates, so a long stream's 30-40
    candidates each keep enough transcript in the prompt. With more than one batch each call
    names at most SELECT_BATCH_PICKS drafts; the answers are joined and `build_selection`
    keeps the best by the checklist score. A batch whose answer is unusable is skipped.

    Raises:
        AppError: LLM_AUTH_FAILED or LLM_RATE_LIMITED from any call; LLM_BAD_RESPONSE when
            no batch gave a usable answer.
    """
    batches = [
        candidates[i : i + SELECT_BATCH_SIZE] for i in range(0, len(candidates), SELECT_BATCH_SIZE)
    ]
    picks = drafts if len(batches) <= 1 else min(drafts, SELECT_BATCH_PICKS)
    system = system_for(picks, extended, strategy)
    clips: list[LlmClip] = []
    failure: AppError | None = None
    for batch in batches:
        user = select_user(
            facts.title, facts.channel, facts.duration_s, picks, batch, taken=taken,
            video_facts=video_facts,
        )  # fmt: skip
        try:
            answer = client.complete_json(system, user, SelectionAnswer, LLM_SELECT_TEMPERATURE)
        except AppError as error:
            if error.code is not ErrorCode.LLM_BAD_RESPONSE:
                raise
            logger.warning("draft batch from candidate %s skipped: %s", batch[0].id, error)
            failure = error
            continue
        clips += answer.clips
    if failure is not None and not clips:
        raise failure
    logger.info("draft batches=%s drafts=%s", len(batches), len(clips))
    return SelectionAnswer(clips=clips)


def run_select(
    video_dir: Path,
    facts: VideoFacts,
    candidates: Sequence[Candidate],
    transcript: TranscriptFile | None,
    *,
    count: int,
    extended: bool,
    client: LlmClient,
    evidence: Evidence | None = None,
    reviewer: Reviewer | None = None,
    widen: Widen | None = None,
) -> SelectionFile:
    """Write `selection.json` (skipped when a valid copy exists). With a `reviewer` (D-046)
    round 1 drafts more clips and round 2 keeps, fixes or drops them after a close look.

    Raises:
        AppError: LLM_AUTH_FAILED, LLM_RATE_LIMITED, or LLM_BAD_RESPONSE from the call.
    """
    cached = load_cached(video_dir)
    if cached is not None:
        return cached
    # Candidate ids in the prompt and in the answer refer to this re-ranked list.
    candidates = rank_by_speech(candidates, all_words(transcript))
    seen = evidence or Evidence()
    strategy = strategy_for(facts, seen)
    drafts = draft_count(count, reviewer)
    answer = ask_drafts(
        facts, prompt_candidates(candidates, transcript, seen), drafts, strategy, extended,
        client, video_facts=video_facts(seen),
    )  # fmt: skip
    drafted = build_selection(
        answer, candidates, facts, transcript, pool_size(drafts, reviewer), extended
    ).clips
    trace = trace_drafts(TraceRun(origin="first run"), answer, drafted)
    selection = SelectionFile(
        clips=finish(
            drafted,
            count,
            facts,
            transcript,
            seen,
            client,
            reviewer,
            strategy=strategy,
            widen=widen,
            trace=trace,
        )
    )
    write_json_atomic(video_dir / SELECTION_FILE_NAME, selection)
    record_run(video_dir, trace)
    return selection


def select_more(
    facts: VideoFacts,
    candidates: Sequence[Candidate],
    transcript: TranscriptFile | None,
    taken: Sequence[Window],
    *,
    count: int,
    extended: bool,
    client: LlmClient,
    evidence: Evidence | None = None,
    reviewer: Reviewer | None = None,
    widen: Widen | None = None,
    trace: TraceRun | None = None,
) -> list[SelectionClip]:
    """More clips for a video that has some (D-034): the same selection as `run_select`, but
    the prompt lists the clips already made, no new clip may overlap or come within the gap
    of one, and nothing is cached (each round is a new choice). A `trace` is filled with what
    the run did (D-082); the caller records it.

    Raises:
        AppError: LLM_AUTH_FAILED, LLM_RATE_LIMITED, or LLM_BAD_RESPONSE from the call.
    """
    if not candidates:
        return []
    candidates = rank_by_speech(candidates, all_words(transcript))
    seen = evidence or Evidence()
    strategy = strategy_for(facts, seen)
    drafts = draft_count(count, reviewer)
    answer = ask_drafts(
        facts, prompt_candidates(candidates, transcript, seen), drafts, strategy, extended,
        client, taken=taken, video_facts=video_facts(seen),
    )  # fmt: skip
    drafted = build_selection(
        answer, candidates, facts, transcript, pool_size(drafts, reviewer), extended, taken
    ).clips
    if trace is not None:
        trace_drafts(trace, answer, drafted)
    return finish(drafted, count, facts, transcript, seen, client, reviewer, taken,
                  strategy=strategy, widen=widen, trace=trace)  # fmt: skip


def trace_drafts(
    trace: TraceRun, answer: SelectionAnswer, drafted: Sequence[SelectionClip]
) -> TraceRun:
    """Round 1 in the trace (D-082): what the LLM named and what was kept for the review."""
    trace.drafts = [
        TraceClip(start=c.start, end=c.end, score=c.score,
                  note=f"prompt id {c.candidate_id}" if c.candidate_id is not None else "")
        for c in answer.clips
    ]  # fmt: skip
    trace.pool = [TraceClip(start=c.start, end=c.end, score=c.score) for c in drafted]
    return trace


# ---------- round 2: the review (D-046) ----------

# (draft id, start, end) -> the close analysis of that draft.
Reviewer = Callable[[int, float, float], ClipAnalysis]
# Transcribes the parts of these (start, end) ranges not transcribed yet and returns the
# whole transcript (D-074); the reviewer must read the same words afterwards.
Widen = Callable[[list[tuple[float, float]]], TranscriptFile | None]


def draft_count(count: int, reviewer: Reviewer | None) -> int:
    """Round 1 drafts REVIEW_DRAFT_FACTOR x the clips wanted when a review follows."""
    if reviewer is None:
        return count
    return max(count, min(REVIEW_DRAFT_MAX, count * REVIEW_DRAFT_FACTOR))


def strategy_for(facts: VideoFacts, evidence: Evidence) -> GameStrategy:
    """The game strategy (D-050) from the video's title and channel and the on-screen text
    already read."""
    texts = [t for items in evidence.text.frames.values() for t in items] if evidence.text else []
    strategy = detect_strategy(facts.title, facts.channel, texts)
    logger.info("context strategy=%s", strategy.name)
    return strategy


def system_for(count: int, extended: bool, strategy: GameStrategy) -> str:
    guidance = strategy.guidance if strategy is not GENERIC else ""
    return select_system(count, extended, guidance, sorted(strategy.templates))


def pool_size(drafts: int, reviewer: Reviewer | None) -> int:
    """Without a review, SELECT_SPARES extra clips are built so a clip the context engine
    rejects can be replaced (D-050)."""
    return drafts if reviewer is not None else drafts + SELECT_SPARES


def _limits(clip: SelectionClip, minimum: float) -> Limits:
    longest = CLIP_EXTENDED_MAX_S if clip.needs_extended else CLIP_STANDARD_MAX_S
    return Limits(min_s=minimum, max_s=max(longest, clip.end - clip.start))


def finish(
    drafts: Sequence[SelectionClip],
    count: int,
    facts: VideoFacts,
    transcript: TranscriptFile | None,
    evidence: Evidence,
    client: LlmClient,
    reviewer: Reviewer | None,
    taken: Sequence[Window] = (),
    strategy: GameStrategy | None = None,
    widen: Widen | None = None,
    trace: TraceRun | None = None,
) -> list[SelectionClip]:
    """The final clips: reviewed when there is a reviewer, gated by the quality bar
    (D-071: reviewer-dropped drafts and clips scored under CLIP_QUALITY_MIN never reach the
    engine), made coherent by the context engine (D-050), then the title step for any clip
    still without LLM text. May return fewer than `count` clips, or none. A `trace` gets the
    review's verdicts, the bar's outcome and the engine's clips (D-082)."""
    if not drafts:
        return []
    strategy = strategy or strategy_for(facts, evidence)
    if reviewer is not None and widen is not None:
        # D-074: the review and the engine see what is said around each draft, not only in
        # the candidate spans (the cause of a chase came before the transcribed part).
        zones = [
            (max(0.0, d.start - REVIEW_ZONE_S), min(facts.duration_s, d.end + REVIEW_ZONE_S))
            for d in drafts
        ]
        transcript = widen(zones) or transcript
    engine = ContextEngine(
        strategy, all_words(transcript), facts.duration_s,
        screen=evidence.screen, events=evidence.events, text=evidence.text,
    )  # fmt: skip
    if reviewer is None:
        passed = [d for d in drafts if passes(d)]
        chosen_drafts = with_floor(passed, drafts, count, llm_score)
        # D-083: the next best clips under the bar wait in reserve, in case the final check
        # drops clips and fewer than the floor are left.
        spare = in_reserve(chosen_drafts, drafts, llm_score)
        pool = [
            d.model_copy(update={"verdict": NO_REVIEW if d in passed else BELOW_BAR})
            for d in [*chosen_drafts, *spare]
        ]
        if trace is not None:
            trace.review = [
                TraceClip(start=d.start, end=d.end, score=llm_score(d),
                          note=f"{NO_REVIEW}; "
                               f"{bar_outcome(d in passed, d in chosen_drafts, d in spare)}")
                for d in drafts
            ]  # fmt: skip
        every = [
            Moment(key=i, start=c.start, end=c.end, llm_score=c.score,
                   group=0 if c.from_llm and c.verdict == NO_REVIEW else 1,
                   limits=_limits(c, AUTO_CLIP_MIN_S), moment_type=c.moment_type,
                   setup_at=c.setup_at)
            for i, c in enumerate(pool)
        ]  # fmt: skip
        moments, reserve = every[: len(chosen_drafts)], every[len(chosen_drafts) :]
    else:
        reviewed = review_pool(drafts, count, facts, transcript, client, reviewer, engine)
        usable = [e for e in reviewed if e.tier != DROPPED_TIER]
        good = [e for e in usable if passes(e.clip)]
        entries = with_floor(good, usable, count, lambda e: llm_score(e.clip))
        extra = in_reserve(entries, usable, lambda e: llm_score(e.clip))
        if trace is not None:
            trace.review = [
                TraceClip(start=e.clip.start, end=e.clip.end, score=llm_score(e.clip),
                          note=f"{VERDICTS[e.tier]}; "
                               f"{bar_outcome(e in good, e in entries, e in extra)}")
                for e in reviewed
            ]  # fmt: skip
        pool = [
            entry.clip.model_copy(
                update={"verdict": VERDICTS[entry.tier] if entry in good else BELOW_BAR}
            )
            for entry in [*entries, *extra]
        ]
        every = [
            entry.moment(i) if entry in good else replace(entry.moment(i), group=1)
            for i, entry in enumerate([*entries, *extra])
        ]
        moments, reserve = every[: len(entries)], every[len(entries) :]
    chosen = engine.select(
        moments, count, taken, client, facts.title, reserve=reserve, floor=CLIP_FLOOR
    )
    clips = [_placed_clip(pool[item.moment.key], item) for item in chosen]
    if trace is not None:
        trace.checked = [
            TraceClip(start=c.start, end=c.end, note=c.note) for c in engine.final_checks
        ]
        trace.chosen = [
            TraceClip(start=c.start, end=c.end, score=c.score, note=c.verdict) for c in clips
        ]
    logger.info(
        "context strategy=%s drafts=%s passed=%s kept=%s wanted=%s",
        strategy.name, len(drafts), len(pool), len(clips), count,
    )  # fmt: skip
    return write_titles(clips, facts, transcript, evidence, client)


# What the review said about a clip (D-071, for the rating harness), by PoolEntry tier.
NO_REVIEW = "no review"
DROPPED_TIER = 3
VERDICTS = {
    -1: "review failed",
    0: "kept by reviewer",
    1: "not mentioned by reviewer",
    2: "kept by reviewer (draft times)",
    3: "dropped by reviewer",
}


BELOW_BAR = "below the quality bar (floor)"


def bar_outcome(passed: bool, used: bool, spare: bool = False) -> str:
    """The quality bar's outcome for one reviewed clip, in the trace's words (D-082)."""
    if passed:
        return "passed the bar"
    if used:
        return "used to reach the floor"
    return "kept in reserve for the floor" if spare else "not used"


_Item = TypeVar("_Item")


def with_floor(
    passed: Sequence[_Item],
    usable: Sequence[_Item],
    count: int,
    score: Callable[[_Item], float],
) -> list[_Item]:
    """The quality floor (D-081): the clips that passed the bar, and when fewer than
    CLIP_FLOOR (or `count`) did, the best other `usable` ones (never reviewer-dropped) whose
    score is at least CLIP_FLOOR_SCORE_MIN, best first, up to that floor."""
    missing = min(CLIP_FLOOR, count) - len(passed)
    if missing <= 0:
        return list(passed)
    others = sorted(
        (item for item in usable if item not in passed and score(item) >= CLIP_FLOOR_SCORE_MIN),
        key=lambda item: -score(item),
    )[:missing]
    if others:
        logger.info("quality floor: %s clip(s) below the bar added", len(others))
    return [*passed, *others]


def in_reserve(
    used: Sequence[_Item], usable: Sequence[_Item], score: Callable[[_Item], float]
) -> list[_Item]:
    """The usable clips not chosen yet whose score reaches CLIP_FLOOR_SCORE_MIN, best first
    (D-083): the engine takes them only to keep the floor when the final check drops clips."""
    return sorted(
        (item for item in usable if item not in used and score(item) >= CLIP_FLOOR_SCORE_MIN),
        key=lambda item: -score(item),
    )


def llm_score(clip: SelectionClip) -> float:
    """The LLM's score of a clip it chose; 0 for a placeholder it did not choose."""
    return clip.score if clip.from_llm else 0.0


def passes(clip: SelectionClip) -> bool:
    """The quality bar (D-071): an LLM-chosen clip whose score is at least CLIP_QUALITY_MIN."""
    if not clip.from_llm or clip.score < CLIP_QUALITY_MIN:
        logger.info("quality bar dropped %.1f-%.1f (score %.2f, llm %s)", clip.start, clip.end,
                    clip.score, clip.from_llm)  # fmt: skip
        return False
    return True


def _placed_clip(clip: SelectionClip, placed: Placed) -> SelectionClip:
    length = total(placed.parts) if placed.parts else placed.end - placed.start
    return clip.model_copy(
        update={
            "llm_score": clip.score,
            "start": placed.start,
            "end": placed.end,
            "score": placed.score,
            "needs_extended": length > CLIP_STANDARD_MAX_S,
            "moment_type": placed.template.name,
            "quality": placed.summary(),
            "parts": [list(part) for part in placed.parts],
        }
    )


@dataclass(frozen=True)
class PoolEntry:
    """One clip the review produced (D-046) with what the context engine needs (D-050).
    `tier`: 0 kept by the reviewer, 1 not mentioned, 2 mentioned but not placed, 3 dropped."""

    clip: SelectionClip
    analysis: ClipAnalysis
    tier: int
    verdict: ReviewClip | None = None
    draft: int = 0

    def moment(self, key: int) -> Moment:
        verdict = self.verdict
        refs = MomentRefs()
        kind = self.clip.moment_type
        if verdict is not None:
            refs = MomentRefs(
                setup=verdict.setup, core=tuple(verdict.core), payoff=verdict.payoff,
                end_after=verdict.end_after, multi_round=verdict.multi_round,
            )  # fmt: skip
            kind = verdict.moment_type or verdict.category or kind
        return Moment(
            key=key, start=self.clip.start, end=self.clip.end, llm_score=self.clip.score,
            limits=_limits(self.clip, AUTO_CLIP_MIN_S), moment_type=kind, refs=refs,
            group={-1: 0, 0: 0, 1: 1, 2: 1}.get(self.tier, 2), analysis=self.analysis,
            setup_at=self.clip.setup_at,
        )  # fmt: skip


def review_clips(
    drafts: Sequence[SelectionClip],
    count: int,
    facts: VideoFacts,
    transcript: TranscriptFile | None,
    client: LlmClient,
    reviewer: Reviewer,
    taken: Sequence[Window] = (),
) -> list[SelectionClip]:
    """Round 2 (D-046) on its own: the review's clips in order, without the context engine:
    kept clips with fixed times and text, best first; dropped ones are gone. Drafts it did not
    mention fill up to `count`. If the call fails, the first `count` drafts are used."""
    entries = review_pool(drafts, count, facts, transcript, client, reviewer)
    if entries and all(e.tier == -1 for e in entries):
        return [e.clip for e in entries][:count]
    kept: list[SelectionClip] = []
    for tier in (0, 1, 2, 3):
        if tier == 3 and any(e.tier == 0 for e in entries if e.clip in kept):
            break
        for entry in (e for e in entries if e.tier == tier):
            if len(kept) >= count:
                break
            clip = entry.clip
            if tier > 0 and any(c.start == clip.start for c in kept):
                continue
            if not conflicts(clip.start, clip.end, kept, taken):
                kept.append(clip)
    return kept


def review_pool(
    drafts: Sequence[SelectionClip],
    count: int,
    facts: VideoFacts,
    transcript: TranscriptFile | None,
    client: LlmClient,
    reviewer: Reviewer,
    engine: ContextEngine | None = None,
) -> list[PoolEntry]:
    """Round 2 (D-046): analyse every draft closely, send the timelines (with the context ids
    of D-050 when there is an `engine`, and frames when the model takes images) to the LLM,
    and return every usable clip with its tier: reviewer's kept clips (its times and text,
    then the rule fixes), drafts it did not mention, drafts it mentioned but whose answer
    could not be placed, and dropped drafts, each auto-fixed. If the call fails, every draft
    auto-fixed with tier -1 (logged)."""
    # Drafts are analysed REVIEW_WORKERS at a time: most of the time is ffmpeg seeks and OCR.
    with ThreadPoolExecutor(max_workers=REVIEW_WORKERS, thread_name_prefix="review") as pool:
        analyses = list(
            pool.map(lambda pair: reviewer(pair[0], pair[1].start, pair[1].end), enumerate(drafts))
        )
    timelines = []
    for draft, analysis in zip(drafts, analyses, strict=True):
        text = describe_analysis(analysis)
        if engine is not None:
            text += "\n" + describe_context(engine.context(draft.start, draft.end, analysis))
        timelines.append((text, [label for label, _ in analysis.frames]))
    images = [image for a in analyses for _, image in a.frames]
    strategy = engine.strategy if engine is not None else GENERIC
    system = review_system(
        count, REVIEW_MIN_S, strategy.guidance if strategy is not GENERIC else "",
        sorted(strategy.templates),
    )  # fmt: skip
    user = review_user(facts.title, facts.channel, count, timelines)
    answer: ReviewAnswer | None = None
    for attached in [images, []] if images else [[]]:
        try:
            answer = client.complete_json(
                system, user if attached else _without_images(user), ReviewAnswer,
                LLM_SELECT_TEMPERATURE, images=attached,
            )  # fmt: skip
            break
        except AppError as exc:
            logger.warning("review call failed (images=%s): %s", len(attached), exc.code)
            # A model without image input answers badly; try once more with text only.
            if exc.code != ErrorCode.LLM_BAD_RESPONSE or not attached:
                break
    if answer is None:
        return [
            PoolEntry(auto_fixed(draft, analysis), analysis, -1, draft=i)
            for i, (draft, analysis) in enumerate(zip(drafts, analyses, strict=True))
        ]
    words = all_words(transcript)
    entries: list[PoolEntry] = []
    handled: set[int] = set()
    ordered = sorted(enumerate(answer.clips), key=lambda p: (not p[1].keep, -p[1].score, p[0]))
    for _, verdict in ordered:
        if not 0 <= verdict.id < len(drafts) or verdict.id in handled:
            continue
        handled.add(verdict.id)
        if not verdict.keep:
            logger.info("review dropped draft %s: %s", verdict.id, verdict.problem[:120])
            continue
        draft, analysis = drafts[verdict.id], analyses[verdict.id]
        clip = apply_verdict(verdict, draft, analysis, facts, words)
        logger.info(
            "review kept draft %s: draft %.1f-%.1f zone %.1f-%.1f answer %s-%s ids %s -> %s",
            verdict.id, draft.start, draft.end, analysis.zone_start, analysis.zone_end,
            verdict.start, verdict.end, ",".join(verdict.core)[:40] or "-",
            "unusable" if clip is None else f"{clip.start:.1f}-{clip.end:.1f}",
        )  # fmt: skip
        if clip is None:
            # The answer's times cannot be placed: keep the reviewer's text on the draft,
            # with the automatic fixes instead of its times.
            clip = apply_verdict(
                verdict.model_copy(update={"start": None, "end": None}),
                auto_fixed(draft, analysis), analysis, facts, words,
            )  # fmt: skip
        if clip is None:
            continue
        # The code owns the edges (a real review kept the draft times +-1 s on all 5 clips):
        # the rule fixes run on every kept clip.
        clip = auto_fixed(clip, analysis)
        kind = (verdict.moment_type or verdict.category).strip().lower()[:30]
        entries.append(PoolEntry(clip.model_copy(update={"moment_type": kind or clip.moment_type}),
                                 analysis, 0, verdict, verdict.id))  # fmt: skip
    rejected = {verdict.id for verdict in answer.clips if not verdict.keep}
    # A kept draft that already has its reviewed clip is not added again with its raw times
    # (D-074: when the critic dropped the reviewed clip, the raw draft came back in its place).
    placed = {entry.draft for entry in entries}
    for tier, indexes in (
        (1, [i for i in range(len(drafts)) if i not in handled]),
        (2, [i for i in range(len(drafts)) if i in handled and i not in rejected | placed]),
        (3, [i for i in range(len(drafts)) if i in rejected]),
    ):
        for index in indexes:
            entries.append(
                PoolEntry(
                    auto_fixed(drafts[index], analyses[index]), analyses[index], tier, draft=index
                )
            )
    logger.info("review drafts=%s kept=%s images=%s", len(drafts),
                sum(1 for e in entries if e.tier == 0), len(images))  # fmt: skip
    return entries


def _without_images(user: str) -> str:
    return "\n".join(line for line in user.splitlines() if not line.startswith("Images: "))


def auto_fixed(draft: SelectionClip, analysis: ClipAnalysis) -> SelectionClip:
    """The draft fixed by rules (D-046); the code owns the clip edges. In order: skip a
    scoreboard/menu at the start; start AUTO_LEAD_S before late action, but never shorter
    than AUTO_KEEP_S (talk over a held angle keeps its setup); run through action that
    continues just past the end; never across a scene end. When the full fix is too short,
    the scene cut alone is used; the draft only when even that is too short."""
    opening_start = draft.start
    for row in (r for r in analysis.rows if draft.start - 1e-6 <= r.t < draft.end):
        if row.dull < REVIEW_DULL_MIN:
            break
        opening_start = row.t + REVIEW_STEP_S
    start, end = opening_start, draft.end
    inside = [t for t in analysis.actions if start <= t < end]
    if inside and inside[0] - start > AUTO_LATE_S:
        start = max(start, min(inside[0] - AUTO_LEAD_S, end - AUTO_KEEP_S))
    after = [t for t in analysis.actions if end <= t < analysis.zone_end]
    if after and after[0] - end <= AUTO_REACH_S:
        last = after[0]
        for t in after[1:]:
            if t - last > AUTO_GAP_S:
                break
            last = t
        end = min(analysis.zone_end, last + AUTO_TAIL_S, start + CLIP_STANDARD_MAX_S)
    for low, high in ((start, end), (opening_start, draft.end), (draft.start, draft.end)):
        cut_start, cut_end = cut_at_scene_end(low, high, analysis)
        if cut_end - cut_start >= REVIEW_MIN_S:
            start, end = cut_start, cut_end
            break
    else:
        return draft
    if (start, end) == (draft.start, draft.end):
        return draft
    return draft.model_copy(
        update={"start": round(start, TIME_DECIMALS), "end": round(end, TIME_DECIMALS)}
    )


def cut_at_scene_end(start: float, end: float, analysis: ClipAnalysis) -> tuple[float, float]:
    """A clip never runs across a round or scene end (D-046): at an end inside it, keep the
    side with more action (the earlier side on a tie)."""
    for t, _ in analysis.scene_ends:
        if not start + 3 < t < end - 3:
            continue
        before = sum(1 for a in analysis.actions if start <= a < t)
        after = sum(1 for a in analysis.actions if t <= a < end)
        if after > before:
            start = t
        else:
            end = t
    return start, end


def apply_verdict(
    verdict: ReviewClip,
    draft: SelectionClip,
    analysis: ClipAnalysis,
    facts: VideoFacts,
    words: Sequence[Word],
) -> SelectionClip | None:
    """The draft with the reviewer's times (kept inside the analysed zone, whole sentences,
    never across a scene end) and text. None when too short to keep."""
    start = draft.start if verdict.start is None else verdict.start
    end = draft.end if verdict.end is None else verdict.end
    if not (analysis.zone_start - 1 <= start < end <= analysis.zone_end + 1):
        # Times outside the analysed range (another unit, or clip-relative): not usable.
        return None
    start, end = max(analysis.zone_start, start), min(analysis.zone_end, end)
    if end - start < REVIEW_MIN_S:
        return None
    start, end = cut_at_scene_end(start, end, analysis)
    max_len = CLIP_EXTENDED_MAX_S if end - start > CLIP_STANDARD_MAX_S else CLIP_STANDARD_MAX_S
    window = fit_window(start, end, facts.duration_s, max_len, words)
    if window is not None:
        # Sentence snapping may move an edge a few seconds: back inside the scene.
        start, end = cut_at_scene_end(window[0], window[1], analysis)
    if end - start < REVIEW_MIN_S:
        return None
    title = clean_title(verdict.title)
    category = strip_emoji(verdict.category).strip().strip(".:").capitalize()[:20]
    reason = verdict.reason.strip()
    reason = f"{category}: {reason}" if category and reason else reason or draft.reason
    return SelectionClip(
        start=round(start, TIME_DECIMALS),
        end=round(end, TIME_DECIMALS),
        title=title or draft.title,
        youtube_title=truncate_words(
            verdict.youtube_title.strip() or title or draft.youtube_title, YOUTUBE_TITLE_MAX_CHARS
        ),
        youtube_description=truncate_words(
            verdict.youtube_description.strip() or draft.youtube_description,
            DESCRIPTION_MAX_CHARS,
        ),
        hashtags=clean_hashtags(verdict.hashtags) if verdict.hashtags else draft.hashtags,
        linkedin_post=truncate_words(
            verdict.linkedin_post.strip() or draft.linkedin_post, LINKEDIN_MAX_CHARS
        ),
        reason=truncate_words(reason, REASON_MAX_CHARS),
        score=min(1.0, max(0.0, verdict.score)),
        needs_extended=end - start > CLIP_STANDARD_MAX_S,
        from_llm=bool(title) or draft.from_llm,
    )
