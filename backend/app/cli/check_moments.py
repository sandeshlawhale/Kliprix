"""Check which of the moments you know are good each stage catches (D-082).

Usage (from `backend/`, with the app's DATA_DIR):
    python -m app.cli.check_moments list                saved videos and their moments files
    python -m app.cli.check_moments file VIDEO          make (or show) the video's moments file
    python -m app.cli.check_moments check [VIDEO ...]   follow each moment through the stages

VIDEO is a video folder (`DATA_DIR/downloads/<video id>`) or the first characters of its id.
Without VIDEO, `check` takes every saved video that has a moments file with moments in it.

The stages, for each moment:
    finder now      a candidate window when candidate finding runs again on the saved files
                    (no LLM call, free: shows what the current code finds)
    last run        a candidate of the video's last real run (`candidates.json`)
    LLM draft       a clip the LLM named in round 1 (`selection_trace.json`, runs since D-082)
    to the engine   a draft the review kept and the quality bar let through (or kept in
                    reserve for the floor)
    final check     a clip the final check passed (D-083), after any edge move
    in a clip       a clip made by the app (whole moment or only part of it; custom clips
                    made by hand do not count)
Nothing is downloaded, transcribed, sent to an LLM or changed in the video folders.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from app.cli.console import safe_console
from app.cli.moments import (
    Moment,
    Window,
    clock,
    file_header,
    hits,
    holds,
    moments_path,
    parse_moments,
)
from app.cli.replay_candidates import ReplayError, replay
from app.config import load_config
from app.pipeline.candidates import CANDIDATES_FILE_NAME, CandidatesFile
from app.pipeline.clip_picks import load_picks
from app.pipeline.download import INFO_FILE_NAME, SourceInfo
from app.pipeline.selection_trace import SELECTION_TRACE_FILE_NAME, load_trace

STAGES = ("finder now", "last run", "LLM draft", "to the engine", "final check", "in a clip")
# Review notes (select.bar_outcome) of a draft that went on to the context engine.
SENT_ON = ("passed the bar", "used to reach the floor", "kept in reserve for the floor")
CUSTOM_ORIGIN = "custom"
# At most this many windows are named per stage on a moment's line.
SHOWN = 2


@dataclass(frozen=True)
class Stages:
    """Each stage's windows for one video; None when the stage left no record."""

    now: list[Window] | None
    run: list[Window] | None
    drafts: list[Window] | None
    review: list[Window] | None
    clips: list[Window] | None
    # The final check's decisions (D-083); None for runs before it.
    # Why a stage has no record, by stage name.
    missing: dict[str, str]
    checked: list[Window] | None = None


@dataclass(frozen=True)
class StageResult:
    name: str
    # None: the stage left no record for this video.
    caught: bool | None
    text: str
    whole: bool = False


def _span(window: Window) -> str:
    return f"{clock(window.start)}-{clock(window.end)}"


def _named(windows: Sequence[Window]) -> str:
    shown = "; ".join(f"{w.note} ({_span(w)})" for w in windows[:SHOWN])
    more = len(windows) - SHOWN
    return shown + (f"; +{more} more" if more > 0 else "")


def _caught(name: str, moment: Moment, windows: Sequence[Window]) -> StageResult:
    found = hits(moment, windows)
    return StageResult(name, bool(found), _named(found) if found else "missed")


def stage_results(moment: Moment, stages: Stages) -> list[StageResult]:
    """What each stage did with the moment, in pipeline order."""
    results: list[StageResult] = []
    plain = (("finder now", stages.now), ("last run", stages.run), ("LLM draft", stages.drafts))
    for name, windows in plain:
        if windows is None:
            results.append(StageResult(name, None, stages.missing.get(name, "no record")))
        else:
            results.append(_caught(name, moment, windows))
    if stages.review is None:
        results.append(StageResult("to the engine", None, stages.missing.get("to the engine", "")))
    else:
        found = hits(moment, stages.review)
        sent = [w for w in found if any(mark in w.note for mark in SENT_ON)]
        shown = sent or found
        results.append(StageResult("to the engine", bool(sent), _named(shown) if shown else "-"))
    if stages.checked is None:
        results.append(StageResult("final check", None, stages.missing.get("final check", "")))
    else:
        found = hits(moment, stages.checked)
        passed = [w for w in found if ": passed" in w.note]
        shown = passed or found
        results.append(StageResult("final check", bool(passed), _named(shown) if shown else "-"))
    if stages.clips is None:
        results.append(StageResult("in a clip", None, stages.missing.get("in a clip", "")))
    else:
        found = hits(moment, stages.clips)
        whole = [w for w in found if holds(moment, w.start, w.end)]
        if whole:
            text = f"whole moment: {_named(whole)}"
        elif found:
            text = f"only part of it: {_named(found)}"
        else:
            text = "missed"
        results.append(StageResult("in a clip", bool(found), text, whole=bool(whole)))
    return results


def summary(rows: Sequence[list[StageResult]]) -> str:
    """How many moments each stage caught, e.g. "finder now 4/5, ..., in a clip 1/5 (whole 1)"."""
    parts: list[str] = []
    for index, name in enumerate(STAGES):
        known = [row[index] for row in rows if row[index].caught is not None]
        if not known:
            parts.append(f"{name} -")
            continue
        text = f"{name} {sum(r.caught is True for r in known)}/{len(known)}"
        if name == "in a clip":
            text += f" (whole {sum(r.whole for r in known)})"
        parts.append(text)
    return ", ".join(parts)


# ---------- reading a video folder ----------


def read_info(folder: Path) -> SourceInfo | None:
    """`info.json` without probing the download (it may have been deleted)."""
    path = folder / INFO_FILE_NAME
    if not path.is_file():
        return None
    try:
        return SourceInfo.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError):
        return None


def saved_candidates(folder: Path) -> CandidatesFile | None:
    """The candidates the last real run used, whatever their file version (the pipeline's
    cache loader refuses older versions; this check only reads them)."""
    path = folder / CANDIDATES_FILE_NAME
    if not path.is_file():
        return None
    try:
        return CandidatesFile.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError):
        return None


def _numbered(items: Sequence[tuple[float, float]]) -> list[Window]:
    return [Window(s, e, f"candidate {i}") for i, (s, e) in enumerate(items, start=1)]


def load_stages(folder: Path, ffmpeg_path: str | None) -> Stages:
    missing: dict[str, str] = {}
    try:
        result = replay(folder, ffmpeg_path)
        now: list[Window] | None = _numbered([(c.start, c.end) for c in result.candidates])
    except ReplayError as exc:
        now = None
        missing["finder now"] = f"cannot run again: {exc}"
    saved = saved_candidates(folder)
    run = _numbered([(c.start, c.end) for c in saved.items]) if saved is not None else None
    if run is None:
        missing["last run"] = "no candidates.json (the run stopped before candidates)"
    drafts: list[Window] | None = None
    review: list[Window] | None = None
    checked: list[Window] | None = None
    trace = load_trace(folder)
    if trace.runs:
        drafts, review = [], []
        if any(item.checked for item in trace.runs):
            checked = [
                Window(c.start, c.end, f"{item.origin}: {c.note}")
                for item in trace.runs
                for c in item.checked
            ]
        else:
            missing["final check"] = "no final check recorded (runs before D-083)"
        for item in trace.runs:
            for c in item.drafts:
                score = f", score {c.score:.2f}" if c.score is not None else ""
                note = f", {c.note}" if c.note else ""
                drafts.append(Window(c.start, c.end, f"{item.origin}{score}{note}"))
            for c in item.review:
                review.append(Window(c.start, c.end, f"{item.origin}: {c.note}"))
    else:
        why = (
            f"no {SELECTION_TRACE_FILE_NAME} (picked before D-082; make a new batch)"
            if (folder / "selection.json").is_file()
            else "no selection yet"
        )
        missing["LLM draft"] = missing["to the engine"] = missing["final check"] = why
    picks = load_picks(folder).clips
    clips: list[Window] | None = [
        Window(p.start, p.end, f"clip #{int(index) + 1}")
        for index, p in sorted(picks.items(), key=lambda pair: int(pair[0]))
        if p.origin != CUSTOM_ORIGIN
    ]
    if not picks:
        clips = None
        missing["in a clip"] = "no clip_picks.json (no clips yet, or made before D-071)"
    return Stages(now, run, drafts, review, clips, missing, checked)


# ---------- commands ----------


def video_folders(downloads: Path) -> list[Path]:
    if not downloads.is_dir():
        return []
    return sorted(p for p in downloads.iterdir() if p.is_dir())


def resolve(key: str, downloads: Path) -> Path | None:
    """A folder path, or the one saved video whose id starts with `key`."""
    path = Path(key)
    if path.is_dir():
        return path
    found = [p for p in video_folders(downloads) if p.name.startswith(key)]
    return found[0] if len(found) == 1 else None


def _moments_of(data_dir: Path, info: SourceInfo) -> tuple[Path, list[Moment] | str]:
    path = moments_path(data_dir, info.video.platform, info.video.source_id)
    if not path.is_file():
        return path, "no moments file"
    try:
        return path, parse_moments(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return path, f"cannot read: {exc}"


def _list(data_dir: Path, downloads: Path) -> int:
    folders = video_folders(downloads)
    if not folders:
        print(f"No saved videos in {downloads}.")
        return 0
    for folder in folders:
        info = read_info(folder)
        if info is None:
            print(f"{folder.name[:8]}  (no info.json)")
            continue
        path, moments = _moments_of(data_dir, info)
        print(
            f"{folder.name[:8]}  {info.video.title}  ({clock(info.probed_duration_s)}, "
            f"{info.video.platform} {info.video.source_id})"
        )
        if isinstance(moments, str):
            print(f"          moments: {moments}  ->  check_moments file {folder.name[:8]}")
        else:
            print(f"          moments: {len(moments)} in {path}")
        trace = load_trace(folder)
        print(
            f"          last run: candidates {'yes' if saved_candidates(folder) else 'no'}, "
            f"traced runs {len(trace.runs)}, clips {len(load_picks(folder).clips)}"
        )
    return 0


def _file(data_dir: Path, folder: Path) -> int:
    info = read_info(folder)
    if info is None:
        print(f"ERROR: no valid {INFO_FILE_NAME} in {folder}", file=sys.stderr)
        return 1
    path = moments_path(data_dir, info.video.platform, info.video.source_id)
    if path.is_file():
        print(f"moments file (exists): {path}")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        file_header(info.video.title, info.url, info.probed_duration_s), encoding="utf-8"
    )
    print(f"moments file made: {path}")
    print("Add one moment per line, then run: python -m app.cli.check_moments check")
    return 0


def _check_one(
    data_dir: Path, folder: Path, ffmpeg_path: str | None, *, named: bool
) -> list[list[StageResult]] | None:
    info = read_info(folder)
    if info is None:
        print(f"{folder.name[:8]}: no valid {INFO_FILE_NAME}, skipped")
        return None
    path, moments = _moments_of(data_dir, info)
    if isinstance(moments, str) or not moments:
        if named:
            why = moments if isinstance(moments, str) else "no moments in it"
            print(f"{folder.name[:8]} {info.video.title}: {why} ({path})")
        return None
    print(f"\n{folder.name[:8]}  {info.video.title}  ({clock(info.probed_duration_s)})")
    stages = load_stages(folder, ffmpeg_path)
    rows: list[list[StageResult]] = []
    for moment in moments:
        span = clock(moment.start) + (f"-{clock(moment.end)}" if moment.is_range else "")
        print(f"  {span}  {moment.label}")
        row = stage_results(moment, stages)
        for result in row:
            mark = {True: "yes", False: "NO ", None: " - "}[result.caught]
            print(f"     {result.name:<14} {mark}  {result.text}")
        rows.append(row)
    print(f"  caught: {summary(rows)}")
    return rows


def _check(data_dir: Path, downloads: Path, keys: Sequence[str], ffmpeg_path: str | None) -> int:
    if keys:
        folders: list[Path] = []
        for key in keys:
            folder = resolve(key, downloads)
            if folder is None:
                print(f"ERROR: no single saved video matches {key!r}", file=sys.stderr)
                return 1
            folders.append(folder)
    else:
        folders = video_folders(downloads)
    every: list[list[StageResult]] = []
    for folder in folders:
        rows = _check_one(data_dir, folder, ffmpeg_path, named=bool(keys))
        every += rows or []
    if not every:
        if not keys:
            print("No saved video has moments yet. Make a file with:")
            print("  python -m app.cli.check_moments list")
            print("  python -m app.cli.check_moments file <video id>")
        return 0
    print(f"\nAll checked moments ({len(every)}): {summary(every)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="saved videos and their moments files")
    making = commands.add_parser("file", help="make (or show) a video's moments file")
    making.add_argument("video", help="video folder or the first characters of its id")
    checking = commands.add_parser("check", help="follow each moment through the stages")
    checking.add_argument("videos", nargs="*", help="video folders or ids (default: all)")
    args = parser.parse_args(argv)
    safe_console()
    config = load_config()
    downloads = config.data_dir / "downloads"
    if args.command == "list":
        return _list(config.data_dir, downloads)
    if args.command == "file":
        folder = resolve(args.video, downloads)
        if folder is None:
            print(f"ERROR: no single saved video matches {args.video!r}", file=sys.stderr)
            return 1
        return _file(config.data_dir, folder)
    return _check(config.data_dir, downloads, args.videos, config.ffmpeg_path)


if __name__ == "__main__":
    sys.exit(main())
