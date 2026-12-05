"""Stage 6, candidates: `candidates.json` with the windows worth a closer look (docs/04
"Candidates", docs/08): the top windows by combined signal score and the moments the
transcript scan named (D-077), each window starting at the likely cause (D-078)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
import numpy.typing as npt
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config import (
    CANDIDATE_AFTER_S,
    CANDIDATE_BEFORE_S,
    CANDIDATE_COUNT_MAX,
    CANDIDATE_COUNT_MIN,
    CANDIDATE_EDGE_LEAD_MAX_S,
    CANDIDATE_EDGE_LEAD_SHARE,
    CANDIDATE_EDGE_TAIL_MAX_S,
    CANDIDATE_EDGE_TAIL_SHARE,
    CANDIDATE_EVERY_S,
    CANDIDATE_MAX_WINDOW_S,
    CANDIDATE_MIN_DISTANCE_S,
    CAUSE_LEAD_S,
    CAUSE_LEVEL,
    CAUSE_LOOKBACK_S,
    CHAT_CAUSE_MIN,
    CHAT_EDGE_LEAD_MAX_S,
    CHAT_EDGE_LEAD_SHARE,
    CHAT_EDGE_TAIL_MAX_S,
    CHAT_EDGE_TAIL_SHARE,
    CHAT_FALLBACK_BEFORE_S,
    CHAT_LAG_S,
    CHAT_LEAD_S,
    CHAT_LOOKBACK_S,
    CHAT_TAIL_S,
    CLIP_EXTENDED_MAX_S,
    CONTRAST_MIX,
    CONTRAST_SIGNALS,
    CONTRAST_WINDOW_S,
    COVERAGE_LONG_COUNT,
    COVERAGE_SHORT_MAX,
    FULL_TRANSCRIBE_MAX_S,
    MERGE_OVERLAP_SHARE,
    SCENE_DULL_MIN,
    SIGNAL_WEIGHTS,
    SMOOTH_WINDOW_S,
)
from app.core.files import write_json_atomic
from app.pipeline.scoring import (
    FloatArray,
    agreement,
    combine,
    edge_limits,
    moving_average,
    normalize,
    pick_peaks,
    positive_z,
    with_contrast,
)
from app.pipeline.screen import ScreenFile, dull_series, screen_factor, window_shares
from app.pipeline.signals import SignalFile

CANDIDATES_FILE_NAME = "candidates.json"
# Version 2 (D-076..D-078): new scoring, transcript moments, cause-first windows. Older files
# are found again.
CANDIDATES_VERSION: Literal[2] = 2
SCORE_DECIMALS = 3


class SignalScores(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat: float | None = None
    # Sound events (D-041): gunfire, explosions, shouting, laughter, cheering, ...
    sound: float | None = None
    audio: float | None = None
    motion: float | None = None
    # Exclamations, repeated words and faster talk in the transcript (D-076).
    talk: float | None = None
    # Set at selection from the transcript (D-033); never in candidates.json.
    speech: float | None = None


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    peak_t: float = Field(ge=0)
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    score: float = Field(ge=0, le=1)
    signals: SignalScores
    # "signals": a peak of the combined score; "transcript": a moment the transcript scan
    # named (D-077); "both": a signal peak the scan named too; "coverage": an evenly spread
    # window for videos without a transcript scan, so the LLM can judge what the signals
    # missed (D-035).
    source: Literal["signals", "transcript", "both", "coverage"] = "signals"
    # The scan's note on the moment ("funny: he misses the jump twice"), when it named it.
    found: str | None = None
    # Mean share of each screen type in the window (D-040), e.g. {"gameplay": 0.8, ...}.
    screen: dict[str, float] | None = None
    # Chat-led window (D-042): chat is the strongest signal at the peak. `reaction_t` is when
    # chat reacts (peak + delay); `cause_t` the likely cause found before it, if any.
    reaction_t: float | None = None
    cause_t: float | None = None


class CandidatesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1, 2] = CANDIDATES_VERSION
    items: list[Candidate]


@dataclass(frozen=True)
class Found:
    """A moment found outside the signals (the transcript scan, D-077)."""

    start: float
    end: float
    score: float
    note: str = ""


def candidate_count(duration_s: float) -> int:
    """Signal peaks for a video this long: one per `CANDIDATE_EVERY_S`, within the bounds
    (D-076: a 3-hour stream had 12, so the LLM saw 12 minutes of it)."""
    wanted = round(duration_s / CANDIDATE_EVERY_S)
    return max(CANDIDATE_COUNT_MIN, min(CANDIDATE_COUNT_MAX, wanted))


def cause_onset(score: FloatArray, peak: int) -> int:
    """The likely start of what led to a peak (D-078): the earliest second in the
    `CAUSE_LOOKBACK_S` before it that scores at least `CAUSE_LEVEL` x the peak. Not only a
    continuous rise: on the owner's GTA stream the shot (talk and sound at 1:17:45) came 37 s
    before the louder peak of the reaction, with a quiet gap between them."""
    floor = score[peak] * CAUSE_LEVEL
    low = max(0, peak - CAUSE_LOOKBACK_S)
    strong = np.flatnonzero(score[low:peak] >= floor)
    return low + int(strong[0]) if len(strong) else peak


def scene_limits(dull: FloatArray, peak: int, low: int, high: int) -> tuple[int, int]:
    """[low, high) narrowed to the gameplay around the peak (D-078): a window never reaches
    back past a menu, loading or waiting screen before the peak, or past one after it."""
    start, end = low, high
    for t in range(peak - 1, low - 1, -1):
        if dull[t] >= SCENE_DULL_MIN:
            start = t + 1
            break
    for t in range(peak + 1, min(high, len(dull))):
        if dull[t] >= SCENE_DULL_MIN:
            end = t
            break
    return start, end


def _overlap_share(a: tuple[float, float], b: tuple[float, float]) -> float:
    shorter = min(a[1] - a[0], b[1] - b[0])
    if shorter <= 0:
        return 0.0
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0])) / shorter


def find_candidates(
    signals: Mapping[str, SignalFile],
    duration_s: float,
    weights: Mapping[str, float] = SIGNAL_WEIGHTS,
    exclude: Sequence[tuple[float, float]] = (),
    screen: ScreenFile | None = None,
    chat_lag: int = CHAT_LAG_S,
    found: Sequence[Found] = (),
) -> list[Candidate]:
    """The windows worth a closer look, best first.

    Signal peaks: each signal is smoothed; sound, motion, loudness and chat count how far
    they rise above the minute before as well as their level (D-076); each is scaled 0-1 by
    percentile, combined with `weights` (missing signals dropped and the rest renormalized)
    and multiplied by the agreement factor (D-033). Chat is left out near the stream's start
    and end (D-035). `candidate_count` peaks, at least `CANDIDATE_MIN_DISTANCE_S` apart,
    never in the lead-in or outro nor inside an `exclude` range (clips already made, D-034).
    With `screen` (D-040), menus, lobbies, loading and black screens lose most of their score.

    Windows (D-078): from the start of the run-up to the peak (`cause_onset`, less
    `CAUSE_LEAD_S`), at least `CANDIDATE_BEFORE_S` before it, to `CANDIDATE_AFTER_S` after
    it, inside the scene around the peak (no menu or loading screen inside). A peak where
    chat leads (D-042) gets a window that looks back from the reaction: see `chat_window`.

    `found` moments (the transcript scan, D-077) join as candidates; one that overlaps a
    signal window by `MERGE_OVERLAP_SHARE` merges into it. Coverage windows (D-035) are
    only added when nothing else looked beyond the signals (no transcript, no scan).
    """
    length = min(len(signal.values) for signal in signals.values())
    smoothed = {
        name: moving_average(np.asarray(signal.values[:length]), SMOOTH_WINDOW_S)
        for name, signal in signals.items()
    }
    shaped = {
        name: with_contrast(values, CONTRAST_WINDOW_S, CONTRAST_MIX)
        if name in CONTRAST_SIGNALS
        else values
        for name, values in smoothed.items()
    }
    normalized: dict[str, FloatArray] = {name: normalize(v) for name, v in shaped.items()}
    seconds = np.arange(length)
    score, tiebreak, chat_on = _scores(normalized, shaped, weights, seconds, duration_s)
    dull = dull_series(screen, length) if screen is not None else np.zeros(length)
    factor = screen_factor(dull)
    score = score * factor
    tiebreak = tiebreak * factor
    first, last = edge_limits(
        duration_s, CANDIDATE_EDGE_LEAD_SHARE, CANDIDATE_EDGE_LEAD_MAX_S,
        CANDIDATE_EDGE_TAIL_SHARE, CANDIDATE_EDGE_TAIL_MAX_S,
    )  # fmt: skip
    usable = (seconds >= first) & (seconds < last)
    for low, high in exclude:
        usable &= (seconds < low) | (seconds > high)
    score = np.where(usable, score, 0.0)
    # Coverage windows only where the screen is not a menu or a waiting screen.
    covered = usable & (factor >= 1.0)

    def shares(start: float, end: float) -> dict[str, float] | None:
        return window_shares(screen, start, end) or None if screen is not None else None

    def at(peak: int) -> SignalScores:
        return SignalScores(
            **{
                name: round(float(values[peak]), SCORE_DECIMALS)
                for name, values in normalized.items()
                # Chat near the stream's edges is greetings and goodbyes: not shown (D-035).
                if name != "chat" or chat_on[peak]
            }
        )

    def make(peak: int, source: Literal["signals", "coverage"]) -> Candidate:
        onset = cause_onset(score, peak)
        start = float(min(peak - CANDIDATE_BEFORE_S, onset - CAUSE_LEAD_S))
        end = float(peak + CANDIDATE_AFTER_S)
        reaction: float | None = None
        cause: float | None = None
        if source == "signals" and _chat_leads(normalized, peak, chat_on):
            events = normalized.get("sound", normalized.get("audio"))
            reaction, cause, start, end = chat_window(peak, chat_lag, events)
        low, high = scene_limits(dull, peak, int(max(first, start)), int(min(last, end)))
        start, end = float(low), float(max(high, peak + 1))
        return Candidate(
            peak_t=float(peak),
            start=start,
            end=end,
            score=round(float(score[peak]), SCORE_DECIMALS),
            signals=at(peak),
            source=source,
            screen=shares(start, end),
            reaction_t=reaction,
            cause_t=cause,
        )

    peaks = pick_peaks(score, candidate_count(duration_s), CANDIDATE_MIN_DISTANCE_S, tiebreak)
    items = [make(peak, "signals") for peak in peaks]
    for moment in found:
        _add_found(items, moment, score, first, last, exclude, at, shares)
    if "talk" not in signals and not found:
        wanted = COVERAGE_SHORT_MAX if duration_s <= FULL_TRANSCRIBE_MAX_S else COVERAGE_LONG_COUNT
        for spot in coverage_spots(covered, peaks, wanted, CANDIDATE_MIN_DISTANCE_S):
            items.append(make(spot, "coverage"))
    return sorted(items, key=lambda c: (c.source == "coverage", -c.score))


def _add_found(
    items: list[Candidate],
    moment: Found,
    score: FloatArray,
    first: float,
    last: float,
    exclude: Sequence[tuple[float, float]],
    at: Callable[[int], SignalScores],
    shares: Callable[[float, float], dict[str, float] | None],
) -> None:
    """Merge a found moment into the signal window it overlaps, or add it as its own."""
    start, end = max(first, moment.start), min(last, moment.end)
    if end - start < 1.0 or any(start < high and end > low for low, high in exclude):
        return
    note = moment.note or None
    for index, item in enumerate(items):
        if _overlap_share((item.start, item.end), (start, end)) >= MERGE_OVERLAP_SHARE:
            low, high = min(item.start, start), max(item.end, end)
            if high - low > CANDIDATE_MAX_WINDOW_S:
                low, high = start, end
            items[index] = item.model_copy(
                update={
                    "start": low, "end": high, "source": "both", "found": note,
                    "score": round(max(item.score, moment.score), SCORE_DECIMALS),
                    "screen": shares(low, high),
                }
            )  # fmt: skip
            return
    inside = score[int(start) : max(int(start) + 1, int(end))]
    peak = int(start) + int(np.argmax(inside)) if len(inside) else int(start)
    items.append(
        Candidate(
            peak_t=float(peak),
            start=start,
            end=end,
            score=round(min(1.0, moment.score), SCORE_DECIMALS),
            signals=at(peak),
            source="transcript",
            screen=shares(start, end),
            found=note,
        )
    )


def _chat_leads(
    normalized: Mapping[str, FloatArray], peak: int, chat_on: npt.NDArray[np.bool_]
) -> bool:
    chat = normalized.get("chat")
    if chat is None or not chat_on[peak] or chat[peak] <= 0:
        return False
    return all(chat[peak] >= values[peak] for name, values in normalized.items() if name != "chat")


def chat_window(
    peak: int, lag: int, events: FloatArray | None
) -> tuple[float, float | None, float, float]:
    """(reaction_t, cause_t, start, end) for a chat-led peak (D-042). Chat reacts at
    peak + lag; the cause is the strongest event (sound, else loudness) in the
    CHAT_LOOKBACK_S before the reaction, when it reaches CHAT_CAUSE_MIN. The window starts
    CHAT_LEAD_S before the cause (CHAT_FALLBACK_BEFORE_S before the peak without one) and ends
    CHAT_TAIL_S after the reaction, at most CLIP_EXTENDED_MAX_S long."""
    reaction = float(peak + lag)
    cause: float | None = None
    if events is not None:
        low = max(0, int(reaction) - CHAT_LOOKBACK_S)
        high = min(len(events), int(reaction) - 1)
        if high > low:
            best = low + int(np.argmax(events[low:high]))
            if events[best] >= CHAT_CAUSE_MIN:
                cause = float(best)
    start = (cause - CHAT_LEAD_S) if cause is not None else float(peak - CHAT_FALLBACK_BEFORE_S)
    end = reaction + CHAT_TAIL_S
    start = max(start, end - CLIP_EXTENDED_MAX_S)
    return reaction, cause, max(0.0, start), end


def _scores(
    normalized: Mapping[str, FloatArray],
    smoothed: Mapping[str, FloatArray],
    weights: Mapping[str, float],
    seconds: npt.NDArray[np.int_],
    duration_s: float,
) -> tuple[FloatArray, FloatArray, npt.NDArray[np.bool_]]:
    """Combined score and tiebreak per second, times the agreement factor (D-033). Near the
    stream's edges chat is left out and the other signals carry the score (D-035). Also
    returns where chat counts."""

    def scored(names: Sequence[str]) -> tuple[FloatArray, FloatArray]:
        part = {name: normalized[name] for name in names}
        agree = agreement(part)
        raw = {name: positive_z(smoothed[name]) for name in names}
        return combine(part, weights) * agree, combine(raw, weights) * agree

    names = list(normalized)
    score, tiebreak = scored(names)
    chat_from, chat_to = edge_limits(
        duration_s, CHAT_EDGE_LEAD_SHARE, CHAT_EDGE_LEAD_MAX_S,
        CHAT_EDGE_TAIL_SHARE, CHAT_EDGE_TAIL_MAX_S,
    )  # fmt: skip
    chat_on = (seconds >= chat_from) & (seconds < chat_to)
    others = [name for name in names if name != "chat"]
    if "chat" in normalized and any(weights.get(name, 0.0) > 0 for name in others):
        edge_score, edge_tiebreak = scored(others)
        score = np.where(chat_on, score, edge_score)
        tiebreak = np.where(chat_on, tiebreak, edge_tiebreak)
    else:
        chat_on = np.ones(len(seconds), dtype=bool)
    return score, tiebreak, chat_on


def coverage_spots(
    usable: npt.NDArray[np.bool_], peaks: Sequence[int], count: int, min_distance: int
) -> list[int]:
    """Up to `count` seconds spread evenly over the usable part of the video, each at least
    `min_distance` from the signal peaks and from each other (D-035)."""
    allowed = np.flatnonzero(usable)
    if count <= 0 or len(allowed) == 0:
        return []
    chosen: list[int] = []
    taken = list(peaks)
    # Twice as many evenly spaced tries as wanted; the ones too close to a peak are skipped.
    for spot in np.linspace(allowed[0], allowed[-1], num=count * 2 + 2)[1:-1]:
        position = int(allowed[np.abs(allowed - spot).argmin()])
        if all(abs(position - other) >= min_distance for other in taken):
            chosen.append(position)
            taken.append(position)
    if len(chosen) <= count:
        return chosen
    # Keep an even spread when more fit than wanted.
    keep = np.linspace(0, len(chosen) - 1, num=count).round().astype(int)
    return [chosen[i] for i in keep]


def load_cached(video_dir: Path) -> CandidatesFile | None:
    path = video_dir / CANDIDATES_FILE_NAME
    if not path.is_file():
        return None
    try:
        saved = CandidatesFile.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError):
        return None
    return saved if saved.version == CANDIDATES_VERSION else None


def run_candidates(
    video_dir: Path,
    signals: Mapping[str, SignalFile],
    duration_s: float,
    screen: ScreenFile | None = None,
    chat_lag: int = CHAT_LAG_S,
    found: Sequence[Found] = (),
) -> CandidatesFile:
    """Write `candidates.json` (skipped when a valid copy exists)."""
    cached = load_cached(video_dir)
    if cached is not None:
        return cached
    result = CandidatesFile(
        items=find_candidates(signals, duration_s, screen=screen, chat_lag=chat_lag, found=found)
    )
    write_json_atomic(video_dir / CANDIDATES_FILE_NAME, result)
    return result
