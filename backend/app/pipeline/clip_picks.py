"""Why each clip was made (D-071): `clip_picks.json` in the video's folder, keyed by clip
index, with the LLM score the quality bar was checked against, what the review said, the
context engine's score and its quality notes. Read by the rating harness
(`app.cli.rate_clips`); the app itself does not show it."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.files import write_json_atomic

logger = logging.getLogger(__name__)

CLIP_PICKS_FILE_NAME = "clip_picks.json"


class ClipPick(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: float
    end: float
    # The score the quality bar used (None for a clip picked by hand) and the final score.
    llm_score: float | None = None
    score: float
    verdict: str = ""
    moment_type: str = ""
    quality: list[str] = Field(default_factory=list)
    # "first run", "more clips" or "custom".
    origin: str = ""


class ClipPicks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    # Clip index (as a string, JSON keys) -> its pick.
    clips: dict[str, ClipPick] = Field(default_factory=dict)


def load_picks(video_dir: Path) -> ClipPicks:
    path = video_dir / CLIP_PICKS_FILE_NAME
    if not path.is_file():
        return ClipPicks()
    try:
        return ClipPicks.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError) as exc:
        logger.warning("clip picks unreadable in %s: %s", video_dir.name, type(exc).__name__)
        return ClipPicks()


def record_picks(video_dir: Path, first_index: int, picks: Sequence[ClipPick]) -> None:
    """Add the picks of new clips (indexes from `first_index`) to the video's file."""
    if not picks:
        return
    stored = load_picks(video_dir)
    for offset, pick in enumerate(picks):
        stored.clips[str(first_index + offset)] = pick
    write_json_atomic(video_dir / CLIP_PICKS_FILE_NAME, stored)
