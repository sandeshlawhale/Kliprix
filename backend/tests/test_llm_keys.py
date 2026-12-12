"""Several API keys (D-084): add saved and session keys, pick the one in use, delete any."""

import logging
import sqlite3
from pathlib import Path
from typing import Any

from alembic import command
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.db.migrate import alembic_config, upgrade_to_head
from app.main import create_app

GEMINI = "sk-test-not-a-real-key-gemini-1111"
OPENAI = "sk-test-not-a-real-key-openai-2222"
ROUTER = "sk-test-not-a-real-key-router-3333"


def key(api_key: str, kind: str, provider: str = "gemini", **extra: Any) -> dict[str, Any]:
    body = {"provider": provider, "model": f"{provider}-m", "api_key": api_key, "kind": kind}
    return body | extra


def _restart(config: AppConfig) -> TestClient:
    return TestClient(create_app(config), raise_server_exceptions=False)


def _listed(client: TestClient) -> list[tuple[str, str, str, bool]]:
    return [
        (k["name"], k["provider"], k["kind"], k["in_use"])
        for k in client.get("/api/llm/keys").json()["keys"]
    ]


def _in_use(client: TestClient) -> str | None:
    session = client.app.state.llm_session.get()  # type: ignore[attr-defined]
    return None if session is None else str(session.api_key)


def test_adding_keys_keeps_every_key_and_uses_the_new_one(
    client: TestClient, config: AppConfig
) -> None:
    first = client.post("/api/llm/keys", json=key(GEMINI, "saved", name="  Work  "))
    assert first.status_code == 201
    assert first.json() == {
        "id": first.json()["id"],
        "name": "Work",
        "provider": "gemini",
        "model": "gemini-m",
        "base_url": None,
        "kind": "saved",
        "in_use": True,
    }
    openai = client.post("/api/llm/keys", json=key(OPENAI, "session", "openai")).json()["id"]
    client.post("/api/llm/keys", json=key(ROUTER, "saved", "openrouter", use=False))
    assert _listed(client) == [
        ("Work", "gemini", "saved", False),
        ("OpenRouter", "openrouter", "saved", False),
        ("OpenAI", "openai", "session", True),
    ]
    assert _in_use(client) == OPENAI
    listing = client.get("/api/llm/keys")
    assert listing.json()["in_use"] == openai
    # No response ever holds a key, and no plain key is written under DATA_DIR.
    for text in (first.text, listing.text, client.get("/api/llm/session").text):
        assert all(secret not in text for secret in (GEMINI, OPENAI, ROUTER))
    logging.getLogger().handlers[0].flush()
    for path in config.data_dir.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert all(secret.encode() not in data for secret in (GEMINI, OPENAI, ROUTER)), path


def test_use_switches_keys_and_the_saved_one_used_last_loads_at_start(
    client: TestClient, config: AppConfig
) -> None:
    work = client.post("/api/llm/keys", json=key(GEMINI, "saved", name="Work")).json()["id"]
    home = client.post("/api/llm/keys", json=key(ROUTER, "saved", "openrouter")).json()["id"]
    temp = client.post("/api/llm/keys", json=key(OPENAI, "session", "openai")).json()["id"]
    assert _in_use(client) == OPENAI
    used = client.post(f"/api/llm/keys/{work}/use")
    assert used.status_code == 200 and used.json()["in_use"] is True
    assert _in_use(client) == GEMINI
    assert client.get("/api/llm/session").json()["saved"] == {
        "provider": "gemini",
        "model": "gemini-m",
    }
    # A session key in use does not change the saved key loaded at the next start.
    client.post(f"/api/llm/keys/{temp}/use")
    assert _in_use(client) == OPENAI
    client.close()
    with _restart(config) as again:
        assert _in_use(again) == GEMINI
        assert _listed(again) == [
            ("Work", "gemini", "saved", True),
            ("OpenRouter", "openrouter", "saved", False),
        ]
        again.post(f"/api/llm/keys/{home}/use")
    with _restart(config) as third:
        assert _in_use(third) == ROUTER


def test_deleting_keys(client: TestClient, config: AppConfig) -> None:
    saved = client.post("/api/llm/keys", json=key(GEMINI, "saved")).json()["id"]
    temp = client.post("/api/llm/keys", json=key(OPENAI, "session", "openai")).json()["id"]
    # Deleting the key in use leaves none in use; the other key stays.
    assert client.delete(f"/api/llm/keys/{temp}").status_code == 204
    assert client.get("/api/llm/session").json()["configured"] is False
    assert _listed(client) == [("Google Gemini", "gemini", "saved", False)]
    assert client.delete(f"/api/llm/keys/{temp}").json()["error"]["code"] == "NOT_FOUND"
    assert client.post(f"/api/llm/keys/{temp}/use").status_code == 404
    assert client.delete(f"/api/llm/keys/{saved}").status_code == 204
    assert _listed(client) == []
    with sqlite3.connect(config.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM llm_credentials").fetchone() == (0,)
    assert client.delete("/api/llm/keys/saved-999").status_code == 404


def test_a_tab_restores_its_session_keys_by_id(client: TestClient) -> None:
    restored = client.post(
        "/api/llm/keys", json=key(OPENAI, "session", "openai", id="0f8fad5b-d9cb-469f-a165")
    )
    assert restored.status_code == 201 and restored.json()["id"] == "0f8fad5b-d9cb-469f-a165"
    again = client.post(
        "/api/llm/keys", json=key(OPENAI, "session", "openai", id="0f8fad5b-d9cb-469f-a165")
    )
    assert again.status_code == 409 and again.json()["error"]["code"] == "CONFLICT"
    assert len(_listed(client)) == 1
    for bad in (
        key(OPENAI, "session", id="saved-123"),  # the saved keys' ids
        key(OPENAI, "session", id="SHORT"),
        key(GEMINI, "saved", id="0f8fad5b-d9cb-469f-a166"),  # saved keys get their own id
        key(GEMINI, "saved", name="x" * 41),
        key(GEMINI, "kept"),
        key(GEMINI, "saved", model=" "),
    ):
        assert client.post("/api/llm/keys", json=bad).status_code == 422, bad


def test_session_keys_are_hidden_from_logs_and_gone_after_a_restart(
    client: TestClient, config: AppConfig
) -> None:
    client.post("/api/llm/keys", json=key(OPENAI, "session", "openai"))
    client.post("/api/llm/keys", json=key(ROUTER, "session", "openrouter"))
    store = client.app.state.llm_session  # type: ignore[attr-defined]
    assert set(store.secrets()) == {OPENAI, ROUTER}
    client.close()
    with _restart(config) as again:
        assert _listed(again) == []
        assert again.get("/api/llm/session").json()["configured"] is False


def test_a_saved_key_that_cannot_be_read_is_removed_when_used(
    client: TestClient, config: AppConfig
) -> None:
    saved = client.post("/api/llm/keys", json=key(GEMINI, "saved", use=False)).json()["id"]
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("UPDATE llm_credentials SET api_key_enc = 'not-a-token'")
    response = client.post(f"/api/llm/keys/{saved}/use")
    assert response.status_code == 404
    assert "can't be read" in response.json()["error"]["message"]
    assert _listed(client) == []


def test_deleting_all_saved_keys_keeps_the_one_in_use_for_this_run(client: TestClient) -> None:
    client.post("/api/llm/keys", json=key(GEMINI, "saved", name="Work"))
    client.post("/api/llm/keys", json=key(ROUTER, "saved", "openrouter", use=False))
    assert client.delete("/api/llm/saved").status_code == 204
    assert _listed(client) == [("Work", "gemini", "session", True)]
    assert _in_use(client) == GEMINI


def test_the_d053_key_is_kept_and_used_at_start_after_the_upgrade(tmp_path: Path) -> None:
    url = f"sqlite:///{(tmp_path / 'app.sqlite').as_posix()}"
    command.upgrade(alembic_config(url), "0007")
    with sqlite3.connect(tmp_path / "app.sqlite") as conn:
        conn.execute(
            "INSERT INTO llm_credentials (id, provider, model, base_url, api_key_enc, saved_at)"
            " VALUES (1, 'gemini', 'gemini-x', NULL, 'token', '2026-11-24 10:00:00')"
        )
    upgrade_to_head(url)
    with sqlite3.connect(tmp_path / "app.sqlite") as conn:
        assert conn.execute("SELECT name, use_at_start FROM llm_credentials").fetchall() == [
            ("", 1)
        ]


def _downgraded(tmp_path: Path, marked: int | None) -> list[tuple[int, str]]:
    """Three saved keys, `marked` used at start; back to 0007 (D-053 reads only row 1)."""
    tmp_path.mkdir()
    url = f"sqlite:///{(tmp_path / 'app.sqlite').as_posix()}"
    upgrade_to_head(url)
    rows = [(4, "gemini", "2026-12-01"), (7, "openai", "2026-12-02")]
    rows.append((9, "anthropic", "2026-12-03"))
    with sqlite3.connect(tmp_path / "app.sqlite") as conn:
        conn.executemany(
            "INSERT INTO llm_credentials (id, name, provider, model, base_url, api_key_enc,"
            " use_at_start, saved_at) VALUES (?, '', ?, 'm', NULL, 'token', ?, ?)",
            [(row_id, provider, int(row_id == marked), day) for row_id, provider, day in rows],
        )
    command.downgrade(alembic_config(url), "0007")
    with sqlite3.connect(tmp_path / "app.sqlite") as conn:
        return conn.execute("SELECT id, provider FROM llm_credentials").fetchall()


def test_going_back_to_one_saved_key_keeps_the_one_used_at_start(tmp_path: Path) -> None:
    assert _downgraded(tmp_path / "a", marked=7) == [(1, "openai")]
    assert _downgraded(tmp_path / "b", marked=None) == [(1, "anthropic")]
