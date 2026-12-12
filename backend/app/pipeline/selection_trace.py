"""What each selection run did on the way to its clips (D-082): `selection_trace.json` in the
video's folder, one entry per run (first run, each More clips). Read by the moment check
(`app.cli.check_moments`) to show at which stage a good moment was lost; the app itself does
not show it."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.files import write_json_atomic

logger = logging.getLogger(__name__)

SELECTION_TRACE_FILE_NAME = "selection_trace.json"


class TraceClip(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: float
    end: float
    score: float | None = None
    note: str = ""


class TraceRun(BaseModel):
    """One selection run. `drafts`: every clip the LLM named in round 1 (its own times);
    `pool`: the drafts kept for the review (repaired times, best first); `review`: each pool
    clip after the review with its verdict and quality-bar outcome; `checked`: what the final
    check (D-083) decided about each clip it judged (times after any edge move); `chosen`:
    the clips the context engine placed (final times)."""

    model_config = ConfigDict(extra="forbid")

    origin: str = ""
    at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))
    drafts: list[TraceClip] = Field(default_factory=list)
    pool: list[TraceClip] = Field(default_factory=list)
    review: list[TraceClip] = Field(default_factory=list)
    checked: list[TraceClip] = Field(default_factory=list)
    chosen: list[TraceClip] = Field(default_factory=list)


class SelectionTrace(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    runs: list[TraceRun] = Field(default_factory=list)


def load_trace(video_dir: Path) -> SelectionTrace:
    path = video_dir / SELECTION_TRACE_FILE_NAME
    if not path.is_file():
        return SelectionTrace()
    try:
        return SelectionTrace.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError) as exc:
        logger.warning("selection trace unreadable in %s: %s", video_dir.name, type(exc).__name__)
        return SelectionTrace()


def record_run(video_dir: Path, run: TraceRun) -> None:
    """Append a run to the video's trace. A failure to write is logged, never raised: the
    trace is only for checking."""
    stored = load_trace(video_dir)
    stored.runs.append(run)
    try:
        write_json_atomic(video_dir / SELECTION_TRACE_FILE_NAME, stored)
    except OSError as exc:
        logger.warning("selection trace not written in %s: %s", video_dir.name, exc)
