"""Pure scoring math for candidates (docs/04 stage 6): smoothing, robust normalization,
weighted sum, and peak picking. No I/O here so it is easy to test."""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
import numpy.typing as npt

from app.config import AGREEMENT_FLOOR, AGREEMENT_LEVEL, MAD_TO_SIGMA, NORMALIZE_TOP_PERCENTILE

FloatArray = npt.NDArray[np.float64]


def fit_length(values: FloatArray, length: int) -> FloatArray:
    """Pad with the last value (or zeros) or cut `values` to exactly `length` items."""
    if len(values) >= length:
        return values[:length].astype(np.float64)
    fill = float(values[-1]) if len(values) else 0.0
    return np.concatenate([values.astype(np.float64), np.full(length - len(values), fill)])


def moving_average(values: FloatArray, window: int) -> FloatArray:
    """Centered moving average over `window` samples; edges average what exists."""
    if window <= 1 or len(values) == 0:
        return values.astype(np.float64)
    kernel = np.ones(window)
    sums = np.convolve(values, kernel, mode="same")
    counts = np.convolve(np.ones(len(values)), kernel, mode="same")
    return np.asarray(sums / counts, dtype=np.float64)


def robust_z(values: FloatArray) -> FloatArray:
    """(x - median) / (1.4826 * MAD). Falls back to the mean absolute deviation when the MAD is
    0 (a mostly constant signal with a few spikes); a fully constant signal gives zeros."""
    if len(values) == 0:
        return values.astype(np.float64)
    median = float(np.median(values))
    deviation = np.abs(values - median)
    scale = MAD_TO_SIGMA * float(np.median(deviation))
    if scale <= 0:
        scale = float(np.mean(deviation))
    if scale <= 0:
        return np.zeros(len(values))
    return np.asarray((values - median) / scale, dtype=np.float64)


def positive_z(values: FloatArray) -> FloatArray:
    """Robust z-score with negatives set to 0 but no upper clip (used to break ties)."""
    return np.maximum(robust_z(values), 0.0)


def normalize(values: FloatArray) -> FloatArray:
    """0 at the median, 1 at the `NORMALIZE_TOP_PERCENTILE` percentile and above (D-076).

    Replaces the clipped robust z-score: a signal that is 0 most of the time (sound events,
    chat in a quiet stream) has a median absolute deviation of 0, so its z-score jumped to
    the clip at any event and hundreds of seconds tied at 1.0; while loudness and motion
    never reached it. With a percentile only the top stretch of each signal is 1."""
    if len(values) == 0:
        return values.astype(np.float64)
    base = float(np.median(values))
    top = float(np.percentile(values, NORMALIZE_TOP_PERCENTILE))
    if top <= base:
        top = float(np.max(values))
    if top <= base:
        return np.zeros(len(values))
    return np.asarray(np.clip((values - base) / (top - base), 0.0, 1.0), dtype=np.float64)


def trailing_mean(values: FloatArray, window: int) -> FloatArray:
    """Mean of the `window` samples before each one (fewer at the start, 0 for the first)."""
    sums = np.concatenate([[0.0], np.cumsum(values, dtype=np.float64)])
    index = np.arange(len(values))
    low = np.maximum(0, index - window)
    counts = index - low
    totals = sums[index] - sums[low]
    return np.asarray(np.where(counts > 0, totals / np.maximum(counts, 1), 0.0), dtype=np.float64)


def with_contrast(values: FloatArray, window: int, mix: float) -> FloatArray:
    """`mix` parts of how far each second rises above the `window` seconds before it, plus
    the rest of its level (D-076): the start of a fight after quiet scores above its 40th
    minute of gunfire."""
    rise = np.maximum(0.0, values - trailing_mean(values, window))
    return np.asarray(mix * rise + (1.0 - mix) * values, dtype=np.float64)


def combine(signals: Mapping[str, FloatArray], weights: Mapping[str, float]) -> FloatArray:
    """Weighted sum of normalized signals; weights of missing signals are dropped and the rest
    renormalized to sum to 1 (docs/04 step 3).

    Raises:
        ValueError: no signal has a positive weight, or lengths differ.
    """
    present = {name: weights.get(name, 0.0) for name in signals if weights.get(name, 0.0) > 0}
    total = sum(present.values())
    if total <= 0:
        raise ValueError("no signal with a positive weight")
    lengths = {len(signals[name]) for name in present}
    if len(lengths) != 1:
        raise ValueError("signals have different lengths")
    result = np.zeros(lengths.pop())
    for name, weight in present.items():
        result += signals[name] * (weight / total)
    return result


def agreement(signals: Mapping[str, FloatArray]) -> FloatArray:
    """Per-second factor from the second-strongest normalized signal (D-033): 1 at
    `AGREEMENT_LEVEL` or above, falling linearly to `AGREEMENT_FLOOR` at 0. With fewer than
    two signals nothing can agree, so the factor is 1."""
    arrays = list(signals.values())
    if len(arrays) < 2:
        return np.ones(len(arrays[0]) if arrays else 0)
    second = np.sort(np.vstack(arrays), axis=0)[-2]
    factor = AGREEMENT_FLOOR + (1.0 - AGREEMENT_FLOOR) * np.minimum(1.0, second / AGREEMENT_LEVEL)
    return np.asarray(factor, dtype=np.float64)


def edge_limits(duration_s: float, lead_share: float, lead_max: float, tail_share: float,
                tail_max: float) -> tuple[float, float]:  # fmt: skip
    """(first, last) second a candidate may use: the lead-in and the outro are cut
    proportionally to the duration, each capped."""
    lead = min(lead_max, duration_s * lead_share)
    tail = min(tail_max, duration_s * tail_share)
    return lead, max(lead, duration_s - tail)


def pick_peaks(
    score: FloatArray, count: int, min_distance: int, tiebreak: FloatArray | None = None
) -> list[int]:
    """Indices of the highest local maxima at least `min_distance` apart, best first.

    Greedy: take the best remaining second, then exclude everything closer than
    `min_distance`. Equal scores (a plateau where the clipped z-score saturates) are ordered
    by `tiebreak`, so the pick lands on the real maximum instead of the plateau's first
    second. Seconds with a score of 0 are never picked.
    """
    secondary = np.zeros(len(score)) if tiebreak is None else tiebreak
    # np.lexsort sorts by the last key first.
    order = np.lexsort((-secondary, -score))
    picked: list[int] = []
    for index in order:
        position = int(index)
        if score[position] <= 0 or len(picked) >= count:
            break
        if all(abs(position - other) >= min_distance for other in picked):
            picked.append(position)
    return picked
