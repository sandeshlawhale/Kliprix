"""Quality bar notes and the per-clip pick record (D-071)."""

from pathlib import Path

from app.cli.rate_clips import (
    Rating,
    Ratings,
    load_ratings,
    parse_answer,
    report_lines,
    save_ratings,
)
from app.jobs.video_pipeline import more_found_note, quality_note
from app.pipeline.clip_picks import CLIP_PICKS_FILE_NAME, ClipPick, load_picks, record_picks


def test_notes_say_how_many_clips_met_the_bar() -> None:
    assert quality_note(3, 5) == "3 of 5 clips met the quality bar. Try More clips for more."
    assert quality_note(0, 5) == "No moment met the quality bar. Try More clips."
    assert more_found_note(2, 2, True) == "2 more clips added."
    assert more_found_note(1, 3, True) == "1 more clip added. 1 of 3 asked met the quality bar."
    assert more_found_note(0, 3, True) == "No new moment met the quality bar."
    assert more_found_note(0, 3, False).startswith("No new moments were found")


def test_picks_are_recorded_by_clip_index(tmp_path: Path) -> None:
    assert load_picks(tmp_path).clips == {}
    first = ClipPick(start=1.0, end=31.0, llm_score=0.8, score=0.7, verdict="kept by reviewer",
                     origin="first run")  # fmt: skip
    record_picks(tmp_path, 0, [first, first.model_copy(update={"start": 60.0})])
    record_picks(tmp_path, 2, [ClipPick(start=200.0, end=230.0, score=1.0, origin="custom")])
    picks = load_picks(tmp_path).clips
    assert sorted(picks) == ["0", "1", "2"]
    assert picks["1"].start == 60.0 and picks["2"].llm_score is None
    (tmp_path / CLIP_PICKS_FILE_NAME).write_text("{broken", encoding="utf-8")
    assert load_picks(tmp_path).clips == {}


def rating(video: str, verdict: str, score: float | None) -> Rating:
    return Rating.model_validate({
        "rating": verdict, "batch_id": "b", "video_id": video, "video_title": f"Video {video}",
        "index": 0, "llm_score": score, "rated_at": "2026-12-03T00:00:00+00:00",
    })  # fmt: skip


def test_ratings_round_trip(tmp_path: Path) -> None:
    assert load_ratings(tmp_path).clips == {}
    save_ratings(tmp_path, Ratings(clips={"c1": rating("v", "good", 0.8)}))
    assert load_ratings(tmp_path).clips["c1"].rating == "good"


def test_report_gives_ratio_per_video_and_score_vs_rating() -> None:
    lines = report_lines([
        rating("a", "good", 0.9), rating("a", "bad", 0.72), rating("a", "good", 0.8),
        rating("b", "bad", 0.75), rating("b", "good", None),
    ])  # fmt: skip
    assert "  2/3 good  Video a" in lines
    assert "  1/2 good  Video b" in lines
    assert "Overall: 3/5 good (60%)" in lines
    assert "Mean LLM score of good clips: 0.85 (2 clips)" in lines
    assert "  0.80: keeps 2 (2 good, 0 bad, 100% good), loses 0 good" in lines
    assert "  0.85: keeps 1 (1 good, 0 bad, 100% good), loses 1 good" in lines
    assert report_lines([])[0].startswith("No ratings yet")


def test_typed_answers_keep_the_reason() -> None:
    assert parse_answer("bad context") == ("bad", "context")
    assert parse_answer("good ") == ("good", "")
    assert parse_answer("g") == ("good", "")
    assert parse_answer("nothing happens") == ("bad", "nothing happens")
    assert parse_answer("  ") is None and parse_answer("s") is None
    assert parse_answer("q") == "quit"


def test_report_lists_why_clips_were_bad() -> None:
    bad = rating("a", "bad", 0.8).model_copy(update={"note": "context"})
    lines = report_lines([bad, bad, rating("a", "good", 0.9)])
    assert "  2x context" in lines
