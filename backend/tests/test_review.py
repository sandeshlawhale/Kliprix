"""Two-round selection (D-046): the close analysis of a draft, its timeline, scene cuts, and
round 2 keeping, fixing and dropping drafts."""

from pathlib import Path
from typing import Any

import pytest

from app.core.errors import AppError, ErrorCode
from app.llm.client import user_content
from app.llm.schemas import (
    LlmClip,
    ReviewAnswer,
    ReviewClip,
    SelectionAnswer,
    TitleAnswer,
    TitleText,
)
from app.pipeline.candidates import Candidate, SignalScores
from app.pipeline.review import (
    ClipAnalysis,
    Row,
    VideoReaders,
    analyse,
    build_rows,
    describe,
    kill_evidence,
    ocr_times,
    scene_ends,
)
from app.pipeline.screen_text import ScreenText
from app.pipeline.select import (
    BELOW_BAR,
    SelectionClip,
    VideoFacts,
    auto_fixed,
    cut_at_scene_end,
    draft_count,
    review_clips,
    review_pool,
    run_select,
)
from app.pipeline.selection_trace import load_trace
from app.pipeline.sound import SoundEvents
from app.pipeline.transcribe import Segment, TranscriptFile, Word

FACTS = VideoFacts(title="Jett to Rank 1", channel=None, duration_s=1517.0)


def test_rows_mark_scene_ends_and_actions() -> None:
    # The owner's first bad clip: quiet inside, death screen and a kill just after the end.
    events = SoundEvents(window_s=2, windows=[{} for _ in range(760)])
    events.windows[1496 // 2] = {"gunfire": 0.6}
    text = ScreenText(frames={"1500": ["KILLED BY HUSH"], "1480": ["In C Main"]})
    words = [
        Word(text="new", start=1452.0, end=1452.3),
        Word(text="game", start=1452.4, end=1452.8),
    ]
    # One dull frame (1470 s) is a flicker; two in a row (1492 s) are a death screen.
    screens = [("gameplay", 0.2)] * 10 + [("menu", 0.7)] + [("gameplay", 0.2)] * 10
    screens += [("menu", 0.7)] * 2 + [("gameplay", 0.2)] * 9
    rows = build_rows(1450.0, 1514.0, screens, events, text, words)
    assert rows[0].t == 1450.0 and rows[1].speech == "new game"
    ends = scene_ends(rows)
    assert [t for t, _ in ends] == [1452.0, 1492.0, 1500.0]
    assert "new game" in ends[0][1] and "menu" in ends[1][1] and "KILLED BY" in ends[2][1]


def _analysis(start: float = 1470.0, end: float = 1493.0) -> ClipAnalysis:
    rows = [Row(t=float(t)) for t in range(1450, 1514, 2)]
    for row in rows:
        if row.t in (1496.0, 1498.0):
            row.sounds = ["gunfire"]
        if row.t == 1500.0:
            row.text = ["KILLED BY HUSH"]
    return ClipAnalysis(
        id=0, start=start, end=end, zone_start=1450.0, zone_end=1513.0, rows=rows,
        scene_ends=[(1500.0, '"KILLED BY HUSH" on screen')],
        actions=[1496.0, 1498.0, 1500.0],
    )  # fmt: skip


def test_summary_and_timeline_say_what_is_outside_the_clip() -> None:
    analysis = _analysis()
    assert analysis.summary() == [
        "No action (fight sounds or kill text) inside the clip.",
        "Action continues 3 s after the clip ends.",
        "No kill evidence inside the clip.",
    ]
    text = describe(analysis)
    assert "Clip 0: now 24:30-24:53 (23 s); analysed 24:10-25:13" in text
    assert text.index("CLIP END") < text.index("[24:56 | 1496 s] gunfire")
    assert '[25:00 | 1500 s] text "KILLED BY HUSH" | SCENE ENDS' in text


def test_clip_never_crosses_a_scene_end() -> None:
    analysis = _analysis(1480.0, 1512.0)
    # More action before the end at 25:00: the clip ends there.
    assert cut_at_scene_end(1480.0, 1512.0, analysis) == (1480.0, 1500.0)
    quiet_before = ClipAnalysis(**{**analysis.__dict__, "actions": [1505.0, 1508.0]})
    assert cut_at_scene_end(1480.0, 1512.0, quiet_before) == (1500.0, 1512.0)


def test_ocr_times_are_thinned() -> None:
    assert len(ocr_times(0.0, 200.0)) == 24
    assert ocr_times(10.0, 22.0) == [10.0, 14.0, 18.0]


def test_analyse_uses_the_readers() -> None:
    seen: dict[str, Any] = {}

    def screens(zone_start: float, length: float) -> list[tuple[str, float]]:
        seen["zone"] = (zone_start, length)
        return [("gameplay", 0.1)] * 40

    readers = VideoReaders(
        screens=screens,
        text=lambda times: ScreenText(frames={f"{times[0]:g}": ["VICTORY"]}),
        frame=lambda t: b"jpeg" if t < 100 else None,
    )
    analysis = analyse(3, 50.0, 70.0, 95.0, events=None, words=[], readers=readers)
    # REVIEW_ZONE_S (45 s, D-074) on both sides, clamped to the 95 s video.
    assert seen["zone"] == (5.0, 90.0)
    assert [label for label, _ in analysis.frames] == ["start", "1/3", "2/3", "end", "after end"]
    assert analysis.scene_ends[0][1] == '"VICTORY" on screen'
    assert analysis.actions == [5.0]  # the first OCR frame, at the zone start


def test_images_follow_the_text_as_data_urls() -> None:
    assert user_content("hi", []) == "hi"
    parts = user_content("hi", [b"\xff\xd8"])
    assert isinstance(parts, list)
    assert parts[0] == {"type": "text", "text": "hi"}
    assert parts[1]["image_url"]["url"] == "data:image/jpeg;base64,/9g="


def draft(start: float, title: str = "Draft") -> SelectionClip:
    return SelectionClip(
        start=start, end=start + 30, title=title, youtube_title=title,
        youtube_description="d", hashtags=["#a", "#b", "#c"], linkedin_post="p",
        reason="r", score=0.5,
    )  # fmt: skip


def reviewer(clip_id: int, start: float, end: float) -> ClipAnalysis:
    scene = [(start + 15, 'said "new game"')] if clip_id == 1 else []
    return ClipAnalysis(
        id=clip_id, start=start, end=end, zone_start=start - 20, zone_end=end + 20,
        rows=[], scene_ends=scene, actions=[start + 5, start + 8],
        frames=[("start", b"jpeg"), ("end", b"jpeg")],
    )  # fmt: skip


class ReviewLlm:
    def __init__(self, verdicts: list[ReviewClip], images_fail: bool = False) -> None:
        self.verdicts = verdicts
        self.images_fail = images_fail
        self.calls: list[tuple[str, int]] = []

    def complete_json(
        self, system: str, user: str, schema: object, temperature: float, images: Any = ()
    ) -> object:
        if schema is TitleAnswer:
            return TitleAnswer(clips=[TitleText(id=0, title="Fallback text")])
        assert schema is ReviewAnswer
        self.calls.append((user, len(images)))
        if images and self.images_fail:
            raise AppError(ErrorCode.LLM_BAD_RESPONSE, "no image input")
        return ReviewAnswer(clips=self.verdicts)


def test_review_keeps_fixes_and_drops() -> None:
    drafts = [draft(100), draft(300), draft(500), draft(700)]
    verdicts = [
        ReviewClip(id=0, keep=False, problem="nothing happens"),
        ReviewClip(id=2, start=490.0, end=525.0, title="Look at that clutch", score=0.9),
        ReviewClip(id=1, start=300.0, end=330.0, title="New game chaos", score=0.6),
    ]
    llm = ReviewLlm(verdicts)
    kept = review_clips(drafts, 3, FACTS, None, llm, reviewer)  # type: ignore[arg-type]
    assert [c.title for c in kept] == ["Look at that clutch", "New game chaos", "Draft"]
    # The code owns the edges: the action is at 505 s, so the start moves to 500 s (5 s
    # before it, and 25 s are kept).
    assert (kept[0].start, kept[0].end) == (500.0, 525.0)
    # Draft 1 crossed "new game" at 315 s with more action before it: cut there.
    assert (kept[1].start, kept[1].end) == (300.0, 315.0) or kept[1].end <= 315.0
    assert kept[2].start == 700.0  # not mentioned: fills the last place as it was
    assert all(c.start != 100.0 for c in kept)  # dropped
    assert llm.calls[0][1] == 8 and "Images: start, end" in llm.calls[0][0]


def test_review_retries_without_images_then_falls_back() -> None:
    llm = ReviewLlm([ReviewClip(id=0, title="Fine")], images_fail=True)
    kept = review_clips([draft(100)], 1, FACTS, None, llm, reviewer)  # type: ignore[arg-type]
    assert [n for _, n in llm.calls] == [2, 0]
    assert "Images:" not in llm.calls[1][0]
    assert kept[0].title == "Fine"

    class Down:
        def complete_json(self, *_a: Any, **_k: Any) -> object:
            raise AppError(ErrorCode.LLM_RATE_LIMITED, "slow down")

    drafts = [draft(100), draft(300)]
    assert review_clips(drafts, 1, FACTS, None, Down(), reviewer) == drafts[:1]  # type: ignore[arg-type]


def test_round_one_drafts_twice_as_many(tmp_path: Path) -> None:
    assert draft_count(5, None) == 5
    assert draft_count(5, reviewer) == 10
    assert draft_count(3, reviewer) == 6
    words = [Word(text=f"w{i}", start=float(i), end=float(i) + 0.8) for i in range(1500)]
    transcript = TranscriptFile(
        language="en", spans=[(0.0, 1500.0)],
        segments=[Segment(start=0.0, end=1500.0, text="words", words=words)],
    )  # fmt: skip
    candidates = [
        Candidate(peak_t=t + 25, start=t, end=t + 60, score=0.5, signals=SignalScores(audio=0.5))
        for t in (100.0, 300.0, 500.0)
    ]
    systems: list[str] = []

    class Llm:
        def complete_json(
            self, system: str, user: str, schema: object, *_a: Any, **_k: Any
        ) -> object:
            if schema is SelectionAnswer:
                systems.append(system)
                return SelectionAnswer(clips=[draft_answer(0, 0.9), draft_answer(1, 0.5)])
            if schema is ReviewAnswer:
                return ReviewAnswer(clips=[])
            return TitleAnswer(clips=[])

    result = run_select(
        tmp_path, FACTS, candidates, transcript, count=2, extended=False,
        client=Llm(), reviewer=reviewer,  # type: ignore[arg-type]
    )  # fmt: skip
    assert "up to 4 moments" in systems[0]
    # D-071, D-081: the 0.5 draft is under the bar; it fills the floor, marked as such.
    assert [(c.llm_score, c.verdict) for c in result.clips] == [
        (0.9, "not mentioned by reviewer"),
        (0.5, BELOW_BAR),
    ]


def test_the_trace_records_the_review_and_the_bar(tmp_path: Path) -> None:
    """D-082: each draft's verdict and the quality bar's outcome are recorded, including the
    draft the reviewer dropped."""
    words = [Word(text=f"w{i}", start=float(i), end=float(i) + 0.8) for i in range(1500)]
    transcript = TranscriptFile(
        language="en", spans=[(0.0, 1500.0)],
        segments=[Segment(start=0.0, end=1500.0, text="words", words=words)],
    )  # fmt: skip
    candidates = [
        Candidate(peak_t=t + 25, start=t, end=t + 60, score=0.5, signals=SignalScores(audio=0.5))
        for t in (100.0, 300.0, 500.0)
    ]

    class Llm:
        def complete_json(
            self, system: str, user: str, schema: object, *_a: Any, **_k: Any
        ) -> object:
            if schema is SelectionAnswer:
                return SelectionAnswer(
                    clips=[draft_answer(0, 0.9), draft_answer(1, 0.8), draft_answer(2, 0.4)]
                )
            if schema is ReviewAnswer:
                return ReviewAnswer(clips=[ReviewClip(id=1, keep=False, problem="menus")])
            return TitleAnswer(clips=[])

    result = run_select(
        tmp_path, FACTS, candidates, transcript, count=2, extended=False,
        client=Llm(), reviewer=reviewer,  # type: ignore[arg-type]
    )  # fmt: skip
    [run] = load_trace(tmp_path).runs
    assert run.origin == "first run"
    assert [(d.score, d.note) for d in run.drafts] == [
        (0.9, "prompt id 0"), (0.8, "prompt id 1"), (0.4, "prompt id 2"),
    ]  # fmt: skip
    assert len(run.pool) == 3
    assert sorted(r.note for r in run.review) == [
        "dropped by reviewer; not used",
        "not mentioned by reviewer; not used",
        "not mentioned by reviewer; passed the bar",
    ]
    assert [(c.start, c.end) for c in run.chosen] == [(c.start, c.end) for c in result.clips]


def draft_answer(candidate: int, score: float) -> LlmClip:
    start = 100.0 + 200 * candidate
    return LlmClip.model_validate({
        "candidate_id": candidate, "start": start + 5, "end": start + 45, "title": "A draft",
        "youtube_title": "A draft", "youtube_description": "d", "hashtags": ["#a", "#b", "#c"],
        "linkedin_post": "p", "reason": "r", "score": score,
    })  # fmt: skip


@pytest.mark.parametrize("value", ["kda", "LOADOUT"])
def test_the_in_round_scoreboard_is_not_a_scene_end(value: str) -> None:
    # TAB shows "KDA" and "LOADOUT" mid-round (owner's video, 10:05 and 20:54).
    rows = [Row(t=0.0), Row(t=2.0, text=[value])]
    assert scene_ends(rows) == []


@pytest.mark.parametrize("value", ["ROUND22", "MATCHPOINT", "PRESSTO BUY", "KILLEDBY HUSH"])
def test_round_words_without_spaces_end_a_scene(value: str) -> None:
    # Real OCR readings from the owner's video, spaces dropped.
    rows = [Row(t=0.0), Row(t=2.0, text=[value])]
    assert scene_ends(rows)[0][0] == 2.0


def test_auto_fix_moves_to_the_action_and_includes_the_payoff() -> None:
    # The owner's first clip: quiet 24:30-24:53, gunfire 24:56-24:58, death screen 25:00.
    analysis = _analysis(1470.0, 1493.0)
    clip = draft(1470.0).model_copy(update={"end": 1493.0})
    fixed = auto_fixed(clip, analysis)
    # Through the gunfire to the "KILLED BY" payoff, plus a 3 s reaction.
    assert fixed.end == 1503.0
    assert fixed.start == 1470.0


def test_unusable_review_times_fall_back_to_the_auto_fix() -> None:
    # A real answer came back with times the backend could not place: all 5 kept clips were
    # lost and the video got none. Now the draft is kept with the automatic fixes.
    verdicts = [ReviewClip(id=0, start=5.0, end=30.0, title="Wait for it", score=0.9)]
    llm = ReviewLlm(verdicts)
    kept = review_clips([draft(100)], 1, FACTS, None, llm, reviewer)  # type: ignore[arg-type]
    assert len(kept) == 1
    assert kept[0].title == "Wait for it"
    assert kept[0].start >= 80.0


def test_never_zero_clips_when_the_reviewer_drops_everything() -> None:
    verdicts = [ReviewClip(id=0, keep=False), ReviewClip(id=1, keep=False)]
    kept = review_clips([draft(100), draft(300)], 1, FACTS, None, ReviewLlm(verdicts), reviewer)  # type: ignore[arg-type]
    assert len(kept) == 1


def test_split_banner_pieces_end_a_scene() -> None:
    # OCR read the buy banner as two items on the owner's video.
    rows = [Row(t=0.0), Row(t=2.0, text=["LAST ROUND BEFORESWAP", "PRESS", "TOBUY"])]
    assert scene_ends(rows) == [(2.0, '"PRESS TOBUY" on screen')]


def test_kill_evidence_from_speech_and_screen() -> None:
    rows = [
        Row(t=0.0, speech="I catch all three, but watching it back"),
        Row(t=2.0, text=["SPIKE CARRIER KILLED"]),
        Row(t=4.0, speech="skill issue honestly"),
    ]
    found = kill_evidence(rows)
    assert [t for t, _ in found] == [0.0, 2.0]
    assert "catch all three" in found[0][1]


def _rows(dull_until: float, end: float) -> list[Row]:
    return [Row(t=float(t), dull=0.8 if t < dull_until else 0.1) for t in range(0, int(end), 2)]


def test_auto_fix_skips_an_opening_scoreboard() -> None:
    analysis = ClipAnalysis(
        id=0, start=100.0, end=150.0, zone_start=80.0, zone_end=170.0,
        rows=_rows(106.0, 170.0)[40:], scene_ends=[], actions=[110.0, 120.0],
    )  # fmt: skip
    fixed = auto_fixed(draft(100.0).model_copy(update={"end": 150.0}), analysis)
    assert fixed.start == 106.0


def test_auto_fix_keeps_25_s_of_talk_before_late_action() -> None:
    # A 60 s talk-over clip with its only kill at the end was cut to 13 s before.
    analysis = ClipAnalysis(
        id=0, start=351.0, end=411.0, zone_start=331.0, zone_end=431.0,
        rows=[], scene_ends=[], actions=[401.0, 403.0],
    )  # fmt: skip
    fixed = auto_fixed(draft(351.0).model_copy(update={"end": 411.0}), analysis)
    assert (fixed.start, fixed.end) == (386.0, 411.0)


def test_a_reviewed_draft_is_not_added_again_with_its_raw_times() -> None:
    """D-074: the critic dropped the reviewed clip and the raw draft came back instead."""
    verdicts = [ReviewClip(id=0, start=105.0, end=128.0, title="Reviewed", score=0.9)]
    entries = review_pool([draft(100)], 1, FACTS, None, ReviewLlm(verdicts), reviewer)  # type: ignore[arg-type]
    assert [(entry.tier, entry.clip.title) for entry in entries] == [(0, "Reviewed")]


def test_the_transcript_is_widened_around_the_drafts_before_the_review(tmp_path: Path) -> None:
    """D-074: the review sees what is said REVIEW_ZONE_S around each draft."""
    words = [Word(text=f"w{i}", start=float(i), end=float(i) + 0.8) for i in range(1500)]
    transcript = TranscriptFile(
        language="en", spans=[(0.0, 1500.0)],
        segments=[Segment(start=0.0, end=1500.0, text="words", words=words)],
    )  # fmt: skip
    candidates = [
        Candidate(peak_t=125.0, start=100.0, end=160.0, score=0.5, signals=SignalScores(audio=0.5))
    ]
    asked: list[list[tuple[float, float]]] = []

    def widen(zones: list[tuple[float, float]]) -> TranscriptFile:
        asked.append(zones)
        return transcript

    class Llm:
        def complete_json(
            self, system: str, user: str, schema: object, *_a: Any, **_k: Any
        ) -> object:
            if schema is SelectionAnswer:
                return SelectionAnswer(clips=[draft_answer(0, 0.9)])
            if schema is ReviewAnswer:
                return ReviewAnswer(clips=[])
            return TitleAnswer(clips=[])

    result = run_select(
        tmp_path, FACTS, candidates, transcript, count=1, extended=False,
        client=Llm(), reviewer=reviewer, widen=widen,  # type: ignore[arg-type]
    )  # fmt: skip
    [[(low, high)]] = asked
    clip_start, clip_end = 105.0, 145.0
    assert low <= clip_start - 40 and high >= clip_end + 40
    assert len(result.clips) == 1
