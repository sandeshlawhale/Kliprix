"""Checkpoint list: per-step percent only for measured steps."""

from pathlib import Path

from app.db.models import VideoRow
from app.jobs.state import checkpoints
from app.jobs.video_pipeline import PROGRESS_AT


def video(stage: str, progress: float) -> VideoRow:
    return VideoRow(id="v", batch_id="b", position=0, url="u", status="running",
                    stage=stage, progress=progress, has_chat=0)  # fmt: skip


def running(stage: str, progress: float, tmp_path: Path) -> tuple[str, str | None]:
    step = next(
        c for c in checkpoints(video(stage, progress), [], tmp_path) if c.state == "running"
    )
    return step.key, step.detail


def test_running_step_shows_its_own_percent(tmp_path: Path) -> None:
    half_download = PROGRESS_AT["download"] / 2
    assert running("download", half_download, tmp_path) == ("download", "50%")
    # D-075: transcribe runs after the signals, from the end of motion to its own end.
    half_transcribe = (PROGRESS_AT["motion"] + PROGRESS_AT["transcribe"]) / 2
    assert running("transcribe", half_transcribe, tmp_path) == ("transcribe", "50%")
    assert running("motion", PROGRESS_AT["motion"], tmp_path) == ("signals", "100%")


def test_unmeasured_steps_show_no_number(tmp_path: Path) -> None:
    assert running("select", 0.95, tmp_path) == ("select", None)
    assert running("chat", 0.36, tmp_path) == ("chat", None)


def test_paused_batch_shows_the_stopped_step_paused(tmp_path: Path) -> None:
    """D-049: no running step (spinner) in a paused batch."""
    stopped = video("transcribe", 0.74)
    stopped.status = "queued"
    states = {c.key: c.state for c in checkpoints(stopped, [], tmp_path, paused=True)}
    assert states["transcribe"] == "paused"
    assert states["download"] == "done"
    assert states["select"] == "pending"
    assert "running" not in states.values()
    still_running = checkpoints(video("select", 0.95), [], tmp_path, paused=True)
    assert [c.key for c in still_running if c.state == "paused"] == ["select"]
    waiting = VideoRow(id="w", batch_id="b", position=1, url="u", status="queued",
                       stage=None, progress=0.0, has_chat=0)  # fmt: skip
    assert all(c.state == "pending" for c in checkpoints(waiting, [], tmp_path, paused=True))
