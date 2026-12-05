"""D-076..D-078: more peaks on long videos, cause-first windows, scenes, scan moments."""

import numpy as np

from app.pipeline.candidates import (
    Found,
    candidate_count,
    cause_onset,
    find_candidates,
    scene_limits,
)
from app.pipeline.scoring import normalize, trailing_mean, with_contrast
from app.pipeline.signals import SignalFile


def test_long_videos_get_more_peaks() -> None:
    assert candidate_count(600) == 12
    assert candidate_count(3 * 3600) == 36
    assert candidate_count(10 * 3600) == 40


def test_the_cause_can_come_before_a_quiet_gap() -> None:
    score = np.zeros(200)
    score[100:112] = 0.4  # the shot
    score[140] = 0.5  # the louder reaction 40 s later
    assert cause_onset(score, 140) == 100
    # Nothing strong before: the window starts from the peak itself.
    assert cause_onset(np.eye(1, 200, 150).ravel(), 150) == 150


def test_a_menu_ends_the_scene() -> None:
    dull = np.zeros(100)
    dull[20:30] = 1.0  # loading screen before
    dull[70] = 1.0  # menu after
    assert scene_limits(dull, 50, 10, 90) == (30, 70)
    assert scene_limits(np.zeros(100), 50, 10, 90) == (10, 90)


def test_a_signal_that_is_mostly_zero_is_not_flattened_to_one() -> None:
    values = np.zeros(1000)
    values[100:160] = 0.3  # common gunfire
    values[500:510] = 1.0  # one big moment (1% of the video)
    scaled = normalize(values)
    assert scaled[501] == 1.0
    assert scaled[120] < 0.5


def test_a_rise_counts_more_than_a_long_level() -> None:
    values = np.concatenate([np.zeros(60), np.ones(240)])
    shaped = with_contrast(values, 60, 0.5)
    assert shaped[61] > shaped[250]
    assert trailing_mean(np.array([2.0, 4.0, 6.0]), 2).tolist() == [0.0, 2.0, 3.0]


def test_scan_moments_merge_or_join() -> None:
    duration = 3600
    audio = np.zeros(duration)
    audio[1800:1810] = 50.0
    motion = np.zeros(duration)
    motion[1802:1806] = 5.0
    signals = {"audio": SignalFile(values=audio.tolist()),
               "motion": SignalFile(values=motion.tolist())}  # fmt: skip
    found = [Found(1790, 1840, 0.9, "funny: x"), Found(2500, 2550, 0.7, "story: y")]
    items = find_candidates(signals, float(duration), found=found)
    both = [c for c in items if c.source == "both"]
    alone = [c for c in items if c.source == "transcript"]
    assert len(both) == 1 and both[0].found == "funny: x" and both[0].start <= 1790
    assert len(alone) == 1 and (alone[0].start, alone[0].end) == (2500, 2550)
    # With a scan, no coverage windows.
    assert not [c for c in items if c.source == "coverage"]
