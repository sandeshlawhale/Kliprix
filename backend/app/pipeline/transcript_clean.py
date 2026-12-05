"""The transcript the clip finder reads (D-075): Whisper's made-up and looping lines removed.

On long game streams Whisper writes lines nobody said: text over game noise it is unsure
of (low confidence), text that repeats itself inside a window (high compression ratio), and
the same line again and again ("I'm stuck" seven times in a row). The LLM took these as
real speech. Captions keep reading the full transcript: only clip finding (speech signals,
the transcript scan, selection, review and the context engine) reads this one.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from app.config import (
    CLEAN_MAX_COMPRESSION,
    CLEAN_MIN_LOGPROB,
    CLEAN_NO_SPEECH_LOGPROB,
    CLEAN_NO_SPEECH_PROB,
    CLEAN_REPEAT_GAP_S,
    CLEAN_REPEAT_KEEP,
)
from app.pipeline.transcribe import Segment, TranscriptFile

_NOT_WORD = re.compile(r"[^\w\s]")


def _key(text: str) -> str:
    return " ".join(_NOT_WORD.sub(" ", text.lower()).split())


def unsure(segment: Segment) -> bool:
    """True when Whisper's own numbers say the segment is probably made up. Segments without
    numbers (Parakeet, older files) are kept."""
    if segment.avg_logprob is not None and segment.avg_logprob < CLEAN_MIN_LOGPROB:
        return True
    if segment.compression_ratio is not None and segment.compression_ratio > CLEAN_MAX_COMPRESSION:
        return True
    return (
        segment.no_speech_prob is not None
        and segment.avg_logprob is not None
        and segment.no_speech_prob > CLEAN_NO_SPEECH_PROB
        and segment.avg_logprob < CLEAN_NO_SPEECH_LOGPROB
    )


def drop_loops(segments: Sequence[Segment]) -> list[Segment]:
    """Keep at most `CLEAN_REPEAT_KEEP` segments in a row with the same text when each follows
    the last within `CLEAN_REPEAT_GAP_S` (a person says "bhai, bhai"; Whisper says it 7 times)."""
    kept: list[Segment] = []
    run = 0
    for segment in segments:
        key = _key(segment.text)
        if kept and key and key == _key(kept[-1].text):
            if segment.start - kept[-1].end <= CLEAN_REPEAT_GAP_S:
                run += 1
                if run >= CLEAN_REPEAT_KEEP:
                    continue
            else:
                run = 0
        else:
            run = 0
        kept.append(segment)
    return kept


def readable(transcript: TranscriptFile | None) -> TranscriptFile | None:
    """The transcript without unsure segments and loops; spans stay (a removed line is
    "nothing usable said", not "not transcribed")."""
    if transcript is None:
        return None
    segments = drop_loops([s for s in transcript.segments if s.text.strip() and not unsure(s)])
    return transcript.model_copy(update={"segments": segments})
