"""Known good moments (D-082): the owner's list of the moments a video's clips should catch.

One file per source video, `DATA_DIR/ratings/moments/<platform>-<source id>.txt`, one moment
per line: a time (`1:17:45`, `77:45` or `4665`) or a range (`1:17:20-1:18:10`, what a clip
needs to hold), then an optional label. Empty lines and lines starting with `#` are skipped.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

MOMENTS_DIR = ("ratings", "moments")
# Moments are written to the whole second, clips are cut at fractions: a clip that starts or
# ends within this of the moment's edge still holds it.
HOLD_SLACK_S = 1.0
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")


@dataclass(frozen=True)
class Moment:
    """A known good moment: a point (start == end) or the range a clip needs to hold."""

    start: float
    end: float
    label: str = ""

    @property
    def is_range(self) -> bool:
        return self.end > self.start


@dataclass(frozen=True)
class Window:
    """A stretch of the video one stage produced (a candidate, a draft, a clip) and what that
    stage said about it."""

    start: float
    end: float
    note: str = ""


def clock(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 3600}:{whole % 3600 // 60:02d}:{whole % 60:02d}"


def parse_time(text: str) -> float:
    """Seconds from `h:mm:ss`, `m:ss` or plain seconds.

    Raises:
        ValueError: the text is not a time.
    """
    parts = text.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(p.strip().replace(".", "", 1).isdigit() for p in parts):
        raise ValueError(f"not a time: {text!r}")
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + float(part)
    return seconds


def parse_moments(text: str) -> list[Moment]:
    """One moment per non-empty line that does not start with `#`.

    Raises:
        ValueError: a line does not start with a time or a range, or a range ends before it
            starts.
    """
    moments = []
    # A file saved by Windows PowerShell or older Notepad starts with a byte-order mark.
    for line in text.removeprefix("\ufeff").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        head, _, label = line.partition(" ")
        first, dash, second = head.partition("-")
        start = parse_time(first)
        end = parse_time(second) if dash else start
        if end < start:
            raise ValueError(f"range ends before it starts: {head!r}")
        moments.append(Moment(start, end, label.strip()))
    return moments


def overlaps(moment: Moment, start: float, end: float) -> bool:
    """The window shares a second with the moment (holds it, for a point)."""
    return start <= moment.end and moment.start <= end


def holds(moment: Moment, start: float, end: float) -> bool:
    """The window holds the whole moment (give or take HOLD_SLACK_S at each edge)."""
    return start <= moment.start + HOLD_SLACK_S and moment.end - HOLD_SLACK_S <= end


def hits(moment: Moment, windows: Sequence[Window]) -> list[Window]:
    """The windows that overlap the moment, in their order."""
    return [w for w in windows if overlaps(moment, w.start, w.end)]


def covering(moment: Moment, windows: Sequence[tuple[float, float]]) -> int | None:
    """Index of the first window that overlaps the moment, else None."""
    for index, (start, end) in enumerate(windows):
        if overlaps(moment, start, end):
            return index
    return None


def recall(moments: Sequence[Moment], windows: Sequence[tuple[float, float]]) -> float:
    """Share of the moments that some window overlaps (1.0 when there are no moments)."""
    if not moments:
        return 1.0
    return sum(covering(m, windows) is not None for m in moments) / len(moments)


def moments_path(data_dir: Path, platform: str, source_id: str) -> Path:
    """Where the moments of one source video are kept (outside the video folders, so Clear
    all and a new batch of the same link keep them)."""
    name = _UNSAFE.sub("_", f"{platform}-{source_id}")
    return data_dir.joinpath(*MOMENTS_DIR) / f"{name}.txt"


def file_header(title: str, url: str, duration_s: float) -> str:
    """The comment block a new moments file starts with."""
    return (
        f"# Known good moments for: {title}\n"
        f"# {url}  (length {clock(duration_s)})\n"
        "# One moment per line: a time or the range a clip should hold, then a label.\n"
        "#   1:17:45 bengal tiger shot\n"
        "#   1:17:20-1:18:10 tiger hunt, from the plan to the shot\n"
        "# Lines starting with # are skipped.\n"
    )
