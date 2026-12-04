import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.main import create_app
from app.pipeline.review import VideoReaders

FRONTEND_ORIGIN = "http://localhost:3000"


def pytest_configure(config: pytest.Config) -> None:
    """Refuse fd-level output capture on Windows (AA-063).

    MediaPipe's LiteRT logs through a Windows stderr HANDLE it keeps from its first log.
    pytest's fd capture `dup2`s fd 2 at every test phase, which closes that handle; when a
    thread then opens the next test's SQLite file and gets the same handle value, LiteRT's
    "INFO: Creating LiteRT environment" lines are written into the database pages and the
    test fails with "database disk image is malformed". `--capture=sys` (pyproject addopts)
    never touches fd 2; `-s` is safe too."""
    if sys.platform == "win32" and config.getoption("capture") == "fd":
        raise pytest.UsageError(
            "use --capture=sys or -s on Windows: fd capture lets native logs corrupt the "
            "test databases (see tests/conftest.py)"
        )


@pytest.fixture(autouse=True)
def _no_model_downloads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The optional model stages (screen type D-040, sound events D-041, on-screen text
    D-045) load real models
    at first use; tests run the pipeline without them unless a test sets them up itself."""
    monkeypatch.setattr("app.jobs.video_pipeline.run_screen", lambda *_a, **_k: None)
    monkeypatch.setattr("app.jobs.video_pipeline.run_sound", lambda *_a, **_k: None)
    monkeypatch.setattr("app.jobs.video_pipeline.read_frames", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "app.jobs.video_pipeline.video_readers",
        lambda *_a, **_k: VideoReaders(screens=None, text=None, frame=None),
    )


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    """A config whose DATA_DIR is a fresh temp folder (path contains a space on purpose)."""
    return AppConfig(
        backend_host="127.0.0.1",
        backend_port=8000,
        allowed_origin=FRONTEND_ORIGIN,
        data_dir=tmp_path / "data dir",
        log_level="INFO",
        ffmpeg_path=None,
    )


@pytest.fixture
def client(config: AppConfig) -> Iterator[TestClient]:
    with TestClient(create_app(config), raise_server_exceptions=False) as test_client:
        yield test_client
