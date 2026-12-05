"""Replay candidate finding on a video that was already processed, from its saved files.

Usage (from `backend/`):
    python -m app.cli.replay_candidates <video folder> [--moments FILE]

The folder is a video's download folder (`DATA_DIR/downloads/<video id>`) with `info.json`
and the saved `signals/` (and `chat.json` when the video has a chat replay). The saved
`transcript.json` adds the talk signal, and a saved `transcript_scan.json` for that
transcript adds the scan's moments (D-076, D-077). Nothing is downloaded, transcribed or
sent to an LLM, and nothing in the folder is changed: the candidates are printed, not saved.

`--moments` is a text file with one moment per line, its time first (`1:18:00`, `78:00` or
`4680`) and anything after it a label. The replay prints which moments a candidate window
covers and the share covered (recall), so a change to candidate finding can be measured.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from app.cli.console import safe_console
from app.config import load_config
from app.jobs.video_pipeline import chat_lag
from app.pipeline.candidates import Candidate, Found, find_candidates
from app.pipeline.chat import load_cached as load_chat
from app.pipeline.download import load_cached as load_download
from app.pipeline.highlight_signals import detection_signals
from app.pipeline.screen import load_screen
from app.pipeline.signals import SignalFile, load_signal
from app.pipeline.sound import load_events
from app.pipeline.transcribe import load_cached as load_transcript
from app.pipeline.transcript_clean import readable
from app.pipeline.transcript_scan import saved_moments

SIGNAL_NAMES = ("audio", "motion", "sound", "chat")


@dataclass(frozen=True)
class Moment:
    t: float
    label: str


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
        ValueError: a line does not start with a time.
    """
    moments = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        head, _, label = line.partition(" ")
        moments.append(Moment(parse_time(head), label.strip()))
    return moments


def covering(moment: Moment, windows: Sequence[tuple[float, float]]) -> int | None:
    """Index of the first window that holds the moment, else None."""
    for index, (start, end) in enumerate(windows):
        if start <= moment.t <= end:
            return index
    return None


def recall(moments: Sequence[Moment], windows: Sequence[tuple[float, float]]) -> float:
    """Share of the moments that some window holds (1.0 when there are no moments)."""
    if not moments:
        return 1.0
    return sum(covering(m, windows) is not None for m in moments) / len(moments)


def _print_candidates(items: Sequence[Candidate]) -> None:
    for number, item in enumerate(items, start=1):
        parts = " ".join(
            f"{name}={value:.2f}"
            for name, value in item.signals.model_dump().items()
            if value is not None
        )
        print(
            f"  {number:2d}. {item.source:<10} peak {clock(item.peak_t)}  "
            f"{clock(item.start)}-{clock(item.end)}  score {item.score:.3f}  ({parts})"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--moments", type=Path)
    args = parser.parse_args(argv)
    safe_console()
    folder: Path = args.folder
    config = load_config()
    info = load_download(folder, config.ffmpeg_path)
    if info is None:
        print("ERROR: no valid source.mp4 + info.json in this folder", file=sys.stderr)
        return 1
    duration = info.probed_duration_s
    signals: dict[str, SignalFile] = {}
    for name in SIGNAL_NAMES:
        signal = load_signal(folder, name, duration)
        if signal is not None:
            signals[name] = signal
    if "audio" not in signals or "motion" not in signals:
        print("ERROR: the folder has no saved audio and motion signals", file=sys.stderr)
        return 1
    chat = load_chat(folder)
    lag = chat_lag(chat.items, signals, duration) if chat is not None else None
    screen = load_screen(folder, duration)
    heard = readable(load_transcript(folder))
    found = (
        [Found(m.start, m.end, m.score, m.kind) for m in saved_moments(folder, heard)]
        if heard is not None
        else []
    )
    signals = detection_signals(signals, duration, load_events(folder, duration), heard)
    print(f"video: {info.video.title} ({clock(duration)}), signals: {', '.join(signals)}")
    print(f"transcript scan moments: {len(found)}")
    items = (
        find_candidates(signals, duration, screen=screen, chat_lag=lag, found=found)
        if lag is not None
        else find_candidates(signals, duration, screen=screen, found=found)
    )
    print(f"candidates: {len(items)}")
    _print_candidates(items)
    if args.moments is not None:
        moments = parse_moments(args.moments.read_text(encoding="utf-8"))
        windows = [(c.start, c.end) for c in items]
        for moment in moments:
            hit = covering(moment, windows)
            where = f"candidate {hit + 1}" if hit is not None else "MISSED"
            print(f"  moment {clock(moment.t)} {moment.label}: {where}")
        print(f"recall: {recall(moments, windows):.0%} of {len(moments)} moments")
    return 0


if __name__ == "__main__":
    sys.exit(main())
