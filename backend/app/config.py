"""Backend settings read from environment variables, with documented defaults.

See docs/06-architecture.md ("Environment variables"). No secrets are read here:
API keys live in memory only and never pass through configuration.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "Kliprix"
APP_VERSION = "0.1.0"

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

DEFAULT_BACKEND_HOST = "127.0.0.1"
DEFAULT_BACKEND_PORT = 8000
DEFAULT_ALLOWED_ORIGIN = "http://localhost:3000"
DEFAULT_DATA_DIR = REPO_ROOT / "data"
DEFAULT_LOG_LEVEL = "INFO"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

# Hosts accepted for source links (docs/07, D-021: YouTube only in v1).
SUPPORTED_HOSTS = ("youtube.com", "youtu.be")

# Data layout below DATA_DIR (docs/08-data-models.md).
DATA_SUBDIRS = ("db", "downloads", "work", "previews", "thumbnails", "exports", "models", "logs")
DB_FILE_NAME = "app.sqlite"
LOG_FILE_NAME = "app.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

# SQLite connection pragma (docs/08): wait up to this long for a locked database.
SQLITE_BUSY_TIMEOUT_MS = 5000

# Timeout for quick tool probes such as `ffmpeg -version` or `nvidia-smi`.
PROBE_TIMEOUT_S = 15.0

BYTES_PER_GB = 1024**3

# Sources (docs/04 "Download", docs/07 "Videos").
MAX_VIDEOS_PER_BATCH = 3
MAX_URL_LENGTH = 2048
# Download height cap: 1080p normally, 720p when total RAM is below this (docs/04).
DOWNLOAD_MAX_HEIGHT = 1080
DOWNLOAD_LOW_RAM_MAX_HEIGHT = 720
DOWNLOAD_LOW_RAM_GB = 6.0
# yt-dlp format sort: highest resolution first, then H.264 over AV1/VP9/HEVC at the same
# resolution because it decodes cheapest on low-spec PCs (D-026). "vcodec:h264" ranks codecs
# that yt-dlp normally prefers over H.264 below it (yt-dlp FormatSorter, limit semantics).
DOWNLOAD_FORMAT_SORT = ("res", "vcodec:h264")
# Seconds yt-dlp waits on an unresponsive connection before retrying.
YTDLP_SOCKET_TIMEOUT_S = 30.0
# JavaScript runtime yt-dlp uses for YouTube's player challenges (needs Node 22+, AA-017).
YTDLP_JS_RUNTIME = "node"
# Disk check before download: estimated size times this factor plus a reserve; when
# YouTube reports no size, require DOWNLOAD_UNKNOWN_SIZE_MIN_FREE_GB (AA-019).
DOWNLOAD_SIZE_FACTOR = 1.1
DOWNLOAD_RESERVE_GB = 0.5
DOWNLOAD_UNKNOWN_SIZE_MIN_FREE_GB = 2.0
# yt-dlp sometimes cannot delete the separate video/audio parts after merging because another
# program (OneDrive sync, antivirus) briefly holds them; we retry this often, this far apart.
LEFTOVER_DELETE_ATTEMPTS = 5
LEFTOVER_DELETE_WAIT_S = 1.0
# `pip install --upgrade yt-dlp yt-dlp-ejs` for "Update downloader".
DOWNLOADER_UPDATE_TIMEOUT_S = 300.0
DOWNLOADER_PACKAGES = ("yt-dlp", "yt-dlp-ejs")


@dataclass(frozen=True)
class AppConfig:
    """Runtime configuration for one backend process."""

    backend_host: str
    backend_port: int
    allowed_origin: str
    data_dir: Path
    log_level: str
    ffmpeg_path: str | None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "db" / DB_FILE_NAME

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path.as_posix()}"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"


def resolve_data_dir(raw: str) -> Path:
    """Turn a DATA_DIR value into an absolute path.

    Relative paths are relative to the repo root, so `./data` means the same folder
    whether the backend starts from the repo root or from `backend/`.
    """
    if not raw.strip():
        return DEFAULT_DATA_DIR
    path = Path(raw.strip()).expanduser()
    return path if path.is_absolute() else (REPO_ROOT / path).resolve()


def load_config() -> AppConfig:
    """Build the configuration from the environment.

    Raises:
        ValueError: if BACKEND_PORT is not an integer or LOG_LEVEL is unknown.
    """
    log_level = os.environ.get("LOG_LEVEL", DEFAULT_LOG_LEVEL).strip().upper()
    if log_level not in LOG_LEVELS:
        raise ValueError(f"LOG_LEVEL must be one of {', '.join(LOG_LEVELS)}")
    ffmpeg_path = os.environ.get("FFMPEG_PATH", "").strip()
    return AppConfig(
        backend_host=os.environ.get("BACKEND_HOST", DEFAULT_BACKEND_HOST),
        backend_port=int(os.environ.get("BACKEND_PORT", str(DEFAULT_BACKEND_PORT))),
        allowed_origin=os.environ.get("ALLOWED_ORIGIN", DEFAULT_ALLOWED_ORIGIN),
        data_dir=resolve_data_dir(os.environ.get("DATA_DIR", "")),
        log_level=log_level,
        ffmpeg_path=ffmpeg_path or None,
    )


def ensure_data_dirs(config: AppConfig) -> None:
    """Create DATA_DIR and its documented subfolders if missing."""
    for name in DATA_SUBDIRS:
        (config.data_dir / name).mkdir(parents=True, exist_ok=True)


# Signals and candidates (docs/04 stages 4-6). All signals are on a 1-second grid.
AUDIO_SAMPLE_RATE = 16000
# Audio is analysed in chunks of this many seconds so a long WAV never sits in memory.
AUDIO_CHUNK_S = 60
# RMS window and hop in samples (0.1 s hop, 0.2 s window at 16 kHz).
AUDIO_RMS_FRAME = 3200
AUDIO_RMS_HOP = 1600
# Spectral flux (librosa onset strength) hop in samples.
AUDIO_FLUX_HOP = 512
# Motion: frames sampled per second and the analysis width in pixels (grayscale).
MOTION_FPS = 1
MOTION_WIDTH = 160
# Videos at least this long decode only keyframes for motion (D-033): 14x faster on 10 min of
# a 1080p60 stream (2.9 s vs 41.6 s). Shorter videos keep the exact 1 fps pass.
MOTION_KEYFRAME_MIN_DURATION_S = 10 * 60
# Keyframe mode needs keyframes at most this far apart (median over the first
# MOTION_KEYFRAME_PROBE_S seconds, read from packets without decoding); else a full decode.
MOTION_KEYFRAME_MAX_GAP_S = 10.0
MOTION_KEYFRAME_PROBE_S = 120
# ffmpeg timeouts for the signal stages: a fixed allowance plus this much per second of video.
SIGNAL_TIMEOUT_BASE_S = 120.0
SIGNAL_TIMEOUT_PER_VIDEO_S = 2.0
# Chat reacts after the event, so the chat series is shifted earlier by this many seconds. D-042:
# the default; a stream's own delay replaces it when chat reactions and the streamer's sound
# events line up clearly (correlation peak >= MIN_CORR and >= MIN_GAIN above the curve's median).
CHAT_LAG_S = 10
CHAT_LAG_MIN_S = 3
CHAT_LAG_MAX_S = 30
CHAT_LAG_MIN_CORR = 0.1
CHAT_LAG_MIN_GAIN = 0.05
# Extra weight a chat message gets when it is a reaction (any group below).
CHAT_HYPE_WEIGHT = 1.0
# Reaction groups (D-042), matched on lowercased text. Very common greetings ("bro", "bhai")
# are left out on purpose: on the owner's Hinglish stream "bhai" is in 13% of all messages.
CHAT_GROUP_PATTERNS: dict[str, str] = {
    "laugh": r"\b(lo+l+|lmao+|lmfao+|haha\w*|hehe\w*|kekw|xd+|rofl|jaja\w*)\b|😂|🤣|💀",
    "hype": r"\b(pog\w*|w+|gg+|ace|insane|clip( ?it| ?that)?|goat|sheesh|clutch|let'?s ?go+|"
    r"crazy|massive)\b|🔥|💯|🐐",
    "shock": r"\b(wtf|omg|wha+t+|no+o|how|wait|yo+)\b|\?{2,}|😱|😳|😮|🤯",
    "fail": r"\b(l+|ff|trash|noob|bot|ez|rip|f)\b|😭|🤡",
}
# A chat-led candidate (D-042): the reaction peak is at peak + lag; its cause is looked for in
# the CHAT_LOOKBACK_S before it (strongest sound event, else loudness) and the window starts
# CHAT_LEAD_S before the cause and ends CHAT_TAIL_S after the reaction.
CHAT_LOOKBACK_S = 30
CHAT_LEAD_S = 15
CHAT_TAIL_S = 10
# Without a clear cause (event value below this), the window is peak - CHAT_FALLBACK_BEFORE_S.
CHAT_CAUSE_MIN = 0.2
CHAT_FALLBACK_BEFORE_S = 40
# Scoring: moving-average window, scaling, default signal weights.
SMOOTH_WINDOW_S = 5
# D-076: each signal is scaled 0 at its median, 1 at this percentile (the top 0.5% of a
# video's seconds: about a minute of a 3-hour stream).
NORMALIZE_TOP_PERCENTILE = 99.5
# Median absolute deviation to standard deviation for normally distributed data.
MAD_TO_SIGMA = 1.4826
# D-076: the streamer's own reactions (talk: exclamations, repeated words, faster talk) weigh
# as much as the sound events; chat stays the strongest single hint; loudness and motion are
# small (motion cannot tell a menu animation from a fight). Missing signals renormalize.
SIGNAL_WEIGHTS: dict[str, float] = {
    "chat": 0.30, "sound": 0.25, "talk": 0.25, "audio": 0.10, "motion": 0.10,
}  # fmt: skip
# D-076: a rise counts, not only a level: these signals score CONTRAST_MIX parts how far they
# rise above the mean of the CONTRAST_WINDOW_S before, plus the rest of their level.
CONTRAST_SIGNALS = frozenset({"sound", "motion", "audio", "chat"})
CONTRAST_WINDOW_S = 60
CONTRAST_MIX = 0.5
# The talk signal (D-076, `pipeline/highlight_signals.py`): words that count as exclamations
# (lower case, stretched letters collapsed: "noooo" -> "no"), with TALK_BANG_WEIGHT more
# when written with "!"; the same word TALK_BURST_MIN times within TALK_BURST_WINDOW_S; and
# TALK_PACE_WEIGHT per word a second above the mean of the TALK_PACE_WINDOW_S before.
TALK_EXCLAIMS = frozenset({
    "oh", "ohh", "oho", "omg", "wow", "whoa", "wtf", "shit", "fuck", "fucking", "damn",
    "holy", "nooo", "no", "yes", "yess", "yay", "wait", "run", "help", "bro", "dude",
    "haha", "hahaha", "lol", "lmao", "gg", "ace", "clutch", "insane", "crazy", "what",
    "arre", "arey", "are", "abe", "oye", "oyee", "bc", "mc", "bsdk", "bhago", "bachao",
    "maaro", "maro", "bhai", "chalo", "hatt", "hat", "bas", "kya", "kyaa",
    "अरे", "अबे", "ओह", "भागो", "बचाओ", "मारो", "हाहा", "वाह", "क्या", "भाई",
})  # fmt: skip
TALK_BANG_WEIGHT = 0.5
TALK_BURST_MIN = 3
TALK_BURST_WINDOW_S = 3.0
TALK_PACE_WINDOW_S = 60
TALK_PACE_WEIGHT = 0.5
# Signal peaks per video (D-076): one per CANDIDATE_EVERY_S, between the bounds (a 3-hour
# stream gets 36 instead of 12).
CANDIDATE_EVERY_S = 300
CANDIDATE_COUNT_MIN = 12
CANDIDATE_COUNT_MAX = 40
# A moment the transcript scan names merges into a signal window it overlaps by this share
# of the shorter one (D-077); a merged window is at most CANDIDATE_MAX_WINDOW_S long.
MERGE_OVERLAP_SHARE = 0.5
CANDIDATE_MAX_WINDOW_S = 150.0
# Cause first (D-078): a window starts at the earliest second in the CAUSE_LOOKBACK_S before
# its peak that scores at least CAUSE_LEVEL x the peak, less CAUSE_LEAD_S, and stays inside
# the gameplay around its peak (a screen at least SCENE_DULL_MIN menu, loading or waiting
# ends it).
CAUSE_LOOKBACK_S = 60
CAUSE_LEVEL = 0.5
CAUSE_LEAD_S = 8
SCENE_DULL_MIN = 0.5
# The transcript scan (D-077, `pipeline/transcript_scan.py`): chunks of SCAN_CHUNK_S that
# overlap by SCAN_OVERLAP_S, one LLM call each; a timeline row of sounds, chat and screen
# every SCAN_STEP_S (sounds of at least SCAN_SOUND_MIN, chat when at least SCAN_CHAT_MIN
# messages); at most SCAN_CHUNK_CHARS of text per call; at most SCAN_PER_CHUNK moments per
# chunk, each with a score of at least SCAN_MIN_SCORE.
SCAN_CHUNK_S = 600.0
SCAN_OVERLAP_S = 60.0
SCAN_STEP_S = 10.0
SCAN_SOUND_MIN = 0.3
SCAN_CHAT_MIN = 5
SCAN_CHUNK_CHARS = 24000
SCAN_PER_CHUNK = 4
SCAN_MIN_SCORE = 0.5
CANDIDATE_MIN_DISTANCE_S = 60
CANDIDATE_BEFORE_S = 25
CANDIDATE_AFTER_S = 35
# Edges (D-033): no peak and no window in the first 3% of the video (at most 3 min) or the last
# 1.5% (at most 2 min). Proportional, so a 10-min video loses 18 s and a long stream its
# "starting soon" screen and goodbyes.
CANDIDATE_EDGE_LEAD_SHARE = 0.03
CANDIDATE_EDGE_LEAD_MAX_S = 180.0
CANDIDATE_EDGE_TAIL_SHARE = 0.015
CANDIDATE_EDGE_TAIL_MAX_S = 120.0
# Agreement (D-033): each second's score is multiplied by a factor from its second-strongest
# normalized signal: 1 at AGREEMENT_LEVEL or above, down to AGREEMENT_FLOOR when one signal
# fires alone (e.g. a chat flood over a silent, still screen).
AGREEMENT_LEVEL = 0.3
AGREEMENT_FLOOR = 0.5
# Chat only counts in the middle of a stream (D-035): viewers flood the chat with greetings
# right after the intro and with goodbyes at the end, so near the edges the score uses the
# other signals only.
CHAT_EDGE_LEAD_SHARE = 0.15
CHAT_EDGE_LEAD_MAX_S = 900.0
CHAT_EDGE_TAIL_SHARE = 0.10
CHAT_EDGE_TAIL_MAX_S = 600.0
# Coverage windows (D-035): besides the signal peaks, windows spread evenly over the video
# so a strong moment without loud audio, motion or chat still reaches the LLM. Short videos
# are transcribed whole, so they get as many as fit; long ones only a few, because each
# window adds about two minutes of transcription.
COVERAGE_LONG_COUNT = 4
COVERAGE_SHORT_MAX = 12

# Transcription (docs/04 stage 7, D-012). Videos up to this length are transcribed whole.
FULL_TRANSCRIBE_MAX_S = 20 * 60
# Seconds of context added before and after each candidate window.
TRANSCRIBE_MARGIN_S = 30
# Longest piece of audio handed to Whisper at once (bounds memory on long spans).
TRANSCRIBE_CHUNK_S = 600
# More clips (D-034): untranscribed pieces shorter than this are not worth a model run.
UNCOVERED_MIN_S = 2.0
# faster-whisper's own default beam size.
WHISPER_BEAM_SIZE = 5
# D-075, against repeated and made-up lines on long streams: a window decoded above this
# temperature (Whisper's fallback when its text loops or makes no sense) stops feeding its
# text to the next window; text spoken over a silence longer than this many seconds is
# skipped. faster-whisper's defaults are 0.5 and off.
WHISPER_PROMPT_RESET_TEMPERATURE = 0.0
WHISPER_HALLUCINATION_SILENCE_S = 2.0
# The transcript clip finding reads (D-075, `pipeline/transcript_clean.py`). A segment is
# dropped when Whisper's mean token log-probability is under CLEAN_MIN_LOGPROB, its text
# compresses better than CLEAN_MAX_COMPRESSION (it repeats itself; Whisper's own retry
# trigger is 2.4), or it is probably not speech (no-speech probability over
# CLEAN_NO_SPEECH_PROB with log-probability under CLEAN_NO_SPEECH_LOGPROB, Whisper's own
# silence rule). The same line in a row is kept CLEAN_REPEAT_KEEP times when each follows the
# last within CLEAN_REPEAT_GAP_S.
CLEAN_MIN_LOGPROB = -1.0
CLEAN_MAX_COMPRESSION = 2.4
CLEAN_NO_SPEECH_PROB = 0.6
CLEAN_NO_SPEECH_LOGPROB = -0.7
CLEAN_REPEAT_KEEP = 2
CLEAN_REPEAT_GAP_S = 5.0

# Parakeet engine (D-028): NVIDIA Parakeet-TDT-0.6b-v2 int8 through sherpa-onnx, English only.
PARAKEET_MODEL_NAME = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
PARAKEET_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    f"{PARAKEET_MODEL_NAME}.tar.bz2"
)
# Longest piece handed to Parakeet at once. Measured on a 15-min stream: 30 s pieces peak at
# 1.54 GB, 60 s pieces at 2.22 GB with no speed gain.
PARAKEET_PIECE_S = 30.0
# Voice detection (Silero, as Whisper's vad_filter) decides where pieces start and end, so a
# cut never lands inside a word: a pause this long ends a speech region, and padding keeps
# quiet word edges.
PARAKEET_VAD_MIN_SILENCE_MS = 500
PARAKEET_VAD_PAD_MS = 200
# A word's highlight ends at most this long after it starts. Parakeet gives the last word
# before a pause the pause's length (measured up to 4.7 s); real words are below 1.2 s.
PARAKEET_WORD_MAX_S = 1.2
# A new caption segment starts after sentence punctuation or a pause this long.
PARAKEET_SEGMENT_GAP_S = 1.0
# The same word on both sides of a piece boundary within this gap is one word said once.
PARAKEET_DUPLICATE_GAP_S = 0.4
# More threads were slower on a 6-core/12-thread CPU (4: 111 s, 6: 124 s for 15 min).
PARAKEET_MAX_THREADS = 4
# Model download: socket timeout per read and bytes per read.
MODEL_DOWNLOAD_TIMEOUT_S = 30.0
MODEL_DOWNLOAD_BLOCK_BYTES = 1024 * 1024

# Screen type (D-040): OpenAI CLIP ViT-B/32 image encoder (MIT), int8 ONNX export by Xenova,
# pinned to one revision so the label embeddings in screen_labels.json stay valid.
SCREEN_MODEL_REPO = "Xenova/clip-vit-base-patch32"
SCREEN_MODEL_REVISION = "6b7c523703ae26e39be4b03774966f8571c7f523"
SCREEN_MODEL_FILE = "vision_model_quantized.onnx"
SCREEN_MODEL_URL = (
    f"https://huggingface.co/{SCREEN_MODEL_REPO}/resolve/{SCREEN_MODEL_REVISION}/onnx/"
    f"{SCREEN_MODEL_FILE}"
)
SCREEN_MODEL_DISK_GB = 0.5
# One frame every this many seconds; longer videos sample less often (keyframes, like motion).
SCREEN_STEP_S = 5
SCREEN_STEP_LONG_S = 10
SCREEN_LONG_MIN_S = 30 * 60
SCREEN_IMAGE_SIZE = 224
SCREEN_BATCH = 8
# CLIP's logit scale: softmax(100 * cosine similarity).
SCREEN_LOGIT_SCALE = 100.0
# Groups that are not worth clipping: menus, lobbies, character select, loading, black screens.
SCREEN_DULL_GROUPS = ("menu", "waiting")
# Dull share (smoothed over SCREEN_SMOOTH_S). Calibrated on the owner's Valorant stream: lobby and
# agent select runs 0.48-0.78, gameplay 0.14-0.45. At or below LOW the score keeps its value; at or
# above HIGH it is multiplied by SCREEN_FLOOR; linear in between.
SCREEN_DULL_LOW = 0.45
SCREEN_DULL_HIGH = 0.65
SCREEN_FLOOR = 0.15
SCREEN_SMOOTH_S = 30
SCREEN_MAX_THREADS = 2

# On-screen text (D-045): RapidOCR on 3 frames (offsets from the peak or likely cause) of the
# first candidates, scaled to this width (0.5-2 s a frame on this PC). Text on at least
# OVERLAY_SHARE of the frames read is a stream overlay and is dropped.
OCR_CANDIDATES_MAX = 16
OCR_OFFSETS_S = (-10.0, 0.0, 10.0)
OCR_WIDTH = 960
OCR_MIN_CONFIDENCE = 0.8
OCR_OVERLAY_SHARE = 0.5
OCR_TEXTS_MAX = 12

# Two-round selection (D-046): round 1 drafts REVIEW_DRAFT_FACTOR x the clips wanted (at most
# REVIEW_DRAFT_MAX); each draft is analysed closely from REVIEW_ZONE_S before its start to
# REVIEW_ZONE_S after its end (screen type and sounds every REVIEW_STEP_S, on-screen text
# every REVIEW_OCR_STEP_S, at most REVIEW_OCR_MAX frames, scene ends, transcript, a few
# frames); round 2 sends those descriptions (and the frames) back to the LLM, which keeps,
# fixes or drops each draft and picks the best.
REVIEW_DRAFT_FACTOR = 2
REVIEW_DRAFT_MAX = 12
# D-074: 45 s (was 20): the cause of a chase or the result of a challenge was outside a 20 s
# zone. The transcript is widened to the zone before the review (only missing parts).
REVIEW_ZONE_S = 45.0
REVIEW_STEP_S = 2
REVIEW_OCR_STEP_S = 4
REVIEW_OCR_MAX = 24
# Frames sent to the LLM per draft: offsets as shares of the clip (start, a third, two thirds,
# end) plus one REVIEW_AFTER_FRAME_S after the end; small JPEGs.
REVIEW_FRAME_SHARES = (0.0, 0.33, 0.67, 1.0)
REVIEW_AFTER_FRAME_S = 8.0
REVIEW_FRAME_WIDTH = 384
REVIEW_JPEG_QUALITY = 6
# A sound group at or above this is an action at that moment.
REVIEW_SOUND_MIN = 0.3
# Frames at least this dull (menu + waiting share) for REVIEW_DULL_ROWS rows in a row are a
# menu, death screen or round scoreboard: a scene end. The in-round scoreboard (TAB, "KDA",
# "LOADOUT") is not one: it showed mid-round on the owner's video, so those words are not
# round markers; a single dull frame is not one either. Calibrated on the owner's Valorant
# video: 0.52-0.76 at the death screen and round scoreboard, at most 0.44 during play.
REVIEW_DULL_MIN = 0.5
REVIEW_DULL_ROWS = 2
# On-screen words and spoken phrases that end a round or a scene (lowercase regexes).
SCENE_END_TEXT = (
    # OCR often drops spaces ("ROUND22", "MATCHPOINT", "PRESSTO BUY"), so they are optional.
    r"buy ?phase|press ?to ?buy|match ?point|round ?(won|lost|over)|\bround ?\d+\b|victory|"
    r"defeat|killed ?by|you died|spike ?(detonated|defused)|game over|wasted|busted|"
    r"mission (passed|failed)|respawn"
)
# Kills in speech and on screen (D-046 kill evidence); the first number words cover
# "I catch all three", "got two", "3k".
KILL_SPEECH = (
    r"\b(kill(s|ed)?|got (him|her|one|two|three|four|five|both)|"
    r"(catch|caught|killed|got|take|took) (all )?(two|three|four|five|both)|"
    r"ace|clutch(ed)?|one tap(ped)?|head ?shot|[2-5]k|1v[2-5]|multi ?kill|double|triple)\b"
)
KILL_TEXT = r"kill|eliminat|head ?shot|\bace\b|clutch|multi ?kill|double|triple|quadra"
SCENE_END_SPEECH = r"\b(new game|next game|next round|new round|round \d+|game \d+)\b"
# The review keeps clips between these lengths after its fixes.
REVIEW_MIN_S = 10.0
# Drafts analysed at the same time (each runs its own ffmpeg seeks and OCR).
REVIEW_WORKERS = 3

# Sound events (D-041): CED-mini audio tagging (AudioSet, 527 classes; Apache-2.0) through
# sherpa-onnx, int8, 47 MB archive downloaded at first use.
SOUND_MODEL_NAME = "sherpa-onnx-ced-mini-audio-tagging-2024-04-19"
SOUND_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/audio-tagging-models/"
    f"{SOUND_MODEL_NAME}.tar.bz2"
)
SOUND_MODEL_DISK_GB = 0.3
# Each window of audio is tagged once; 11-12 ms per window on this PC (4 h: about 90 s).
SOUND_WINDOW_S = 2
SOUND_MAX_THREADS = 2
# AudioSet classes in each event group; a group's value is its strongest class.
SOUND_GROUPS: dict[str, tuple[str, ...]] = {
    "gunfire": ("Gunshot, gunfire", "Machine gun", "Fusillade", "Artillery fire", "Cap gun"),
    "explosion": ("Explosion", "Boom", "Burst, pop"),
    "shouting": ("Shout", "Yell", "Screaming", "Battle cry", "Whoop", "Bellow",
                 "Children shouting"),
    "laughter": ("Laughter", "Giggle", "Snicker", "Belly laugh", "Chuckle, chortle"),
    "cheering": ("Cheering", "Applause", "Crowd", "Clapping"),
    "crash": ("Smash, crash", "Shatter", "Glass", "Breaking"),
    "vehicle": ("Skidding", "Tire squeal", "Siren", "Car alarm", "Vehicle horn, car horn, honking"),
    "speech": ("Speech",),
    "music": ("Music",),
}  # fmt: skip
# How much each group adds to the sound signal (speech and music are facts for the LLM only).
# D-076: the people (shouting, laughter, cheering) above the game: on the owner's streams
# gunfire was the strongest sound in 400-1160 two-second windows per video, laughter in
# 17-64, so gunfire alone decided the candidates.
SOUND_EXCITEMENT: dict[str, float] = {
    "gunfire": 0.3, "explosion": 0.6, "shouting": 1.0, "laughter": 1.0,
    "cheering": 0.8, "crash": 0.6, "vehicle": 0.3,
}  # fmt: skip
# Group values below this are not saved (keeps sound_events.json small).
SOUND_SAVE_MIN = 0.1

# LLM (docs/10). Timeout per call, temperatures, backoff waits on 429/5xx before giving up.
LLM_TIMEOUT_S = 90.0
LLM_SELECT_TEMPERATURE = 0.3
LLM_TRANSLITERATE_TEMPERATURE = 0.2
LLM_SCAN_TEMPERATURE = 0.2
LLM_BACKOFF_S = (2.0, 6.0, 15.0)
# Listing models and the connection test: the provider must answer within this time.
LLM_LIST_TIMEOUT_S = 20.0
# The "Test connection" button gives up after this long (batches keep LLM_TIMEOUT_S).
LLM_TEST_TIMEOUT_S = 20.0
# Prompt hygiene: each transcript/chat line is capped, and so is the whole prompt.
LLM_LINE_MAX_CHARS = 300
LLM_PROMPT_MAX_CHARS = 60000

# Clip length rules (D-035, replaces D-017): the moment decides, 15-60 s, up to 90 s when
# the LLM flags needs_extended. No user setting.
CLIP_MIN_S = 15.0
CLIP_TARGET_MIN_S = 15.0
# The shortest clip the app makes by itself (D-073): the context engine grows every chosen
# clip to this by whole sentences (a reviewed Valorant kill came out at 12 s). Clips the
# user trims or picks by hand keep CLIP_MIN_S.
AUTO_CLIP_MIN_S = 20.0
CLIP_STANDARD_MAX_S = 60.0
CLIP_EXTENDED_MAX_S = 90.0
CLIP_MIN_GAP_S = 30.0
# Sentence edges (D-033): a sentence also ends at a pause this long (Hinglish transcripts have
# little punctuation; on the owner's 4-hour stream 90% of pauses between words are < 0.64 s).
SENTENCE_PAUSE_S = 0.5
# Clip edges move to the nearest sentence start / end within this many seconds.
SENTENCE_SNAP_S = 6.0
# Room kept before the first word and after the last word, never into a neighbouring word.
CLIP_LEAD_PAD_S = 0.15
CLIP_TAIL_PAD_S = 0.25
# Speech check (D-033), after transcription: words per second in each candidate window. Full
# credit at SPEECH_FULL_WPS; a silent window keeps SPEECH_FLOOR of its score. Skipped when the
# windows together have under SPEECH_VIDEO_MIN_WPS (music, gameplay without commentary).
SPEECH_FULL_WPS = 1.0
SPEECH_FLOOR = 0.3
SPEECH_VIDEO_MIN_WPS = 0.5
# Clip times must stay within the candidate region widened by this much after it, and by
# CLIP_CONTEXT_BEFORE_S before it (D-044: room to start at the question or the setup);
# the prompt shows the transcript over the same range.
CLIP_REGION_MARGIN_S = 30.0
CLIP_CONTEXT_BEFORE_S = 90.0
# A clip whose first sentence starts with one of these words continues something said
# before (D-044); its start moves back by up to CONTEXT_FIX_SENTENCES sentences that
# begin within CONTEXT_FIX_REACH_S, as long as the clip stays within its maximum length.
DANGLING_STARTS = (
    "so", "and", "but", "because", "cause", "exactly", "yeah", "yes", "yep", "right",
    "which", "then", "also", "or", "that's", "thats", "anyway", "plus", "toh", "aur",
    "lekin", "par", "kyunki", "haan", "matlab", "isliye",
)  # fmt: skip
CONTEXT_FIX_SENTENCES = 2
CONTEXT_FIX_REACH_S = 25.0

# Rendering (docs/05, 11): ffmpeg timeout = base + this many seconds per second of clip;
# minimum free disk space before a render starts.
RENDER_TIMEOUT_BASE_S = 300.0
RENDER_TIMEOUT_PER_CLIP_S = 30.0
RENDER_MIN_FREE_GB = 1.0

# Contextual clipping (D-050): the highlight is the core moment; the clip is the smallest
# coherent window around it. Utterances group words by pauses, punctuation and speaker
# changes; a pause shorter than UTTERANCE_STRONG_PAUSE_S after a connector word ("and",
# "the", "ko", ...) does not end one (transcripts with little punctuation).
UTTERANCE_PAUSE_S = 0.6
UTTERANCE_STRONG_PAUSE_S = 1.2
# Utterances longer than this are split into pieces at a comma or the longest pause inside;
# a piece edge is an acceptable (soft) cut, the middle of a piece is not.
UTTERANCE_MAX_S = 15.0
UTTERANCE_CONNECTORS = (
    "and", "but", "or", "so", "because", "the", "a", "an", "to", "of", "in", "on", "with",
    "for", "my", "your", "is", "was", "if", "that", "like", "aur", "ki", "ka", "ke", "ko",
    "se", "mein", "toh", "par", "lekin",
)  # fmt: skip
# Boundary resolver: an edge inside an utterance moves to the utterance's edge when that is
# at most this far (start: back to its start; end: on to its end); otherwise the cut moves to
# the gap on the other side, away from the speech.
RESOLVE_START_EXPAND_S = 8.0
RESOLVE_END_EXPAND_S = 8.0
# Context events found before the core are included from this many seconds before them.
RESOLVE_SETUP_LEAD_S = 2.0
# Edges with nothing (no speech, no event) for longer than this are dead air and trimmed.
RESOLVE_DEAD_AIR_S = 5.0
# Payoff events at most this far apart belong to one burst (a multi-kill, a chase).
RESOLVE_BURST_GAP_S = 6.0
# Context analysed around a clip that has no close analysis (seconds before and after it).
CONTEXT_ZONE_S = 30.0
# Round-start banners within this of the previous one belong to the same buy phase; the
# same terminal banner (a death screen) within TERMINAL_MERGE_S is one event.
ROUND_START_MERGE_S = 40.0
TERMINAL_MERGE_S = 15.0
# A cut inside an utterance this close to a round/scene edge inside it is forced by the
# structure (talk across a round change): a soft defect, not a broken clip.
STRUCTURE_SLACK_S = 3.0
# Deterministic repair tries at most this many rounds of fixes before a clip is rejected.
REPAIR_MAX_ATTEMPTS = 3
# Validation tolerance: an edge within this of an utterance edge counts as on the edge.
EDGE_TOLERANCE_S = 0.3
# A clip is a duplicate of a better one when this share of its words are the same.
DUPLICATE_WORD_SHARE = 0.6
# A share of silent 2 s rows (no speech, no event) above this is "mostly silence" (soft).
SILENCE_SHARE_MAX = 0.7
# Final ranking (D-050): weighted factors, all 0-1. Coherence and context completeness carry
# much of the weight; hard validation rules run before scoring and are never outweighed.
CLIP_SCORE_WEIGHTS: dict[str, float] = {
    "entertainment": 0.30, "coherence": 0.20, "context": 0.15, "payoff": 0.15,
    "audio": 0.05, "visual": 0.05, "novelty": 0.05, "standalone": 0.05,
}  # fmt: skip
# Clips under this combined score are dropped, even when no clip would remain (D-071).
CLIP_SCORE_MIN = 0.25
# Quality bar (D-071): a clip is kept only when its LLM score (the reviewer's when the review
# judged it, else round 1's) is at least this. The clip count is a maximum: fewer clips pass
# rather than placeholders. Tune with `python -m app.cli.rate_clips`.
CLIP_QUALITY_MIN = 0.7
# Final check (D-083, replaces D-050's critic of flagged clips only): every chosen clip is
# judged as a stranger would see it, CRITIC_MAX_CLIPS clips per call. A clip whose setup or
# payoff lies outside it gets its edges moved there, or is dropped and the next clip is
# checked in its place, for at most CRITIC_ROUNDS calls per selection.
CRITIC_ENABLED = True
CRITIC_MAX_CLIPS = 5
CRITIC_ROUNDS = 3
# A requested edge counts as reached when the repaired edge lands within this of it.
CRITIC_EDGE_SLACK_S = 2.0
# What the final check shows around a clip: the last CRITIC_BEFORE_LINES lines before it,
# at most CRITIC_CLIP_LINES inside it and the first CRITIC_AFTER_LINES after it (per kind).
CRITIC_BEFORE_LINES = 25
CRITIC_CLIP_LINES = 60
CRITIC_AFTER_LINES = 15
# Quality floor (D-081): when fewer than CLIP_FLOOR clips pass the bar, the best clips the
# reviewer did not drop and that scored at least CLIP_FLOOR_SCORE_MIN fill up to it, marked
# as below the bar. A long stream always has a few clips worth a look; dropped ones never.
CLIP_FLOOR = 3
CLIP_FLOOR_SCORE_MIN = 0.5
# Batched drafting (D-080): candidates go to the LLM SELECT_BATCH_SIZE at a time, so each
# keeps enough transcript in the prompt; each batch names at most SELECT_BATCH_PICKS drafts
# and the best of all batches, by the checklist score, go on to the review.
SELECT_BATCH_SIZE = 10
SELECT_BATCH_PICKS = 4
# Without a review round, this many extra clips are built so a clip the context engine
# rejects can be replaced (D-050).
SELECT_SPARES = 2
# Montage clips (D-051): an action moment may skip quiet gaps inside it and join a setup said
# long before. A gap is quiet when nobody speaks and no event happens; it is skipped only
# when it is at least MONTAGE_GAP_MIN_S long, keeping MONTAGE_TAIL_S after the last beat and
# MONTAGE_LEAD_S before the next one, and only when that removes at least MONTAGE_SKIP_MIN_S.
MONTAGE_GAP_MIN_S = 5.0
MONTAGE_TAIL_S = 1.0
MONTAGE_LEAD_S = 1.5
MONTAGE_SKIP_MIN_S = 3.0
# Every part is at least this long; at most MONTAGE_MAX_PARTS parts (the longest gaps win).
MONTAGE_PART_MIN_S = 2.0
MONTAGE_MAX_PARTS = 5
# A moment whose span is longer than this is never made into a montage (it would be a story,
# not a moment).
MONTAGE_SPAN_MAX_S = 180.0
# A setup line the LLM named up to this long before the core becomes the montage's first
# part (GTA: "watch, I'll rob this bank" ... the robbery minutes later), at most
# MONTAGE_SETUP_MAX_S of speech.
MONTAGE_SETUP_REACH_S = 300.0
MONTAGE_SETUP_MAX_S = 8.0
# Audio fade at each join so the cut does not click.
MONTAGE_AUDIO_FADE_S = 0.08
# Payoffs of an action moment (the next kills of the round) chain into the clip while they
# are at most this far apart; the quiet waits between them are then skipped (D-051).
MONTAGE_CHAIN_GAP_S = 30.0
