from pathlib import Path
from typing import Any

from app.core.errors import AppError, ErrorCode
from app.llm.schemas import ScanAnswer, ScanRaw
from app.pipeline.sound import SoundEvents
from app.pipeline.transcribe import Segment, TranscriptFile, Word
from app.pipeline.transcript_scan import (
    SCAN_FILE_NAME,
    ScanInputs,
    chunk_ranges,
    run_scan,
    timeline_lines,
)
from app.sources.base import ChatMessage


def _transcript(*lines: tuple[float, str]) -> TranscriptFile:
    segments = [
        Segment(start=t, end=t + 2, text=text, words=[Word(text=text, start=t, end=t + 1)])
        for t, text in lines
    ]
    return TranscriptFile(language="hi", spans=[(0.0, 1500.0)], segments=segments)


class FakeClient:
    def __init__(self, answers: list[ScanAnswer | AppError]) -> None:
        self.answers = answers
        self.users: list[str] = []

    def complete_json(self, system: str, user: str, schema: Any, temperature: float) -> Any:
        self.users.append(user)
        answer = self.answers.pop(0)
        if isinstance(answer, AppError):
            raise answer
        return answer


def test_chunks_overlap_and_a_short_tail_joins_the_last() -> None:
    ranges = chunk_ranges(1300.0)
    assert ranges[0] == (0.0, 600.0)
    assert ranges[1][0] < 600.0  # overlap
    assert ranges[-1][1] == 1300.0
    assert all(end - start >= 60 for start, end in ranges)


def test_the_timeline_mixes_speech_sounds_and_chat() -> None:
    events = SoundEvents(window_s=2, windows=[{}] * 5 + [{"laughter": 0.9}] + [{}] * 20)
    chat = [ChatMessage(t=12.0 + i * 0.1, text="LOL") for i in range(8)]
    lines = timeline_lines(
        _transcript((9.0, "Bhai yeh dekho")), ScanInputs(events=events, chat=chat), 0, 30
    )
    text = "\n".join(lines)
    assert "[00:09 | 9 s] Bhai yeh dekho" in text
    assert "heard: laughter" in text
    assert "chat: 8 messages" in text


def test_answers_are_saved_and_never_asked_again(tmp_path: Path) -> None:
    transcript = _transcript((30.0, "watch this"), (700.0, "next part"))
    good = ScanAnswer(moments=[ScanRaw(start=20, end=70, score=0.8, kind="funny", why="x"),
                               ScanRaw(start=100, end=110, score=0.1)])  # fmt: skip
    failed = AppError(ErrorCode.LLM_RATE_LIMITED, "slow down")
    client = FakeClient([good, failed])
    moments = run_scan(tmp_path, transcript, 1000.0, "GTA", client, ScanInputs())  # type: ignore[arg-type]
    # The weak moment is under the bar; the failed chunk is skipped for now.
    assert [(m.start, m.end, m.kind) for m in moments] == [(20.0, 70.0, "funny")]
    assert (tmp_path / SCAN_FILE_NAME).is_file()
    again = FakeClient([ScanAnswer(moments=[])])
    run_scan(tmp_path, transcript, 1000.0, "GTA", again, ScanInputs())  # type: ignore[arg-type]
    # Only the chunk that failed is asked again.
    assert len(again.users) == 1 and "This stretch: 540" in again.users[0]
