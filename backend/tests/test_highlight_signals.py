import pytest

from app.pipeline.highlight_signals import detection_signals, plain, talk_series
from app.pipeline.signals import SignalFile
from app.pipeline.sound import SoundEvents
from app.pipeline.transcribe import Segment, TranscriptFile, Word


def _words(*items: tuple[float, str]) -> list[Word]:
    return [Word(text=text, start=t, end=t + 0.3) for t, text in items]


def test_plain_unstretches_and_strips() -> None:
    assert plain("Nooooo!") == "no"
    assert plain("Ohhh,") == "oh"
    assert plain("Arre") == "arre"


def test_exclamations_and_bursts_count_where_they_are_said() -> None:
    words = _words((2.0, "Oh"), (2.5, "shit!"), (10.0, "bhai"), (10.5, "bhai"), (11.0, "bhai"))
    values = talk_series(words, 20)
    # "Oh" and "shit!" (with the bang bonus) at second 2; the third "bhai" in 3 s is a burst.
    assert values[2] > 2.0
    assert values[11] >= 1.0
    assert values[5] == 0.0


def test_talking_faster_than_before_counts() -> None:
    calm = [(float(t), "word") for t in range(0, 60, 4)]
    fast = [(60.0 + i * 0.2, f"w{i}") for i in range(5)]
    values = talk_series(_words(*calm, *fast), 70)
    assert values[61] > 0.3
    assert values[40] < 0.1


def test_detection_signals_rebuild_sound_and_add_talk() -> None:
    saved = {"audio": SignalFile(values=[0.0] * 10), "sound": SignalFile(values=[9.0] * 10)}
    events = SoundEvents(window_s=2, windows=[{"gunfire": 1.0}, {"laughter": 1.0}] + [{}] * 3)
    segment = Segment(start=1, end=2, text="arre", words=_words((1.0, "arre")))
    transcript = TranscriptFile(language="hi", spans=[(0.0, 10.0)], segments=[segment])
    signals = detection_signals(saved, 10.0, events, transcript)
    sound = signals["sound"].values
    # Laughter (the streamer) outweighs gunfire (the game).
    assert sound[2] > sound[0] > 0
    assert signals["talk"].values[1] == pytest.approx(1.0, abs=0.2)
    assert set(detection_signals(saved, 10.0, None, None)) == {"audio", "sound"}
