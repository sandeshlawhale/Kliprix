"""Select stage: validation and repair of LLM clips, the quality bar (D-071), and
selection.json."""

from pathlib import Path

from app.config import AUTO_CLIP_MIN_S, CLIP_QUALITY_MIN, SPEECH_FLOOR
from app.core.errors import AppError, ErrorCode
from app.llm.schemas import CritiqueAnswer, LlmClip, SelectionAnswer, TitleAnswer, TitleText
from app.pipeline.candidates import Candidate, SignalScores
from app.pipeline.context.strategies import GENERIC
from app.pipeline.select import (
    BELOW_BAR,
    SELECTION_FILE_NAME,
    Evidence,
    SelectionClip,
    VideoFacts,
    all_words,
    ask_drafts,
    build_selection,
    clean_hashtags,
    clean_title,
    fit_window,
    load_cached,
    prompt_candidates,
    rank_by_speech,
    repair_clip,
    run_select,
    select_more,
    truncate_words,
    with_context,
    with_floor,
    write_titles,
)
from app.pipeline.selection_trace import SELECTION_TRACE_FILE_NAME, TraceRun, load_trace
from app.pipeline.sound import SoundEvents
from app.pipeline.transcribe import Segment, TranscriptFile, Word
from app.sources.base import ChatMessage

FACTS = VideoFacts(title="My Stream", channel="Chan", duration_s=1000.0)


def cand(start: float, score: float = 0.5) -> Candidate:
    return Candidate(
        peak_t=start + 25,
        start=start,
        end=start + 60,
        score=score,
        signals=SignalScores(audio=0.5, motion=0.25),
    )


CANDIDATES = [cand(100, 0.9), cand(300, 0.8), cand(500, 0.7), cand(700, 0.6), cand(900, 0.5)]


def transcript() -> TranscriptFile:
    words = [Word(text=f"w{i}", start=float(i), end=float(i) + 0.8) for i in range(0, 1000, 1)]
    segments = [
        Segment(start=float(s), end=float(s + 10), text="line", words=words[s : s + 10])
        for s in range(0, 1000, 10)
    ]
    return TranscriptFile(language="en", spans=[(0.0, 1000.0)], segments=segments)


def llm(**fields: object) -> LlmClip:
    base: dict[str, object] = {
        "candidate_id": 0,
        "start": 110.0,
        "end": 150.0,
        "title": "Nice play",
        "youtube_title": "Nice play #shorts",
        "youtube_description": "desc",
        "hashtags": ["#gaming", "#fun", "#shorts"],
        "linkedin_post": "post",
        "reason": "why",
        "score": 0.9,
    }
    base.update(fields)
    return LlmClip.model_validate(base)


def test_valid_clip_is_kept_with_snapped_times() -> None:
    answer = SelectionAnswer(clips=[llm(start=110.3, end=150.5)])
    result = build_selection(answer, CANDIDATES, FACTS, transcript(), 1, extended=False)
    clip = result.clips[0]
    # No sentence edge near (no punctuation, 0.2 s gaps), so word edges: 110.3 is inside w110
    # (110.0-110.8) and 150.5 inside w150 (-150.8). Then 0.15 s / 0.25 s of room, but never
    # into w109 (ends 109.8) or w151 (starts 151.0).
    assert (clip.start, clip.end) == (109.85, 151.0)
    assert clip.title == "Nice play"


def test_too_long_clip_is_trimmed_to_sixty_in_standard_mode() -> None:
    answer = SelectionAnswer(clips=[llm(start=100.0, end=185.0, needs_extended=True)])
    clip = build_selection(answer, CANDIDATES, FACTS, None, 1, extended=False).clips[0]
    assert clip.end - clip.start == 60.0
    assert not clip.needs_extended


def test_extended_clip_allowed_up_to_ninety() -> None:
    answer = SelectionAnswer(clips=[llm(start=100.0, end=180.0, needs_extended=True)])
    clip = build_selection(answer, CANDIDATES, FACTS, None, 1, extended=True).clips[0]
    assert clip.end - clip.start == 80.0
    assert clip.needs_extended


def test_short_clip_is_extended_to_fifteen() -> None:
    # D-035: 15 s is enough for a quick moment; shorter ones grow to 15 s.
    answer = SelectionAnswer(clips=[llm(start=120.0, end=130.0)])
    clip = build_selection(answer, CANDIDATES, FACTS, None, 1, extended=False).clips[0]
    assert clip.end - clip.start == 15.0


def test_a_twenty_second_moment_stays_twenty_seconds() -> None:
    answer = SelectionAnswer(clips=[llm(start=120.0, end=140.0)])
    clip = build_selection(answer, CANDIDATES, FACTS, None, 1, extended=False).clips[0]
    assert clip.end - clip.start == 20.0


def test_most_important_clip_comes_first_with_its_category() -> None:
    answer = SelectionAnswer(
        clips=[
            llm(candidate_id=0, start=100.0, end=130.0, score=0.5),
            llm(candidate_id=4, start=880.0, end=910.0, score=0.9).model_copy(
                update={"category": "funny", "reason": "He falls off the chair."}
            ),
        ]
    )
    clips = build_selection(answer, CANDIDATES, FACTS, None, 2, extended=True).clips
    assert clips[0].start >= 870.0
    assert clips[0].reason == "Funny: He falls off the chair."


def test_times_clamped_to_candidate_region_and_video() -> None:
    answer = SelectionAnswer(clips=[llm(candidate_id=4, start=880.0, end=1100.0)])
    clip = build_selection(answer, CANDIDATES, FACTS, None, 1, extended=False).clips[0]
    assert clip.end <= 1000.0
    assert clip.start >= 870.0


def test_overlapping_and_close_clips_are_dropped_and_not_filled() -> None:
    answer = SelectionAnswer(
        clips=[
            llm(start=100.0, end=150.0, score=0.9),
            llm(start=140.0, end=190.0, score=0.8),  # overlaps
            llm(candidate_id=None, start=170.0, end=210.0, score=0.7),  # gap < 30 s
        ]
    )
    result = build_selection(answer, CANDIDATES, FACTS, None, 3, extended=False)
    # D-071: open slots stay open; no clip is made from a candidate the LLM did not choose.
    assert len(result.clips) == 1
    assert result.clips[0].from_llm


def test_times_that_miss_the_named_candidate_use_its_window() -> None:
    """D-073: a real answer gave 16645 s in a 10454 s video for a candidate it named."""
    answer = SelectionAnswer(
        clips=[
            llm(candidate_id=1, start=16645.0, end=16715.0),
            llm(candidate_id=None, start=16645.0, end=16715.0),  # nothing to fall back on
        ]
    )
    result = build_selection(answer, CANDIDATES, FACTS, None, 3, extended=False)
    assert [(clip.start, clip.end) for clip in result.clips] == [(300.0, 360.0)]


def test_no_clips_when_llm_returns_nothing() -> None:
    result = build_selection(SelectionAnswer(clips=[]), CANDIDATES, FACTS, transcript(), 5, False)
    assert result.clips == []


def test_never_more_than_requested() -> None:
    answer = SelectionAnswer(clips=[llm(candidate_id=i, start=c.start, end=c.end) for i, c in
                                    enumerate(CANDIDATES)])  # fmt: skip
    assert len(build_selection(answer, CANDIDATES, FACTS, None, 2, False).clips) == 2


def test_text_repairs() -> None:
    assert clean_title('"An Absolutely Insane Clutch Play In The Final Round 😂"') == (
        "An Absolutely Insane Clutch Play In The"
    )
    assert len(clean_title("x" * 80)) == 40
    assert clean_hashtags(["gaming", "#Funny Clips", "#", "#gaming", "#a b"]) == [
        "#gaming",
        "#FunnyClips",
        "#ab",
    ]
    assert clean_hashtags(["#one"]) == ["#one", "#shorts", "#highlights"]
    assert len(clean_hashtags([f"#t{i}" for i in range(10)])) == 6
    assert truncate_words("hello wonderful world", 12) == "hello"


def test_fit_window_rejects_impossible() -> None:
    assert fit_window(990.0, 980.0, 1000.0, 60.0, []) is None
    assert fit_window(0.0, 5.0, 10.0, 60.0, []) is None


def sentences(starts: list[float], words_each: int = 8) -> list[Word]:
    """Sentences of `words_each` words, 0.5 s apart, ending with a full stop at each start in
    `starts`, with no pause between sentences (only the punctuation ends them)."""
    words: list[Word] = []
    for first in starts:
        for i in range(words_each):
            text = f"s{int(first)}w{i}" + ("." if i == words_each - 1 else "")
            words.append(Word(text=text, start=first + i * 0.5, end=first + i * 0.5 + 0.4))
    return words


def test_fit_window_snaps_to_whole_sentences() -> None:
    # Sentences start every 4 s: 100, 104, ... each ends 3.9 s later.
    words = sentences([100.0 + 4 * k for k in range(30)])
    # Starts mid-sentence (106.2) and ends mid-sentence (141.3).
    window = fit_window(106.2, 141.3, 1000.0, 60.0, words)
    assert window is not None
    start, end = window
    # Nearest sentence start is 108.0 (not 104.0); nearest end is 139.9 (not 143.9).
    assert start == 108.0 - 0.1  # room up to the previous word's end (107.9)
    assert end == 139.9 + 0.1  # room up to the next sentence's first word (140.0)


def test_fit_window_trims_long_clips_at_a_sentence_end() -> None:
    words = sentences([100.0 + 4 * k for k in range(40)])
    window = fit_window(100.0, 185.0, 1000.0, 60.0, words)
    assert window is not None
    start, end = window
    # The last sentence end that fits in 60 s from 100.0 is 159.9 (sentence at 156); room
    # around it would pass 60 s, so none is added.
    assert (start, end) == (100.0, 159.9)


def test_fit_window_grows_short_clips_to_a_sentence_end() -> None:
    words = sentences([100.0 + 4 * k for k in range(40)])
    window = fit_window(100.0, 108.0, 1000.0, 60.0, words)
    assert window is not None
    # The first sentence end at least 15 s after 100.0 is 115.9 (sentence at 112).
    assert window[1] == 115.9 + 0.1


def test_rank_by_speech_demotes_silent_windows() -> None:
    talk = cand(100, 0.6)
    silent = cand(300, 0.9)  # the intro screen: top signals, nobody talking
    words = [Word(text="hi", start=100.0 + i * 0.5, end=100.0 + i * 0.5 + 0.3) for i in range(120)]
    ranked = rank_by_speech([silent, talk], words + sentences([500.0], 60))
    assert [c.start for c in ranked] == [100.0, 300.0]
    assert ranked[0].signals.speech == 1.0
    assert ranked[1].signals.speech == 0.0
    assert ranked[1].score == round(0.9 * SPEECH_FLOOR, 3)


def test_rank_by_speech_keeps_videos_without_speech() -> None:
    few = [Word(text="oh", start=110.0, end=110.3)]
    ranked = rank_by_speech([cand(300, 0.9), cand(100, 0.6)], few)
    assert [(c.start, c.score, c.signals.speech) for c in ranked] == [
        (300.0, 0.9, None),
        (100.0, 0.6, None),
    ]


def test_clips_already_made_block_new_ones() -> None:
    # A clip exists at 300-360: candidate 1 (300-360) and anything within 30 s are refused.
    answer = SelectionAnswer(clips=[llm(candidate_id=1, start=310.0, end=350.0)])
    result = build_selection(answer, CANDIDATES, FACTS, None, 2, False, taken=[(300.0, 360.0)])
    assert result.clips == []


def test_select_more_lists_clips_already_made() -> None:
    fake = FakeClient(SelectionAnswer(clips=[]))
    clips = select_more(
        FACTS, CANDIDATES, None, [(300.0, 360.0)], count=1, extended=False,
        client=fake,  # type: ignore[arg-type]
    )  # fmt: skip
    assert fake.calls == 1
    assert "Clips already made (do not repeat these moments): 05:00-06:00" in fake.last_user
    assert clips == []
    assert select_more(FACTS, [], None, [], count=1, extended=False, client=fake) == []  # type: ignore[arg-type]
    assert fake.calls == 1


class FakeClient:
    """Answers the selection call with `answer`, the title step (D-043) with a title per
    clip (or fails it when `titles_fail`) and the final check (D-083) with no verdict."""

    def __init__(self, answer: SelectionAnswer, titles_fail: bool = False) -> None:
        self.answer = answer
        self.titles_fail = titles_fail
        self.calls = 0
        self.title_calls = 0
        self.check_calls = 0
        self.last_user = ""
        self.last_title_user = ""

    def complete_json(self, system: str, user: str, schema: object, temperature: float) -> object:
        assert temperature == 0.3
        if schema is CritiqueAnswer:
            self.check_calls += 1
            return CritiqueAnswer(clips=[])
        if schema is TitleAnswer:
            self.title_calls += 1
            self.last_title_user = user
            if self.titles_fail:
                raise AppError(ErrorCode.LLM_RATE_LIMITED, "slow down")
            ids = [int(line.split()[1].rstrip(":")) for line in user.splitlines()
                   if line.startswith("Clip ")]  # fmt: skip
            return TitleAnswer(
                clips=[
                    TitleText(id=i, title=f"Look at that play {i}", hashtags=["#gaming"])
                    for i in ids
                ]
            )
        self.calls += 1
        self.last_user = user
        assert "Candidate 0" in user
        return self.answer


def hand_picked(start: float) -> SelectionClip:
    return SelectionClip(
        start=start, end=start + 30, title=f"Highlight at {start:.0f}", youtube_title="",
        youtube_description="", hashtags=[], linkedin_post="", reason="Picked by hand.",
        score=1.0, from_llm=False,
    )  # fmt: skip


def test_title_step_writes_text_for_clips_without_llm_text_only() -> None:
    fake = FakeClient(SelectionAnswer(clips=[]))
    written = run_select_clips(FakeClient(SelectionAnswer(clips=[llm()])), count=1)[0]
    clips = write_titles([written, hand_picked(300)], FACTS, transcript(), Evidence(), fake)  # type: ignore[arg-type]
    assert fake.title_calls == 1
    assert [c.title for c in clips] == ["Nice play", "Look at that play 1"]
    assert all(c.from_llm for c in clips)
    assert "Clip 1:" in fake.last_title_user and "Clip 0:" not in fake.last_title_user


def test_title_step_failure_keeps_plain_titles() -> None:
    fake = FakeClient(SelectionAnswer(clips=[]), titles_fail=True)
    clips = write_titles([hand_picked(300)], FACTS, transcript(), Evidence(), fake)  # type: ignore[arg-type]
    assert [(c.title, c.from_llm) for c in clips] == [("Highlight at 300", False)]


def test_no_title_call_when_the_llm_wrote_every_clip() -> None:
    fake = FakeClient(SelectionAnswer(clips=[llm()]))
    run_select_clips(fake, count=1)
    assert fake.title_calls == 0


def test_quality_bar_keeps_clips_that_pass_and_fills_to_the_floor() -> None:
    """D-071, D-081: clips that pass come first; under CLIP_FLOOR passing clips, the best
    other clip scored at least CLIP_FLOOR_SCORE_MIN is added, marked below the bar."""
    answer = SelectionAnswer(
        clips=[
            llm(candidate_id=0, start=110.0, end=150.0, score=0.95, title="Great one"),
            llm(candidate_id=2, start=510.0, end=550.0, score=CLIP_QUALITY_MIN - 0.05,
                title="Weak one"),
            llm(candidate_id=3, start=710.0, end=750.0, score=CLIP_QUALITY_MIN, title="Just ok"),
        ]
    )  # fmt: skip
    fake = FakeClient(answer)
    clips = run_select_clips(fake, count=5)
    assert [c.title for c in clips] == ["Great one", "Just ok", "Weak one"]
    assert [c.llm_score for c in clips] == [0.95, CLIP_QUALITY_MIN, CLIP_QUALITY_MIN - 0.05]
    assert [c.verdict for c in clips] == ["no review", "no review", BELOW_BAR]
    assert fake.title_calls == 0


def test_quality_bar_may_leave_no_clip() -> None:
    fake = FakeClient(SelectionAnswer(clips=[llm(score=0.3)]))
    assert run_select_clips(fake, count=3) == []


def run_select_clips(fake: FakeClient, count: int) -> list[SelectionClip]:
    return select_more(
        FACTS, CANDIDATES, transcript(), [], count=count, extended=False,
        client=fake,  # type: ignore[arg-type]
    )  # fmt: skip


def test_prompt_shows_the_evidence() -> None:
    events = SoundEvents(window_s=2, windows=[{} for _ in range(60)] + [{"gunfire": 0.8}] * 3)
    chat = [ChatMessage(t=130.0, text="LMAO"), ChatMessage(t=131.0, text="hi"),
            ChatMessage(t=132.0, text="lmao")]  # fmt: skip
    led = cand(100).model_copy(
        update={"screen": {"gameplay": 0.9, "menu": 0.1}, "reaction_t": 130.0, "cause_t": 120.0}
    )
    [block] = prompt_candidates([led], transcript(), Evidence(None, events, chat))
    assert "On screen: gameplay 90%" in block.facts
    assert "Sounds: 02:00 gunfire" in block.facts
    assert any("Chat reacts at 02:10 (laugh 2)" in f and "02:00" in f for f in block.facts)
    assert block.chat == ["LMAO", "hi"]  # reactions first, "lmao" repeats "LMAO"


def test_run_select_writes_and_caches(tmp_path: Path) -> None:
    fake = FakeClient(SelectionAnswer(clips=[llm()]))
    result = run_select(
        tmp_path, FACTS, CANDIDATES, transcript(), count=2, extended=False,
        client=fake,  # type: ignore[arg-type]
    )  # fmt: skip
    assert (tmp_path / SELECTION_FILE_NAME).is_file()
    assert load_cached(tmp_path) == result
    again = run_select(
        tmp_path, FACTS, CANDIDATES, transcript(), count=2, extended=False,
        client=fake,  # type: ignore[arg-type]
    )  # fmt: skip
    assert again == result
    assert fake.calls == 1
    # D-082: one traced run; the cached second call adds none.
    [run] = load_trace(tmp_path).runs
    assert run.origin == "first run"
    assert [(d.start, d.end, d.score) for d in run.drafts] == [(110.0, 150.0, 0.9)]
    assert [r.note for r in run.review] == ["no review; passed the bar"]
    assert [(c.start, c.end) for c in run.chosen] == [(c.start, c.end) for c in result.clips]


def test_select_more_fills_the_trace_without_writing_it(tmp_path: Path) -> None:
    """D-082: the bar's outcome per draft (passed, used to reach the floor, not used); the
    caller records the run."""
    answer = SelectionAnswer(
        clips=[
            llm(candidate_id=0, start=110.0, end=150.0, score=0.95),
            llm(candidate_id=2, start=510.0, end=550.0, score=0.6),
            llm(candidate_id=3, start=710.0, end=750.0, score=0.3),
        ]
    )
    trace = TraceRun(origin="more clips")
    clips = select_more(
        FACTS, CANDIDATES, transcript(), [], count=5, extended=False,
        client=FakeClient(answer), trace=trace,  # type: ignore[arg-type]
    )  # fmt: skip
    assert len(trace.drafts) == 3 and len(trace.pool) == 3
    assert [(r.score, r.note) for r in trace.review] == [
        (0.95, "no review; passed the bar"),
        (0.6, "no review; used to reach the floor"),
        (0.3, "no review; not used"),
    ]
    assert len(trace.chosen) == len(clips) == 2
    assert not (tmp_path / SELECTION_TRACE_FILE_NAME).exists()


def _sentences(*items: tuple[float, str]) -> list[Word]:
    """Words of timed sentences: each item is (start, "Some words here."), 0.5 s per word."""
    words: list[Word] = []
    for start, text in items:
        for index, token in enumerate(text.split()):
            t = start + index * 0.5
            words.append(Word(text=token, start=t, end=t + 0.4))
    return words


def test_with_context_moves_a_dangling_start_to_the_setup() -> None:
    words = _sentences(
        (100.0, "What do you think about remote work?"),
        (110.0, "So honestly I think it is great."),
        (118.0, "Exactly, and here is why it works."),
    )
    # Starts at "Exactly": back over "So", to the question.
    assert with_context(118.0, 140.0, 60.0, words) == (100.0, 140.0)
    # A clean start stays.
    assert with_context(100.0, 140.0, 60.0, words) == (100.0, 140.0)
    # The maximum length wins.
    assert with_context(118.0, 140.0, 25.0, words) == (118.0, 140.0)
    # Hinglish continuation words count too.
    hinglish = _sentences((10.0, "Kya hua tha wahan?"), (16.0, "Toh maine bola nahi."))
    assert with_context(16.0, 40.0, 60.0, hinglish) == (10.0, 40.0)


def test_llm_clips_may_start_up_to_90_s_before_the_region() -> None:
    raw = llm(candidate_id=1, start=230.0, end=330.0)
    clip = repair_clip(raw, CANDIDATES, FACTS, all_words(transcript()), False)
    assert clip is not None
    assert clip.start < 300.0 - 30.0


def test_chosen_clips_are_at_least_the_auto_minimum() -> None:
    """D-073: a reviewed Valorant kill came out at 12 s; clips the app makes are >= 20 s."""
    fake = FakeClient(SelectionAnswer(clips=[llm(start=110.0, end=122.0)]))
    [clip] = run_select_clips(fake, count=1)
    assert clip.end - clip.start >= AUTO_CLIP_MIN_S - 0.01


class BatchClient:
    """Answers each draft batch with one clip on its first candidate; the second batch's
    answer is unusable."""

    def __init__(self) -> None:
        self.users: list[str] = []

    def complete_json(self, system: str, user: str, schema: object, temperature: float) -> object:
        self.users.append(user)
        if len(self.users) == 2:
            raise AppError(ErrorCode.LLM_BAD_RESPONSE, "garbled")
        first = int(user.split("Candidate ", 1)[1].split(":", 1)[0])
        return SelectionAnswer(clips=[llm(candidate_id=first)])


def test_drafts_come_from_every_batch_of_candidates() -> None:
    """D-080: 25 candidates are asked in 3 batches; ids stay those of the whole list, and a
    batch with an unusable answer is skipped."""
    many = [cand(10.0 + 30 * i) for i in range(25)]
    fake = BatchClient()
    prompts = prompt_candidates(many, transcript())
    answer = ask_drafts(FACTS, prompts, 10, GENERIC, True, fake)  # type: ignore[arg-type]
    assert len(fake.users) == 3
    assert [c.candidate_id for c in answer.clips] == [0, 20]
    assert "Candidate 19:" not in fake.users[0] and "Candidate 9:" in fake.users[0]


def test_a_failure_in_every_batch_is_raised() -> None:
    class Failing:
        def complete_json(self, *args: object) -> object:
            raise AppError(ErrorCode.LLM_BAD_RESPONSE, "garbled")

    try:
        ask_drafts(FACTS, prompt_candidates(CANDIDATES, None), 4, GENERIC, True, Failing())  # type: ignore[arg-type]
    except AppError as error:
        assert error.code is ErrorCode.LLM_BAD_RESPONSE
    else:
        raise AssertionError("expected LLM_BAD_RESPONSE")


def test_floor_fills_only_with_good_enough_clips() -> None:
    def score(x: float) -> float:
        return x

    assert with_floor([0.9], [0.9, 0.6, 0.3, 0.55], 5, score) == [0.9, 0.6, 0.55]
    assert with_floor([0.9, 0.8, 0.75], [0.6], 5, score) == [0.9, 0.8, 0.75]
    # Never more than the clips wanted.
    assert with_floor([], [0.6, 0.55], 1, score) == [0.6]


class DroppingClient(FakeClient):
    """The final check (D-083) says clip 0 is not worth sharing; other clips pass."""

    def complete_json(self, system: str, user: str, schema: object, temperature: float) -> object:
        if schema is CritiqueAnswer:
            self.check_calls += 1
            ids = [int(line.split()[1].rstrip(":")) for line in user.splitlines()
                   if line.startswith("Clip ")]  # fmt: skip
            return CritiqueAnswer.model_validate({"clips": [
                {"id": i, "worth_sharing": i != 0, "setup_ok": True, "payoff_ok": True}
                for i in ids
            ]})  # fmt: skip
        return super().complete_json(system, user, schema, temperature)


def test_a_clip_the_final_check_drops_is_replaced_from_the_reserve() -> None:
    """D-083: the best clip fails the final check; the next best (under the bar, in reserve
    for the floor) is checked and made instead; the trace keeps both decisions."""
    answer = SelectionAnswer(
        clips=[
            llm(candidate_id=0, start=110.0, end=150.0, score=0.95, title="Great one"),
            llm(candidate_id=2, start=510.0, end=550.0, score=0.65, title="Next one"),
            llm(candidate_id=3, start=710.0, end=750.0, score=0.3, title="Weak one"),
        ]
    )
    fake = DroppingClient(answer)
    trace = TraceRun(origin="more clips")
    clips = select_more(
        FACTS, CANDIDATES, transcript(), [], count=1, extended=False,
        client=fake, trace=trace,  # type: ignore[arg-type]
    )  # fmt: skip
    assert [(c.title, c.verdict) for c in clips] == [("Next one", BELOW_BAR)]
    assert fake.check_calls == 2
    assert [r.note for r in trace.review] == [
        "no review; passed the bar",
        "no review; kept in reserve for the floor",
        "no review; not used",
    ]
    assert [c.note for c in trace.checked] == ["dropped: not worth sharing", "passed"]
    assert [(c.start, c.end) for c in trace.chosen] == [(c.start, c.end) for c in clips]
