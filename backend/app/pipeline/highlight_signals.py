"""The per-second signals highlight detection scores (D-076), built from the saved stage files.

- `sound`: rebuilt from `sound_events.json` with today's `SOUND_EXCITEMENT` weights (the
  streamer's laughter and shouting above the game's gunfire), so videos analysed with older
  weights need no new model run.
- `talk`: from the transcript clip finding reads: exclamations ("oh shit", "arre", "nooo"),
  the same word said again and again ("bhai bhai bhai"), and talking faster than a moment ago.
  It finds moments the game's sounds do not: a streamer reacting to something quiet.
- the others (`audio`, `motion`, `chat`) as the stages saved them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

import numpy as np

from app.config import (
    SMOOTH_WINDOW_S,
    TALK_BANG_WEIGHT,
    TALK_BURST_MIN,
    TALK_BURST_WINDOW_S,
    TALK_EXCLAIMS,
    TALK_PACE_WEIGHT,
    TALK_PACE_WINDOW_S,
)
from app.pipeline.scoring import moving_average, trailing_mean
from app.pipeline.signals import SignalFile, grid_length
from app.pipeline.sound import SoundEvents, per_second
from app.pipeline.transcribe import TranscriptFile, Word

_LETTERS = re.compile(r"[^\w]")
# Three or more of the same letter in a row: "nooooo" -> "no", "ohhh" -> "oh".
_STRETCHED = re.compile(r"(\w)\1{2,}")


def plain(text: str) -> str:
    """A word as the exclamation list spells it: lower case, no punctuation, no stretching."""
    return _STRETCHED.sub(r"\1", _LETTERS.sub("", text.lower()))


def talk_series(words: Sequence[Word], length: int) -> list[float]:
    """Per second: exclamations (1 each, `TALK_BANG_WEIGHT` more with "!"), words that repeat
    `TALK_BURST_MIN` times within `TALK_BURST_WINDOW_S` (1 each from the third), and
    `TALK_PACE_WEIGHT` x how much faster than the last `TALK_PACE_WINDOW_S` the words come."""
    values = np.zeros(length)
    rate = np.zeros(length)
    recent: list[tuple[float, str]] = []
    for word in words:
        second = int(word.start)
        if not 0 <= second < length:
            continue
        rate[second] += 1.0
        key = plain(word.text)
        if not key:
            continue
        if key in TALK_EXCLAIMS:
            values[second] += 1.0 + (TALK_BANG_WEIGHT if "!" in word.text else 0.0)
        recent = [(t, k) for t, k in recent if word.start - t <= TALK_BURST_WINDOW_S]
        recent.append((word.start, key))
        if sum(1 for _, k in recent if k == key) >= TALK_BURST_MIN:
            values[second] += 1.0
    # The talking rate over a few seconds, so single words in calm talk do not count.
    smooth = moving_average(rate, SMOOTH_WINDOW_S)
    pace = np.maximum(0.0, smooth - trailing_mean(smooth, TALK_PACE_WINDOW_S))
    return [round(float(v), 3) for v in values + TALK_PACE_WEIGHT * pace]


def detection_signals(
    saved: Mapping[str, SignalFile],
    duration_s: float,
    events: SoundEvents | None,
    transcript: TranscriptFile | None,
) -> dict[str, SignalFile]:
    """The signals for highlight detection: the saved ones, `sound` rebuilt from its events,
    and `talk` when there is a transcript with words."""
    length = grid_length(duration_s)
    result = dict(saved)
    if events is not None:
        result["sound"] = SignalFile(values=per_second(events.windows, events.window_s, length))
    words = [w for s in transcript.segments for w in s.words] if transcript is not None else []
    if words:
        result["talk"] = SignalFile(values=talk_series(words, length))
    return result
