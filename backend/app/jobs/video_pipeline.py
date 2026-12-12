"""The `video_pipeline` job: inspect → download → chat → audio + motion (in parallel,
D-033) → candidates → transcribe → select → clips (docs/04). Each stage is skipped when its
output is cached, so a restarted job resumes where it stopped. Progress comes from the work
actually done.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from functools import partial
from typing import Any, TypedDict, TypeVar

import numpy as np
from sqlalchemy.orm import Session

from app.config import CHAT_LAG_S, CLIP_MIN_GAP_S
from app.core.errors import AppError, ErrorCode
from app.core.hardware import MemoryInfo, pick_whisper_model
from app.core.metrics import stage_timer
from app.core.proc import CANCEL_POLL_S, CommandCancelledError
from app.core.settings_schema import Settings
from app.db.models import VideoRow
from app.db.repositories import batches as repo
from app.db.repositories.settings import load_settings
from app.jobs.context import JobContext
from app.llm.client import LlmClient
from app.llm.prompts import clock
from app.llm.transliterate import transliterate_words
from app.pipeline.audio import AUDIO_FILE_NAME, ensure_audio_wav, run_audio
from app.pipeline.candidates import Candidate, Found, find_candidates, run_candidates
from app.pipeline.chat import ChatFile, run_chat
from app.pipeline.chat import load_cached as load_chat
from app.pipeline.clip_picks import ClipPick, record_picks
from app.pipeline.context.strategies import GENERIC, detect_strategy
from app.pipeline.download import load_cached as load_download
from app.pipeline.download import max_download_height, run_download
from app.pipeline.highlight_signals import detection_signals
from app.pipeline.hinglish import to_hinglish
from app.pipeline.motion import run_motion
from app.pipeline.parts import is_montage, normalized, words_for
from app.pipeline.review import ClipAnalysis, analyse, video_readers
from app.pipeline.screen import ScreenFile, run_screen
from app.pipeline.screen_text import ScreenText, frame_times, read_frames
from app.pipeline.select import (
    Evidence,
    Reviewer,
    SelectionClip,
    VideoFacts,
    Widen,
    all_words,
    fallback_title,
    run_select,
    select_more,
    words_between,
    write_titles,
)
from app.pipeline.selection_trace import TraceRun, record_run
from app.pipeline.signals import (
    SignalFile,
    estimate_lag,
    load_signal,
    reaction_counts,
    run_chat_signal,
)
from app.pipeline.sound import SoundEvents, run_sound
from app.pipeline.stt_engine import choose_engine
from app.pipeline.transcribe import (
    CaptionLanguage,
    Span,
    SpeechRunner,
    TranscriptFile,
    Word,
    candidate_spans,
    plan_spans,
    run_transcribe,
    uncovered,
    whole_video,
)
from app.pipeline.transcript_clean import readable
from app.pipeline.transcript_scan import ScanInputs, run_scan
from app.sources.base import ChatMessage
from app.sources.registry import resolve

logger = logging.getLogger(__name__)

# Share of the video's progress bar for each stage (end of stage), from measured stage costs.
# D-075: the whole video is transcribed before highlights are found (speech finds moments),
# so transcription takes most of the bar and "candidates" (signals + transcript scan) follows.
PROGRESS_AT = {
    "inspect": 0.01,
    "download": 0.25,
    "chat": 0.26,
    "audio": 0.30,
    "motion": 0.38,
    "transcribe": 0.84,
    "candidates": 0.92,
    "select": 0.99,
    "clips": 1.0,
}
_STAGES = list(PROGRESS_AT)
# Smallest change of the video's progress (0-1) worth saving and sending to the UI.
PROGRESS_STEP = 0.005

# Shown on the Transcribe step (D-030, temporary debug display).
PARAKEET_LABEL = "Parakeet"
PARAKEET_MISSING_NOTE = "Parakeet is not available in this app, so Whisper was used."
MODEL_DOWNLOAD_NOTE = "Downloading the Parakeet speech model (first use, 480 MB):"
# Parakeet errors that fall back to Whisper; anything else (e.g. cancel) is not a fallback.
PARAKEET_FALLBACK_CODES = frozenset(
    {ErrorCode.TRANSCRIBE_FAILED, ErrorCode.MODEL_DOWNLOAD_FAILED, ErrorCode.DISK_FULL}
)


# Sound events (D-041) and screen type (D-040) are optional; without them the video still runs.
SOUND_FAILED_NOTE = (
    "Sound event check skipped (its model could not run), so only loudness was used."
)
SCREEN_TEXT_FAILED_NOTE = "On-screen text was not read (the text reader could not run)."
SCREEN_FAILED_NOTE = "Screen type check skipped (its model could not run), so menus may be clipped."

WHISPER_DEVICE_NAMES = {"cuda": "GPU", "cpu": "CPU"}

# More clips (D-034): the video's note ends with the last round's result after this prefix.
MORE_NOTE_PREFIX = "More clips:"
SOURCE_GONE_MESSAGE = (
    "The downloaded video was deleted (storage cleanup), so more clips need a new batch."
)


_T = TypeVar("_T")


class ReviewTools(TypedDict):
    reviewer: Reviewer | None
    widen: Widen | None


def quality_note(made: int, asked: int) -> str:
    """The video's note when fewer clips than asked met the quality bar (D-071)."""
    if made == 0:
        return "No moment met the quality bar. Try More clips."
    return f"{made} of {asked} clips met the quality bar. Try More clips for more."


def more_found_note(made: int, asked: int, had_candidates: bool) -> str:
    """The More clips note (D-034, D-071): how many were added, and how many of the asked
    met the quality bar when fewer did."""
    if not had_candidates:
        return "No new moments were found that do not overlap the clips you have."
    if made == 0:
        return "No new moment met the quality bar."
    added = f"{made} more clip{'s' if made != 1 else ''} added."
    return added if made >= asked else f"{added} {made} of {asked} asked met the quality bar."


@dataclass(frozen=True)
class Analysis:
    """What the parallel signal step produced."""

    signals: dict[str, SignalFile]
    screen: ScreenFile | None
    events: SoundEvents | None


def chat_lag(
    messages: Sequence[ChatMessage], signals: dict[str, SignalFile], duration: float
) -> int:
    """The stream's chat delay (D-042): measured from chat reactions against the sound events
    when they line up clearly, else the default `CHAT_LAG_S`."""
    sound = signals.get("sound")
    if sound is None:
        return CHAT_LAG_S
    length = len(sound.values)
    measured = estimate_lag(reaction_counts(messages, length), np.asarray(sound.values))
    logger.info("chat lag measured=%s duration=%.0f", measured, duration)
    return measured if measured is not None else CHAT_LAG_S


class VideoPipeline:
    def __init__(self, ctx: JobContext, video_id: str, cancel: threading.Event) -> None:
        self.ctx = ctx
        self.video_id = video_id
        self.cancel = cancel
        self._last_progress = -1.0
        # D-074: transcribing more during the review must not move the bar back, clear the
        # note or rename the Transcribe step's engine.
        self._hold_progress = False
        self._download_percent = -1
        self._engine_label: str | None = None

    # ----- state updates (each in its own short transaction) -----

    def _update(self, **fields: Any) -> VideoRow:
        with self.ctx.session_factory() as session:
            video = repo.get_video(session, self.video_id)
            if video is None:
                raise AppError(ErrorCode.NOT_FOUND, "The video was deleted.")
            for key, value in fields.items():
                if self._hold_progress and key in ("progress", "note", "transcribe_engine"):
                    continue
                setattr(video, key, value)
            session.commit()
            self.ctx.publish(
                video.batch_id, "video", id=video.id, status=video.status,
                stage=video.stage, progress=video.progress,
            )  # fmt: skip
            return video

    def _stage(self, stage: str) -> None:
        index = _STAGES.index(stage)
        start = PROGRESS_AT[_STAGES[index - 1]] if index > 0 else 0.0
        self._update(status="running", stage=stage, progress=round(start, 4))

    def _fraction(self, stage: str, fraction: float) -> None:
        index = _STAGES.index(stage)
        self._fraction_between(_STAGES[index - 1] if index > 0 else None, stage, fraction)

    def _fraction_between(self, after: str | None, until: str, fraction: float) -> None:
        """Progress `fraction` of the way from the end of stage `after` (None: 0) to the end
        of stage `until`."""
        if self._hold_progress:
            return
        start = PROGRESS_AT[after] if after is not None else 0.0
        value = round(start + (PROGRESS_AT[until] - start) * max(0.0, min(1.0, fraction)), 4)
        # Frame-level callbacks are frequent; write (and publish) only visible changes.
        if abs(value - self._last_progress) < PROGRESS_STEP and fraction < 1.0:
            return
        self._last_progress = value
        self._update(progress=value)

    # ----- the job -----

    def run(self) -> None:
        with self.ctx.session_factory() as session:
            video = repo.get_video(session, self.video_id)
            if video is None:
                return
            batch = repo.get_batch(session, video.batch_id)
            style: dict[str, Any] = json.loads(batch.style_json) if batch else {}
            settings = load_settings(session)
            url = video.url
        memory = self.ctx.memory()
        ffmpeg = self.ctx.config.ffmpeg_path
        video_dir = self.ctx.video_dir(self.video_id)

        self._stage("inspect")
        adapter, canonical = resolve(url, self.ctx.adapters)
        meta = adapter.inspect(canonical)
        self._update(
            platform=meta.platform, source_id=meta.source_id, title=meta.title,
            channel=meta.channel, duration_s=meta.duration_s, has_chat=int(meta.has_chat),
            thumbnail_path=meta.thumbnail_url,
        )  # fmt: skip

        self._stage("download")
        with stage_timer("download", video=self.video_id):
            info = run_download(
                adapter, canonical, video_dir, ffmpeg_path=ffmpeg,
                max_height=max_download_height(memory), cancel=self.cancel,
                on_progress=lambda f: self._fraction("download", f),
            )  # fmt: skip
        duration = info.probed_duration_s
        self._update(source_path=self.ctx.relative(video_dir / "source.mp4"))

        self._stage("chat")
        chat = (
            run_chat(adapter, canonical, video_dir, cancel=self.cancel) if meta.has_chat else None
        )
        self._update(has_chat=int(chat is not None))

        self._stage("audio")
        analysis = self._audio_and_motion(duration, info.width, info.height, memory)
        signals = analysis.signals
        lag = CHAT_LAG_S
        if chat is not None:
            lag = chat_lag(chat.items, signals, duration)
            signals["chat"] = run_chat_signal(video_dir, chat.items, duration, lag)

        self._stage("transcribe")
        language = str(style.get("caption_language", "en"))
        transcript = self._transcribe(settings, language, whole_video(duration), memory)
        # Clip finding reads the transcript without Whisper's made-up lines; captions keep
        # every word (D-075).
        heard = readable(transcript)

        self._stage("candidates")
        client = self._llm_client()
        found = self._scan(heard, duration, meta.title or "", meta.channel, analysis, chat)
        candidates = run_candidates(
            video_dir, detection_signals(signals, duration, analysis.events, heard), duration,
            analysis.screen, lag, found,
        )  # fmt: skip

        self._stage("select")
        count = int(style.get("clips_per_video", 5))
        # Length follows the moment (D-035): up to 90 s whenever the LLM says it needs it.
        extended = True
        facts = VideoFacts(meta.title, meta.channel, duration)
        selection = run_select(
            video_dir, facts, candidates.items, heard,
            count=count, extended=extended, client=client,
            evidence=Evidence(
                analysis.screen, analysis.events, chat.items if chat else (),
                self._screen_text(candidates.items, duration),
            ),
            **self._review_tools(duration, analysis.events, heard, settings, language, memory),
        )  # fmt: skip

        self._stage("clips")
        if len(selection.clips) < count:
            self._add_note(quality_note(len(selection.clips), count))
        self._finish_with_clips(
            selection.clips, all_words(transcript), style, client, None, origin="first run"
        )

    def run_more(self, count: int) -> None:
        """Up to `count` more clips for a video whose download is still on disk (D-034).

        Download, chat and signals are reused; candidates are found again with the clips
        already made blocked out (plus the minimum gap); only the parts of the new
        candidates' spans that were never transcribed are transcribed; the LLM is told which
        moments already have clips. New clips get the next indexes and are rendered like the
        first ones. Finding nothing new is not a failure: the video's note says so.

        Raises:
            AppError: VALIDATION_ERROR when the download is gone; LLM and transcribe errors.
        """
        with self.ctx.session_factory() as session:
            video = repo.get_video(session, self.video_id)
            if video is None:
                return
            batch = repo.get_batch(session, video.batch_id)
            style: dict[str, Any] = json.loads(batch.style_json) if batch else {}
            settings = load_settings(session)
            taken = [(clip.start_s, clip.end_s) for clip in repo.clips_of_video(session, video.id)]
            title, channel = video.title or "", video.channel
            has_chat = bool(video.has_chat)
        memory = self.ctx.memory()
        video_dir = self.ctx.video_dir(self.video_id)
        info = load_download(video_dir, self.ctx.config.ffmpeg_path)
        if info is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, SOURCE_GONE_MESSAGE)
        duration = info.probed_duration_s

        self._stage("transcribe")
        # Cached signals load instantly; missing ones are computed again.
        analysis = self._audio_and_motion(duration, info.width, info.height, memory)
        signals = analysis.signals
        chat = load_signal(video_dir, "chat", duration) if has_chat else None
        lag = CHAT_LAG_S
        replay = None
        if chat is not None:
            signals["chat"] = chat
            replay = load_chat(video_dir)
            if replay is not None:
                lag = chat_lag(replay.items, signals, duration)
        language = str(style.get("caption_language", "en"))
        # The WAV may have been removed by a cleanup while the video stayed; rebuild it.
        ensure_audio_wav(video_dir, duration, ffmpeg_path=self.ctx.config.ffmpeg_path,
                         memory=memory, cancel=self.cancel)  # fmt: skip
        # A video from before D-075 has only its candidate spans; the rest is added once.
        transcript = self._transcribe(
            settings, language, whole_video(duration), memory, extend=True
        )
        heard = readable(transcript)

        self._stage("candidates")
        client = self._llm_client()
        found = self._scan(heard, duration, title, channel, analysis, replay)
        exclude = [(start - CLIP_MIN_GAP_S, end + CLIP_MIN_GAP_S) for start, end in taken]
        candidates = find_candidates(
            detection_signals(signals, duration, analysis.events, heard), duration,
            exclude=exclude, screen=analysis.screen, chat_lag=lag, found=found,
        )  # fmt: skip
        logger.info("more clips video=%s taken=%s candidates=%s", self.video_id, len(taken),
                    len(candidates))  # fmt: skip

        chosen: list[SelectionClip] = []
        words: list[Word] = []
        if candidates:
            self._stage("select")
            trace = TraceRun(origin="more clips")
            chosen = select_more(
                VideoFacts(title, channel, duration), candidates, heard, taken,
                count=count, extended=True, client=client,
                evidence=Evidence(
                    analysis.screen, analysis.events, replay.items if replay else (),
                    self._screen_text(candidates, duration),
                ),
                trace=trace,
                **self._review_tools(
                    duration, analysis.events, heard, settings, language, memory
                ),
            )  # fmt: skip
            record_run(self.ctx.video_dir(self.video_id), trace)
            words = all_words(transcript)
        self._stage("clips")
        self._finish_with_clips(
            chosen, words, style, client,
            f"{MORE_NOTE_PREFIX} {more_found_note(len(chosen), count, bool(candidates))}",
            origin="more clips",
        )  # fmt: skip

    def run_custom(self, start: float, end: float) -> None:
        """One clip from a range the user picked on the batch page (D-061).

        The download, signals and chat are reused; the range is transcribed where it never
        was; the AI model writes the title and metadata (the plain "Highlight at mm:ss"
        stays if that call fails); the clip gets the next index and is rendered like the
        others.

        Raises:
            AppError: VALIDATION_ERROR when the download is gone or the range is outside the
            video; LLM and transcribe errors.
        """
        with self.ctx.session_factory() as session:
            video = repo.get_video(session, self.video_id)
            if video is None:
                return
            batch = repo.get_batch(session, video.batch_id)
            style: dict[str, Any] = json.loads(batch.style_json) if batch else {}
            settings = load_settings(session)
            title, channel = video.title or "", video.channel
            has_chat = bool(video.has_chat)
        memory = self.ctx.memory()
        video_dir = self.ctx.video_dir(self.video_id)
        info = load_download(video_dir, self.ctx.config.ffmpeg_path)
        if info is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, SOURCE_GONE_MESSAGE)
        duration = info.probed_duration_s
        if not 0 <= start < end <= duration + 0.01:
            raise AppError(ErrorCode.VALIDATION_ERROR, "The range is outside the video.")
        end = min(end, duration)

        self._stage("transcribe")
        language = str(style.get("caption_language", "en"))
        ensure_audio_wav(video_dir, duration, ffmpeg_path=self.ctx.config.ffmpeg_path,
                         memory=memory, cancel=self.cancel)  # fmt: skip
        spans = plan_spans([(start, end)], duration, thorough=settings.thorough_mode)
        transcript = self._transcribe(settings, language, spans, memory, extend=True)

        self._stage("select")
        client = self._llm_client()
        replay = load_chat(video_dir) if has_chat else None
        picked = SelectionClip(
            start=round(start, 2), end=round(end, 2), title=fallback_title(start),
            youtube_title="", youtube_description="", hashtags=[], linkedin_post="",
            reason="Picked by hand.", score=1.0, from_llm=False, moment_type="custom",
        )  # fmt: skip
        clips = write_titles(
            [picked], VideoFacts(title, channel, duration), transcript,
            Evidence(chat=replay.items if replay else ()), client,
        )  # fmt: skip
        logger.info("custom clip video=%s range=%.1f-%.1f", self.video_id, start, end)
        self._stage("clips")
        self._finish_with_clips(
            clips, all_words(transcript), style, client,
            f"{MORE_NOTE_PREFIX} a clip you picked ({clock(start)} to {clock(end)}) was added.",
            origin="custom",
        )  # fmt: skip

    def _finish_with_clips(
        self,
        chosen: Sequence[SelectionClip],
        words: Sequence[Word],
        style: dict[str, Any],
        client: LlmClient | None,
        more_note: str | None,
        *,
        origin: str,
    ) -> None:
        """Create clips (after the video's existing ones) with their caption words, queue
        their renders, and mark the video done. The first run creates clips only once, so a
        resumed job never doubles them. `more_note` (D-034) replaces the previous one. Why
        each clip was made goes to `clip_picks.json` (D-071, `origin` names the run)."""
        language = str(style.get("caption_language", "en"))
        with self.ctx.session_factory() as session:
            video_row = repo.get_video(session, self.video_id)
            if video_row is None:
                return
            existing = repo.clips_of_video(session, self.video_id)
            if more_note is not None or not existing:
                first = max((clip.idx for clip in existing), default=-1) + 1
                for offset, clip in enumerate(chosen):
                    clip_words = [
                        Word(text=w.text, start=round(max(0.0, w.start - clip.start), 2),
                             end=round(max(0.0, w.end - clip.start), 2))
                        for w in words_between(words, clip.start, clip.end)
                    ]  # fmt: skip
                    if is_montage(parts := normalized(clip.parts)):
                        # A montage's captions follow its parts (output time, D-051).
                        clip_words = words_for(words, parts)
                    if language == "hinglish" and client is not None:
                        clip_words = to_hinglish(
                            clip_words, partial(transliterate_words, client)
                        ).words
                    self._create_clip(session, video_row, first + offset, clip, clip_words, style)
                record_picks(
                    self.ctx.video_dir(self.video_id), first,
                    [ClipPick(start=c.start, end=c.end, llm_score=c.llm_score, score=c.score,
                              verdict=c.verdict, moment_type=c.moment_type, quality=c.quality,
                              origin=origin) for c in chosen],
                )  # fmt: skip
            if more_note is not None:
                base = (video_row.note or "").split(MORE_NOTE_PREFIX)[0].strip()
                video_row.note = f"{base} {more_note}".strip()
            video_row.status = "done"
            video_row.stage = "clips"
            video_row.progress = 1.0
            video_row.error_code = None
            video_row.error_message = None
            session.commit()
            batch_id = video_row.batch_id
        self.ctx.publish(batch_id, "video", id=self.video_id, status="done", stage="clips",
                         progress=1.0)  # fmt: skip

    def _audio_and_motion(
        self, duration: float, width: int, height: int, memory: MemoryInfo
    ) -> Analysis:
        """Audio (then sound events, which read its WAV), motion and screen type at the same
        time (D-033, D-040, D-041): all only read `source.mp4`, so the step takes as long as
        the slowest. The bar moves with the mean of their fractions. A failure in audio or
        motion stops the others and is raised; a cancel stops all. Sound events and screen
        type are optional: when one fails (e.g. its model cannot be downloaded) the video goes
        on without it and its note says so."""
        video_dir = self.ctx.video_dir(self.video_id)
        ffmpeg = self.ctx.config.ffmpeg_path
        models = self.ctx.data_dir / "models"
        stop = threading.Event()
        lock = threading.Lock()
        fractions = {"audio": 0.0, "sound": 0.0, "motion": 0.0, "screen": 0.0}

        def report(name: str) -> Callable[[float], None]:
            def update(fraction: float) -> None:
                with lock:
                    fractions[name] = fraction
                    self._fraction_between(
                        "chat", "motion", sum(fractions.values()) / len(fractions)
                    )

            return update

        def optional(name: str, note: str, run: Callable[[], _T]) -> _T | None:
            """Run an optional stage; any failure except a cancel is logged and noted."""
            with stage_timer(name, video=self.video_id):
                try:
                    result: _T | None = run()
                except CommandCancelledError:
                    raise
                # onnxruntime and sherpa-onnx raise plain Exception subclasses; the stage is
                # optional, so any failure is logged and noted on the video, never fatal.
                except Exception as exc:  # noqa: BLE001
                    logger.warning("%s failed video=%s: %s", name, self.video_id, exc)
                    self._add_note(note)
                    result = None
            report(name)(1.0)
            return result

        def audio() -> tuple[SignalFile, tuple[SignalFile, SoundEvents] | None]:
            with stage_timer("audio", video=self.video_id):
                loudness = run_audio(
                    video_dir, duration, ffmpeg_path=ffmpeg, memory=memory, cancel=stop,
                    on_progress=report("audio"),
                )  # fmt: skip
            sound = optional(
                "sound", SOUND_FAILED_NOTE,
                lambda: run_sound(
                    video_dir, video_dir / AUDIO_FILE_NAME, duration, models, cancel=stop,
                    on_progress=report("sound"),
                ),
            )  # fmt: skip
            return loudness, sound

        def motion() -> SignalFile:
            with stage_timer("motion", video=self.video_id):
                return run_motion(
                    video_dir, duration, width, height, ffmpeg_path=ffmpeg, memory=memory,
                    cancel=stop, on_progress=report("motion"),
                )  # fmt: skip

        def screen() -> ScreenFile | None:
            return optional(
                "screen", SCREEN_FAILED_NOTE,
                lambda: run_screen(
                    video_dir, duration, models, ffmpeg_path=ffmpeg, memory=memory,
                    cancel=stop, on_progress=report("screen"),
                ),
            )  # fmt: skip

        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="signals") as pool:
            audio_future = pool.submit(audio)
            motion_future = pool.submit(motion)
            screen_future = pool.submit(screen)
            every: list[Future[Any]] = [audio_future, motion_future, screen_future]
            pending = set(every)
            while pending:
                done, pending = wait(pending, timeout=CANCEL_POLL_S, return_when=FIRST_EXCEPTION)
                if self.cancel.is_set() or any(f.exception() is not None for f in done):
                    stop.set()
        errors = [e for f in every if (e := f.exception()) is not None]
        # The siblings of a failed stage stop with a cancel error; raise the real failure.
        real = [e for e in errors if not isinstance(e, CommandCancelledError)]
        if real or errors:
            raise (real or errors)[0]
        loudness, sound = audio_future.result()
        signals = {"audio": loudness, "motion": motion_future.result()}
        events = None
        if sound is not None:
            signals["sound"], events = sound
        return Analysis(signals, screen_future.result(), events)

    def _screen_text(self, candidates: Sequence[Candidate], duration: float) -> ScreenText | None:
        """Text on screen around the candidates (D-045); optional, so a failure (package
        missing, OCR error) is logged and noted and selection goes on without it."""
        video_dir = self.ctx.video_dir(self.video_id)
        with stage_timer("screen_text", video=self.video_id):
            try:
                return read_frames(
                    video_dir, frame_times(candidates, duration),
                    ffmpeg_path=self.ctx.config.ffmpeg_path, cancel=self.cancel,
                )  # fmt: skip
            except CommandCancelledError:
                raise
            # onnxruntime raises plain Exception subclasses; optional stage, never fatal.
            except Exception as exc:  # noqa: BLE001
                logger.warning("screen text failed video=%s: %s", self.video_id, exc)
                self._add_note(SCREEN_TEXT_FAILED_NOTE)
                return None

    def _review_tools(
        self,
        duration: float,
        events: SoundEvents | None,
        transcript: TranscriptFile | None,
        settings: Settings,
        language: str,
        memory: MemoryInfo,
    ) -> ReviewTools:
        """The close analysis of each draft for round 2 (D-046) and the transcript widening
        that runs before it (D-074): what is said up to REVIEW_ZONE_S around each draft is
        transcribed (only the missing parts) and the analysis reads the widened words. Each
        reader is optional; when none can start, there is no second round (logged)."""
        try:
            readers = video_readers(
                self.ctx.video_dir(self.video_id), self.ctx.data_dir / "models",
                self.ctx.config.ffmpeg_path, self.cancel,
            )  # fmt: skip
        except AppError as exc:
            logger.warning("review off video=%s: %s", self.video_id, exc.code)
            return {"reviewer": None, "widen": None}
        state = {"words": all_words(transcript)}

        def review(clip_id: int, start: float, end: float) -> ClipAnalysis:
            with stage_timer("review_clip", video=self.video_id):
                return analyse(
                    clip_id, start, end, duration, events=events, words=state["words"],
                    readers=readers,
                )  # fmt: skip

        def widen(zones: list[tuple[float, float]]) -> TranscriptFile | None:
            covered = transcript.spans if transcript is not None else []
            spans = uncovered(candidate_spans(zones, duration, 0.0), covered)
            if not spans:
                return None
            caption: CaptionLanguage = "hinglish" if language == "hinglish" else "en"
            self._hold_progress = True
            try:
                with stage_timer("transcribe_review_zones", video=self.video_id):
                    if transcript is not None and transcript.engine == "whisper":
                        # The engine this video already used (e.g. after a Parakeet failure).
                        widened = self._transcribe_whisper(
                            settings, caption, spans, "review zones", extend=True
                        )
                    else:
                        widened = self._transcribe(settings, language, spans, memory, extend=True)
            except AppError as exc:
                # The review still runs on the words already transcribed.
                logger.warning("review zones not transcribed video=%s: %s", self.video_id,
                               exc.code)  # fmt: skip
                return None
            finally:
                self._hold_progress = False
            heard = readable(widened)
            state["words"] = all_words(heard)
            return heard

        return {"reviewer": review, "widen": widen}

    def _add_note(self, text: str) -> None:
        with self.ctx.session_factory() as session:
            video = repo.get_video(session, self.video_id)
            if video is None or text in (video.note or ""):
                return
            video.note = f"{video.note or ''} {text}".strip()
            session.commit()

    def _create_clip(
        self,
        session: Session,
        video: VideoRow,
        index: int,
        chosen: Any,
        words: list[Word],
        style: dict[str, Any],
    ) -> None:
        clip = repo.add_clip(
            session,
            video_id=video.id, batch_id=video.batch_id, idx=index, status="queued",
            stage=None, progress=0.0, start_s=chosen.start, end_s=chosen.end,
            title=chosen.title, youtube_title=chosen.youtube_title,
            youtube_description=chosen.youtube_description,
            hashtags_json=json.dumps(chosen.hashtags), linkedin_post=chosen.linkedin_post,
            reason=chosen.reason, score=chosen.score,
            caption_style=style.get("caption_style", "pop"),
            caption_language=style.get("caption_language", "en"),
            crop_mode=style.get("crop_mode", "auto"), blur=int(style.get("blur", 30)),
            words_json=json.dumps([w.model_dump() for w in words]), edited=0,
            parts_json=json.dumps(chosen.parts) if chosen.parts else None,
            montage=1 if chosen.parts else 0,
        )  # fmt: skip
        repo.add_job(session, "clip_render", clip.id, repo.PRIORITY_BACKGROUND)

    def _transcribe(
        self,
        settings: Settings,
        language: str,
        spans: list[Span],
        memory: MemoryInfo,
        *,
        extend: bool = False,
    ) -> TranscriptFile:
        """Transcribe with the engine `choose_engine` picks (D-028): Parakeet for English,
        Whisper for Hinglish. A Parakeet failure (package or model missing, download or
        runtime error) falls back to Whisper for this video, logged and written to the
        video's note; cancel is never a failure. The engine that actually runs (and for
        Whisper, GPU or CPU) is saved on the video for the Transcribe step (D-030)."""
        video_dir = self.ctx.video_dir(self.video_id)
        wav = video_dir / AUDIO_FILE_NAME
        caption: CaptionLanguage = "hinglish" if language == "hinglish" else "en"
        choice = choose_engine(settings.transcribe_engine, caption, memory)
        reason = choice.reason
        if choice.engine == "parakeet":
            if self.ctx.parakeet_factory is None:
                reason = PARAKEET_MISSING_NOTE
            else:
                factory = self.ctx.parakeet_factory(self.cancel, self._model_download)
                # The engine shows on the Transcribe step; the note is cleared (a first-use
                # download writes its progress there). D-066: no engine line in the note.
                self._update(note=None, transcribe_engine=PARAKEET_LABEL)
                try:
                    with stage_timer("transcribe", video=self.video_id, engine="parakeet"):
                        transcript = run_transcribe(
                            video_dir, wav, spans, caption_language=caption,
                            runner_factory=factory, cancel=self.cancel,
                            on_progress=lambda f: self._fraction("transcribe", f),
                            engine="parakeet", extend=extend,
                        )  # fmt: skip
                    self._update(note=None)
                    return transcript
                except AppError as exc:
                    if exc.code not in PARAKEET_FALLBACK_CODES:
                        raise
                    logger.warning(
                        "parakeet failed video=%s code=%s: %s; using whisper",
                        self.video_id, exc.code, exc.message,
                    )  # fmt: skip
                    reason = f"Parakeet failed ({exc.message}), so Whisper was used."
        return self._transcribe_whisper(settings, caption, spans, reason, extend)

    def _transcribe_whisper(
        self,
        settings: Settings,
        caption: CaptionLanguage,
        spans: list[Span],
        reason: str | None,
        extend: bool = False,
    ) -> TranscriptFile:
        video_dir = self.ctx.video_dir(self.video_id)
        model = self._whisper_model(settings)
        base = self.ctx.whisper_factory(model, self.ctx.gpu_vram() is not None)
        runners: list[SpeechRunner] = []

        def factory() -> SpeechRunner:
            runner = base()
            runners.append(runner)
            self._show_whisper(model, runner)
            return runner

        def progress(fraction: float) -> None:
            # The runner may switch from GPU to CPU at its first inference (AA-030).
            if runners:
                self._show_whisper(model, runners[0])
            self._fraction("transcribe", fraction)

        # The engine shows on the Transcribe step; why it was picked goes to the log only
        # (D-066: the note no longer carries the engine line).
        logger.info("whisper video=%s model=%s reason=%s", self.video_id, model, reason)
        self._update(note=None, transcribe_engine=f"Whisper {model}")
        with stage_timer("transcribe", video=self.video_id, engine="whisper", model=model):
            transcript = run_transcribe(
                video_dir, video_dir / AUDIO_FILE_NAME, spans, caption_language=caption,
                runner_factory=factory, cancel=self.cancel, on_progress=progress,
                engine="whisper", extend=extend,
            )  # fmt: skip
        return transcript

    def _show_whisper(self, model: str, runner: SpeechRunner) -> None:
        """Name the model and device Whisper really runs on, e.g. "Whisper large-v3-turbo ·
        GPU" (after a GPU failure: the CPU model, D-032)."""
        device = getattr(runner, "device", None)
        label = f"Whisper {getattr(runner, 'model_name', model)}"
        if isinstance(device, str):
            label += f" · {WHISPER_DEVICE_NAMES.get(device, device)}"
        if label != self._engine_label:
            self._engine_label = label
            self._update(transcribe_engine=label)

    def _model_download(self, fraction: float) -> None:
        percent = int(fraction * 100)
        if percent != self._download_percent:
            self._download_percent = percent
            self._update(note=f"{MODEL_DOWNLOAD_NOTE} {percent}%")

    def _whisper_model(self, settings: Settings) -> str:
        if settings.whisper_model != "auto":
            return settings.whisper_model
        return pick_whisper_model(self.ctx.memory(), self.ctx.gpu_vram())

    def _scan(
        self,
        heard: TranscriptFile | None,
        duration: float,
        title: str,
        channel: str | None,
        analysis: Analysis,
        chat: ChatFile | None,
    ) -> list[Found]:
        """The transcript scan's moments (D-077) as candidates to add; none without speech.
        Its LLM calls show as the "Find highlights" step's progress."""
        if heard is None or not heard.segments:
            return []
        strategy = detect_strategy(title, channel)
        with stage_timer("transcript_scan", video=self.video_id):
            moments = run_scan(
                self.ctx.video_dir(self.video_id), heard, duration, title, self._llm_client(),
                ScanInputs(analysis.events, chat.items if chat else (), analysis.screen),
                guidance=strategy.guidance if strategy is not GENERIC else "",
                on_progress=lambda f: self._fraction("candidates", f),
            )  # fmt: skip
        return [
            Found(m.start, m.end, m.score, f"{m.kind}: {m.why}" if m.kind else m.why)
            for m in moments
        ]

    def _llm_client(self) -> LlmClient:
        session = self.ctx.llm.get()
        if session is None:
            raise AppError(
                ErrorCode.LLM_NOT_CONFIGURED,
                "The AI model is not configured (the backend restarted). Open Configure API, "
                "then retry this video.",
            )
        return LlmClient(session, completion=self.ctx.completion)
