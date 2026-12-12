"""Known good moments and the stage-by-stage check (D-082)."""

from pathlib import Path

import pytest

from app.cli import check_moments
from app.cli.check_moments import Stages, load_stages, stage_results, summary
from app.cli.moments import (
    Moment,
    Window,
    file_header,
    holds,
    moments_path,
    overlaps,
    parse_moments,
)
from app.core.files import write_json_atomic
from app.pipeline.candidates import CANDIDATES_FILE_NAME, Candidate, CandidatesFile, SignalScores
from app.pipeline.clip_picks import ClipPick, record_picks
from app.pipeline.download import INFO_FILE_NAME, SourceInfo
from app.pipeline.selection_trace import TraceClip, TraceRun, record_run
from app.sources.base import VideoMeta


def test_ranges_and_points_are_read() -> None:
    moments = parse_moments("# tiger\n1:17:20-1:18:10 the hunt\n1:17:45 shot\n")
    assert moments == [Moment(4640, 4690, "the hunt"), Moment(4665, 4665, "shot")]
    assert moments[0].is_range and not moments[1].is_range


def test_a_byte_order_mark_is_skipped() -> None:
    assert parse_moments("\ufeff1:17:45 shot") == [Moment(4665, 4665, "shot")]


def test_a_range_that_ends_first_is_an_error() -> None:
    with pytest.raises(ValueError):
        parse_moments("1:18:10-1:17:20 backwards")


def test_overlap_and_hold() -> None:
    hunt = Moment(100, 160)
    assert overlaps(hunt, 150, 200) and not holds(hunt, 150, 200)
    assert holds(hunt, 90, 170)
    assert not overlaps(hunt, 161, 200)
    shot = Moment(120, 120)
    assert overlaps(shot, 120, 130) and holds(shot, 100, 130)
    # Written to the second: a clip cut at 100.85-159.4 holds 100-160 (owner's real clip).
    assert holds(hunt, 100.85, 159.4) and not holds(hunt, 101.5, 160)


def test_the_file_name_is_safe_and_outside_the_video_folders(tmp_path: Path) -> None:
    path = moments_path(tmp_path, "youtube", "_nDG/xe:SA5U8")
    assert path == tmp_path / "ratings" / "moments" / "youtube-_nDG_xe_SA5U8.txt"


def test_a_new_file_has_only_comments() -> None:
    assert parse_moments(file_header("GTA", "https://youtu.be/x", 3600.0)) == []


def _stages(**changes: object) -> Stages:
    base: dict[str, object] = {
        "now": [Window(90, 150, "candidate 3")],
        "run": [],
        "drafts": [Window(95, 140, "first run, score 0.85")],
        "review": [Window(100, 140, "first run: dropped by reviewer; not used")],
        "clips": [],
        "missing": {},
    }
    base.update(changes)
    return Stages(**base)  # type: ignore[arg-type]


def test_each_stage_says_what_it_did_with_the_moment() -> None:
    results = stage_results(Moment(110, 130, "hunt"), _stages())
    assert [(r.name, r.caught) for r in results] == [
        ("finder now", True),
        ("last run", False),
        ("LLM draft", True),
        ("to the engine", False),
        ("final check", None),
        ("in a clip", False),
    ]
    assert "candidate 3 (0:01:30-0:02:30)" in results[0].text
    assert "dropped by reviewer" in results[3].text


def test_a_clip_with_only_part_of_the_range_is_not_whole() -> None:
    moment = Moment(110, 130)
    part = stage_results(moment, _stages(clips=[Window(120, 160, "clip #1")]))[-1]
    whole = stage_results(moment, _stages(clips=[Window(100, 140, "clip #2")]))[-1]
    assert (part.caught, part.whole) == (True, False) and part.text.startswith("only part")
    assert (whole.caught, whole.whole) == (True, True) and "clip #2" in whole.text


def test_a_draft_sent_on_counts_even_beside_a_dropped_one() -> None:
    review = [
        Window(100, 140, "first run: dropped by reviewer; not used"),
        Window(105, 145, "more clips: kept by reviewer; used to reach the floor"),
    ]
    [result] = [r for r in stage_results(Moment(120, 120), _stages(review=review))
                if r.name == "to the engine"]  # fmt: skip
    assert result.caught is True
    assert "more clips" in result.text and "dropped" not in result.text


def test_the_final_check_stage_counts_only_passed_clips() -> None:
    checked = [
        Window(100, 140, "first run: dropped: setup outside the clip"),
        Window(300, 340, "first run: passed after moving to the setup"),
    ]
    stages = _stages(checked=checked)
    [dropped] = [r for r in stage_results(Moment(120, 120), stages) if r.name == "final check"]
    [passed] = [r for r in stage_results(Moment(320, 320), stages) if r.name == "final check"]
    assert dropped.caught is False and "setup outside" in dropped.text
    assert passed.caught is True and "after moving to the setup" in passed.text


def test_a_stage_without_a_record_is_not_counted() -> None:
    stages = _stages(drafts=None, review=None, missing={"LLM draft": "no trace"})
    rows = [stage_results(Moment(t, t), stages) for t in (120.0, 500.0)]
    assert rows[0][2].caught is None and rows[0][2].text == "no trace"
    assert summary(rows) == (
        "finder now 1/2, last run 0/2, LLM draft -, to the engine -, final check -, "
        "in a clip 0/2 (whole 0)"
    )


def _video_folder(downloads: Path) -> Path:
    folder = downloads / "abcd1234-0000"
    folder.mkdir(parents=True)
    meta = VideoMeta(platform="youtube", source_id="IQmKWzEn3vg", title="Tiger hunt",
                     channel=None, duration_s=600.0, thumbnail_url=None, has_chat=False,
                     is_live=False)  # fmt: skip
    info = SourceInfo(url="https://www.youtube.com/watch?v=IQmKWzEn3vg", video=meta,
                      max_height=720, width=1280, height=720, probed_duration_s=600.0)  # fmt: skip
    write_json_atomic(folder / INFO_FILE_NAME, info)
    items = [
        Candidate(peak_t=t + 25, start=t, end=t + 60, score=0.5, signals=SignalScores(audio=0.5))
        for t in (100.0, 400.0)
    ]
    write_json_atomic(folder / CANDIDATES_FILE_NAME, CandidatesFile(items=items))
    kept = TraceClip(start=104, end=150, score=0.8, note="kept by reviewer; passed the bar")
    drafted = TraceClip(start=105, end=150, score=0.8, note="prompt id 0")
    record_run(folder, TraceRun(origin="first run", drafts=[drafted], review=[kept]))
    record_picks(folder, 0, [
        ClipPick(start=104, end=150, llm_score=0.8, score=0.9, origin="first run"),
        ClipPick(start=400, end=440, score=1.0, origin="custom"),
    ])  # fmt: skip
    return folder


def test_stages_are_read_from_the_saved_files(tmp_path: Path) -> None:
    folder = _video_folder(tmp_path / "downloads")
    stages = load_stages(folder, None)
    # No source.mp4 here, so candidate finding cannot run again.
    assert stages.now is None and "cannot run again" in stages.missing["finder now"]
    assert stages.run == [Window(100, 160, "candidate 1"), Window(400, 460, "candidate 2")]
    assert stages.drafts == [Window(105, 150, "first run, score 0.80, prompt id 0")]
    assert stages.review == [Window(104, 150, "first run: kept by reviewer; passed the bar")]
    # The custom clip was made by hand, so it does not count as found.
    assert stages.clips == [Window(104, 150, "clip #1")]


def test_file_then_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    _video_folder(tmp_path / "downloads")
    assert check_moments.main(["check"]) == 0
    assert "No saved video has moments yet" in capsys.readouterr().out
    assert check_moments.main(["file", "abcd"]) == 0
    path = moments_path(tmp_path, "youtube", "IQmKWzEn3vg")
    assert path.is_file()
    with path.open("a", encoding="utf-8") as handle:
        handle.write("1:50-2:20 the shot\n7:00 the chase\n")
    capsys.readouterr()
    assert check_moments.main(["check"]) == 0
    out = capsys.readouterr().out
    assert "whole moment: clip #1" in out
    assert (
        "All checked moments (2): finder now -, last run 2/2, LLM draft 1/2, "
        "to the engine 1/2, final check -, in a clip 1/2 (whole 1)"
    ) in out
    assert check_moments.main(["check", "zzzz"]) == 1
