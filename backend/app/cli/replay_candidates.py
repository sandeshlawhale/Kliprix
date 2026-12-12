"""Replay candidate finding on a video that was already processed, from its saved files.

Usage (from `backend/`):
    python -m app.cli.replay_candidates <video folder> [--moments FILE]

The folder is a video's download folder (`DATA_DIR/downloads/<video id>`) with `info.json`
and the saved `signals/` (and `chat.json` when the video has a chat replay). The saved
`transcript.json` adds the talk signal, and a saved `transcript_scan.json` for that
transcript adds the scan's moments (D-076, D-077). Nothing is downloaded, transcribed or
sent to an LLM, and nothing in the folder is changed: the candidates are printed, not saved.

`--moments` is a moments file (D-082, see `app.cli.moments`): one moment per line, a time
(`1:18:00`, `78:00` or `4680`) or a range (`1:17:20-1:18:10`), then a label. The replay
prints which moments a candidate window covers and the share covered (recall), so a change
to candidate finding can be measured. `app.cli.check_moments` follows them further.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from app.cli.console import safe_console
from app.cli.moments import clock, covering, parse_moments, recall
from app.config import load_config
from app.jobs.video_pipeline import chat_lag
from app.pipeline.candidates import Candidate, Found, find_candidates
from app.pipeline.chat import load_cached as load_chat
from app.pipeline.download import SourceInfo
from app.pipeline.download import load_cached as load_download
from app.pipeline.highlight_signals import detection_signals
from app.pipeline.screen import load_screen
from app.pipeline.signals import SignalFile, load_signal
from app.pipeline.sound import load_events
from app.pipeline.transcribe import load_cached as load_transcript
from app.pipeline.transcript_clean import readable
from app.pipeline.transcript_scan import saved_moments

SIGNAL_NAMES = ("audio", "motion", "sound", "chat")


class ReplayError(Exception):
    """The folder lacks what the replay needs."""


@dataclass(frozen=True)
class Replay:
    info: SourceInfo
    signals: list[str]
    scan_moments: int
    candidates: list[Candidate]


def replay(folder: Path, ffmpeg_path: str | None) -> Replay:
    """Candidate finding run again on the folder's saved files.

    Raises:
        ReplayError: no valid download, or no saved audio and motion signals.
    """
    info = load_download(folder, ffmpeg_path)
    if info is None:
        raise ReplayError("no valid source.mp4 + info.json in this folder")
    duration = info.probed_duration_s
    signals: dict[str, SignalFile] = {}
    for name in SIGNAL_NAMES:
        signal = load_signal(folder, name, duration)
        if signal is not None:
            signals[name] = signal
    if "audio" not in signals or "motion" not in signals:
        raise ReplayError("the folder has no saved audio and motion signals")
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
    items = (
        find_candidates(signals, duration, screen=screen, chat_lag=lag, found=found)
        if lag is not None
        else find_candidates(signals, duration, screen=screen, found=found)
    )
    return Replay(info, list(signals), len(found), items)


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
    try:
        result = replay(args.folder, load_config().ffmpeg_path)
    except ReplayError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    info, items = result.info, result.candidates
    print(
        f"video: {info.video.title} ({clock(info.probed_duration_s)}), "
        f"signals: {', '.join(result.signals)}"
    )
    print(f"transcript scan moments: {result.scan_moments}")
    print(f"candidates: {len(items)}")
    _print_candidates(items)
    if args.moments is not None:
        moments = parse_moments(args.moments.read_text(encoding="utf-8"))
        windows = [(c.start, c.end) for c in items]
        for moment in moments:
            hit = covering(moment, windows)
            where = f"candidate {hit + 1}" if hit is not None else "MISSED"
            print(f"  moment {clock(moment.start)} {moment.label}: {where}")
        print(f"recall: {recall(moments, windows):.0%} of {len(moments)} moments")
    return 0


if __name__ == "__main__":
    sys.exit(main())
