"""Rate clips good or bad to tune the quality bar (D-071).

Usage (from `backend/`, with the app's DATA_DIR):
    python -m app.cli.rate_clips list [--batch ID]       clips with LLM score, verdict, notes
    python -m app.cli.rate_clips rate [--batch ID]       ask good/bad for each unrated clip
    python -m app.cli.rate_clips rate CLIP good|bad      rate one clip (id or its first chars)
    python -m app.cli.rate_clips report                  good-clip ratio and score vs rating

Without `--batch` the latest batch is used. Ratings are stored in
`DATA_DIR/ratings/clip_ratings.json` (local only). The scores and the review verdict come from
each video's `clip_picks.json`; clips made before D-071 have no such record and show "-".
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from app.cli.console import safe_console
from app.config import CLIP_QUALITY_MIN, AppConfig, load_config
from app.core.files import write_json_atomic
from app.db.engine import make_engine, make_session_factory
from app.db.models import BatchRow, ClipRow, VideoRow
from app.db.repositories.batches import clips_of_video, get_batch, list_batches, videos_of
from app.pipeline.clip_picks import ClipPick, load_picks

RATINGS_DIR = "ratings"
RATINGS_FILE_NAME = "clip_ratings.json"
Verdict = Literal["good", "bad"]
# Score thresholds the report checks the ratings against.
THRESHOLDS = (0.5, 0.6, 0.65, 0.7, 0.75, 0.8, 0.85, 0.9)


class Rating(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rating: Verdict
    batch_id: str
    video_id: str
    video_title: str = ""
    index: int
    title: str = ""
    llm_score: float | None = None
    score: float | None = None
    verdict: str = ""
    note: str = ""
    rated_at: str


class Ratings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    # Clip id -> the owner's rating.
    clips: dict[str, Rating] = Field(default_factory=dict)


@dataclass(frozen=True)
class ClipInfo:
    clip: ClipRow
    video: VideoRow
    pick: ClipPick | None


def ratings_path(data_dir: Path) -> Path:
    return data_dir / RATINGS_DIR / RATINGS_FILE_NAME


def load_ratings(data_dir: Path) -> Ratings:
    path = ratings_path(data_dir)
    if not path.is_file():
        return Ratings()
    try:
        return Ratings.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError) as exc:
        raise SystemExit(f"ERROR: cannot read {path}: {type(exc).__name__}") from exc


def save_ratings(data_dir: Path, ratings: Ratings) -> None:
    write_json_atomic(ratings_path(data_dir), ratings)


def make_rating(info: ClipInfo, rating: Verdict, note: str = "") -> Rating:
    pick = info.pick
    return Rating(
        rating=rating, batch_id=info.clip.batch_id, video_id=info.video.id,
        video_title=info.video.title or info.video.url, index=info.clip.idx,
        title=info.clip.title or "", llm_score=pick.llm_score if pick else None,
        score=pick.score if pick else info.clip.score, verdict=pick.verdict if pick else "",
        note=note, rated_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )  # fmt: skip


# ---------- report ----------


def report_lines(ratings: Sequence[Rating]) -> list[str]:
    """Good-clip ratio per video and overall, then how the LLM score matches the ratings."""
    if not ratings:
        return ["No ratings yet. Rate clips with: python -m app.cli.rate_clips rate"]
    lines = ["Good clips per video:"]
    videos: dict[str, list[Rating]] = {}
    for rating in ratings:
        videos.setdefault(rating.video_id, []).append(rating)
    for items in videos.values():
        good = sum(r.rating == "good" for r in items)
        lines.append(f"  {good}/{len(items)} good  {items[0].video_title[:60]}")
    reasons: dict[str, int] = {}
    for rating in ratings:
        if rating.rating == "bad" and rating.note:
            key = rating.note.strip().lower()
            reasons[key] = reasons.get(key, 0) + 1
    good_total = sum(r.rating == "good" for r in ratings)
    lines.append(f"Overall: {good_total}/{len(ratings)} good ({good_total / len(ratings):.0%})")
    if reasons:
        lines.append("Why clips were bad:")
        lines += [f"  {n}x {why}" for why, n in sorted(reasons.items(), key=lambda p: -p[1])]
    scored = [r for r in ratings if r.llm_score is not None]
    if not scored:
        lines.append("No rated clip has an LLM score (clips made before D-071).")
        return lines
    for label in ("good", "bad"):
        values = [r.llm_score for r in scored if r.rating == label and r.llm_score is not None]
        mean = f"{sum(values) / len(values):.2f}" if values else "-"
        lines.append(f"Mean LLM score of {label} clips: {mean} ({len(values)} clips)")
    lines.append(f"If the bar were ... (now {CLIP_QUALITY_MIN}; clips under it were never made):")
    for threshold in THRESHOLDS:
        kept = [r for r in scored if r.llm_score is not None and r.llm_score >= threshold]
        good = sum(r.rating == "good" for r in kept)
        bad = len(kept) - good
        lost = sum(r.rating == "good" for r in scored) - good
        share = f"{good / len(kept):.0%}" if kept else "-"
        lines.append(
            f"  {threshold:.2f}: keeps {len(kept)} ({good} good, {bad} bad, {share} good), "
            f"loses {lost} good"
        )
    return lines


# ---------- reading the app's data ----------


def batch_clips(session: Session, config: AppConfig, batch: BatchRow) -> list[ClipInfo]:
    result: list[ClipInfo] = []
    for video in videos_of(session, batch.id):
        picks = load_picks(config.data_dir / "downloads" / video.id).clips
        for clip in clips_of_video(session, video.id):
            result.append(ClipInfo(clip, video, picks.get(str(clip.idx))))
    return result


def find_batch(session: Session, batch_id: str | None) -> BatchRow | None:
    if batch_id is not None:
        return get_batch(session, batch_id)
    latest = list_batches(session, 1, None)
    return latest[0] if latest else None


def _score(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def describe(info: ClipInfo, ratings: Ratings) -> list[str]:
    clip, pick = info.clip, info.pick
    rated = ratings.clips.get(clip.id)
    length = clip.end_s - clip.start_s
    lines = [
        f"  #{clip.idx + 1} {clip.id[:8]}  {clip.start_s:.1f}-{clip.end_s:.1f} s "
        f"({length:.0f} s)  {clip.title or ''}",
        f"     LLM score {_score(pick.llm_score if pick else None)}  final "
        f"{_score(pick.score if pick else clip.score)}  review: {pick.verdict if pick else '-'}"
        f"  rated: {rated.rating if rated else '-'}",
    ]
    if pick is not None and pick.quality:
        lines.append(f"     quality: {'; '.join(pick.quality)[:300]}")
    return lines


def _print_batch(batch: BatchRow, infos: Sequence[ClipInfo], ratings: Ratings) -> None:
    print(f"batch {batch.id}  {batch.created_at:%Y-%m-%d %H:%M}")
    current = None
    for info in infos:
        if info.video.id != current:
            current = info.video.id
            print(f"video {info.video.title or info.video.url}")
            if info.video.note:
                print(f"  note: {info.video.note}")
        for line in describe(info, ratings):
            print(line)


def _match(infos: Sequence[ClipInfo], key: str) -> ClipInfo | None:
    found = [info for info in infos if info.clip.id.startswith(key)]
    return found[0] if len(found) == 1 else None


def _all_clips(session: Session, config: AppConfig) -> list[ClipInfo]:
    infos: list[ClipInfo] = []
    for batch in list_batches(session, 10_000, None):
        infos += batch_clips(session, config, batch)
    return infos


def _ask(infos: Sequence[ClipInfo], ratings: Ratings, config: AppConfig) -> int:
    todo = [info for info in infos if info.clip.id not in ratings.clips]
    if not todo:
        print("Every clip of this batch is rated.")
        return 0
    print(
        "For each clip type: good [why], bad [why] (e.g. 'bad context', or just the reason, "
        "e.g. 'nothing happens'), s = skip, q = quit. Open the clip in the app first."
    )
    for info in todo:
        for line in describe(info, ratings):
            print(line)
        if info.clip.export_path:
            print(f"     file: {config.data_dir / info.clip.export_path}")
        answer = parse_answer(input("     good or bad? "))
        if answer == "quit":
            break
        if answer is None:
            print("     skipped")
            continue
        verdict, note = answer
        ratings.clips[info.clip.id] = make_rating(info, verdict, note)
        save_ratings(config.data_dir, ratings)
        print(f"     saved: {verdict}" + (f" ({note})" if note else ""))
    return 0


def parse_answer(text: str) -> tuple[Verdict, str] | Literal["quit"] | None:
    """What the owner typed: "good"/"g" or "bad"/"b", optionally followed by why; any other
    text is a reason, so the clip is bad ("nothing happens"); "s"/"skip" or nothing skips,
    "q"/"quit" stops. None = skip."""
    clean = " ".join(text.split())
    first, _, rest = clean.partition(" ")
    word = first.lower().rstrip(":,.-")
    if word in ("", "s", "skip"):
        return None
    if word in ("q", "quit"):
        return "quit"
    if word in ("g", "good"):
        return "good", rest
    if word in ("b", "bad"):
        return "bad", rest
    return "bad", clean


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="list a batch's clips")
    listing.add_argument("--batch")
    rate = commands.add_parser("rate", help="rate clips good or bad")
    rate.add_argument("clip", nargs="?", help="clip id (or its first characters)")
    rate.add_argument("rating", nargs="?", choices=("good", "bad"))
    rate.add_argument("--batch")
    rate.add_argument("--note", default="")
    commands.add_parser("report", help="good-clip ratio and score vs rating")
    args = parser.parse_args(argv)
    safe_console()
    config = load_config()
    ratings = load_ratings(config.data_dir)
    if args.command == "report":
        for line in report_lines(list(ratings.clips.values())):
            print(line)
        return 0
    if not config.db_path.is_file():
        print(f"ERROR: no database at {config.db_path} (set DATA_DIR)", file=sys.stderr)
        return 1
    factory = make_session_factory(make_engine(config.db_url))
    with factory() as session:
        if args.command == "rate" and args.clip is not None:
            if args.rating is None:
                print("ERROR: give good or bad after the clip id", file=sys.stderr)
                return 2
            info = _match(_all_clips(session, config), args.clip)
            if info is None:
                print(f"ERROR: no single clip matches {args.clip!r}", file=sys.stderr)
                return 1
            ratings.clips[info.clip.id] = make_rating(info, args.rating, args.note)
            save_ratings(config.data_dir, ratings)
            print(f"rated {info.clip.id[:8]} {args.rating}")
            return 0
        batch = find_batch(session, args.batch)
        if batch is None:
            print("ERROR: no such batch", file=sys.stderr)
            return 1
        infos = batch_clips(session, config, batch)
        if args.command == "list":
            _print_batch(batch, infos, ratings)
            return 0
        return _ask(infos, ratings, config)


if __name__ == "__main__":
    sys.exit(main())
