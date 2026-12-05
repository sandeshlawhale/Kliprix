from app.pipeline.transcribe import Segment, TranscriptFile, Word
from app.pipeline.transcript_clean import drop_loops, readable, unsure


def _segment(start: float, text: str, **numbers: float) -> Segment:
    words = [Word(text=w, start=start, end=start + 0.5) for w in text.split()]
    return Segment(start=start, end=start + 1.0, text=text, words=words, **numbers)


def test_unsure_segments_are_found_by_whispers_numbers() -> None:
    assert unsure(_segment(0, "garbled", avg_logprob=-1.4))
    assert unsure(_segment(0, "loop", avg_logprob=-0.2, compression_ratio=3.1))
    assert unsure(_segment(0, "noise", avg_logprob=-0.8, no_speech_prob=0.9))
    assert not unsure(_segment(0, "bhai dekho", avg_logprob=-0.3, compression_ratio=1.2))
    # No numbers (Parakeet, older files): kept.
    assert not unsure(_segment(0, "hello"))


def test_a_looping_line_is_kept_twice() -> None:
    segments = [_segment(float(t), "I'm stuck.") for t in range(10, 17)]
    kept = drop_loops([_segment(5, "Bhai, bhai."), *segments, _segment(18, "Sorry guys")])
    assert [s.text for s in kept] == ["Bhai, bhai.", "I'm stuck.", "I'm stuck.", "Sorry guys"]


def test_the_same_line_much_later_is_kept() -> None:
    kept = drop_loops([_segment(0, "nice"), _segment(2, "nice"), _segment(3, "nice"),
                       _segment(60, "nice")])  # fmt: skip
    assert [s.start for s in kept] == [0, 2, 60]


def test_readable_keeps_spans_and_drops_bad_lines() -> None:
    transcript = TranscriptFile(
        language="hi", spans=[(0.0, 100.0)],
        segments=[_segment(1, "real line", avg_logprob=-0.2), _segment(5, "x", avg_logprob=-2.0)],
    )  # fmt: skip
    clean = readable(transcript)
    assert clean is not None
    assert clean.spans == [(0.0, 100.0)]
    assert [s.text for s in clean.segments] == ["real line"]
    assert readable(None) is None
