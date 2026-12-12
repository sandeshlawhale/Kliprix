"""LLM session endpoints (docs/07-api-contract.md, "LLM session").

`POST /api/llm/models` lists models live from the provider; `POST /api/llm/test` makes one
tiny completion. The user may add several keys (D-084) and picks the one in use: a key kept
"for this session" lives in memory; a saved key is kept in the database, encrypted (D-053),
and the saved key used last is loaded again on the next start. No response contains a key.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr
from sqlalchemy.orm import Session

from app.api.deps import DbDep
from app.config import LLM_TEST_TIMEOUT_S
from app.core.errors import ERROR_RESPONSES, AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.db.models import LlmCredentialRow, utc_now
from app.db.repositories import llm_credentials
from app.llm.client import LlmClient
from app.llm.models import list_models
from app.llm.providers import PROVIDERS, PROVIDERS_BY_ID, ProviderId
from app.llm.session import LlmSession, LlmSessionStore, SessionKey

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/llm", tags=["llm"], responses=ERROR_RESPONSES)

MAX_MODEL_ID_LENGTH = 200
MAX_API_KEY_LENGTH = 1000
MAX_KEY_NAME_LENGTH = 40
# A session key's id; a tab that restores its keys after a backend restart sends their ids.
KEY_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{7,63}$"


def get_store(request: Request) -> LlmSessionStore:
    store: LlmSessionStore = request.app.state.llm_session
    return store


StoreDep = Annotated[LlmSessionStore, Depends(get_store)]


def get_secret_box(request: Request) -> SecretBox:
    box: SecretBox = request.app.state.secret_box
    return box


BoxDep = Annotated[SecretBox, Depends(get_secret_box)]


class ProviderInfo(BaseModel):
    id: ProviderId
    label: str
    needs_base_url: bool


class SessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: ProviderId
    model: str = Field(min_length=1, max_length=MAX_MODEL_ID_LENGTH)
    api_key: SecretStr = Field(min_length=1, max_length=MAX_API_KEY_LENGTH)
    base_url: HttpUrl | None = None


class SavedSetup(BaseModel):
    """The setup saved in the database (its key is never returned)."""

    provider: ProviderId
    model: str


class SessionConfigured(BaseModel):
    configured: bool
    provider: ProviderId
    model: str
    saved: SavedSetup | None = None


class SessionStatus(BaseModel):
    """Whether a session is active, and what is saved for the next start. Never the key."""

    configured: bool
    provider: ProviderId | None = None
    model: str | None = None
    saved: SavedSetup | None = None


def _saved_setup(db: Session) -> SavedSetup | None:
    """The saved key loaded at the next start (D-084), if any."""
    row = llm_credentials.at_start(db)
    if row is None or row.provider not in PROVIDERS_BY_ID:
        return None
    return SavedSetup(provider=PROVIDERS_BY_ID[row.provider].id, model=row.model)


KeyKind = Literal["saved", "session"]


class LlmKey(BaseModel):
    """One key the user added (D-084). Never the key itself, nor any part of it."""

    id: str
    name: str
    provider: ProviderId
    model: str
    base_url: str | None
    kind: KeyKind
    in_use: bool


class KeysResponse(BaseModel):
    keys: list[LlmKey]
    # The id of the key in use, if it is one of `keys`.
    in_use: str | None = None


class AddKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: ProviderId
    model: str = Field(min_length=1, max_length=MAX_MODEL_ID_LENGTH)
    api_key: SecretStr = Field(min_length=1, max_length=MAX_API_KEY_LENGTH)
    base_url: HttpUrl | None = None
    name: str = Field(default="", max_length=MAX_KEY_NAME_LENGTH)
    kind: KeyKind
    use: bool = True
    # Session keys only: the id a tab already knows the key by (restoring after a restart).
    id: str | None = Field(default=None, pattern=KEY_ID_PATTERN)


def _clean_name(name: str, provider: ProviderId) -> str:
    """The key's name: the user's words on one line, else the provider's name."""
    cleaned = re.sub(r"\s+", " ", name).strip()
    return cleaned or PROVIDERS_BY_ID[provider].label


def _saved_key(row: LlmCredentialRow, in_use: str | None) -> LlmKey:
    key = llm_credentials.key_id(row.id)
    provider = PROVIDERS_BY_ID[row.provider].id
    return LlmKey(
        id=key,
        name=_clean_name(row.name, provider),
        provider=provider,
        model=row.model,
        base_url=row.base_url,
        kind="saved",
        in_use=key == in_use,
    )


def _session_key(key: SessionKey, in_use: str | None) -> LlmKey:
    return LlmKey(
        id=key.id,
        name=key.name,
        provider=key.session.provider,
        model=key.session.model,
        base_url=key.session.base_url,
        kind="session",
        in_use=key.id == in_use,
    )


def _add_key(body: AddKeyRequest, store: LlmSessionStore, box: SecretBox, db: Session) -> LlmKey:
    """Add a key (never replacing one) and use it when asked.

    Errors: VALIDATION_ERROR as for `_session_from`, or an `id` for a saved key; CONFLICT
    when a session key with this `id` is already kept.
    """
    session = _session_from(body.provider, body.model, body.api_key, body.base_url)
    name = _clean_name(body.name, body.provider)
    if body.kind == "saved":
        if body.id is not None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "A saved key gets its id from Kliprix.")
        row = llm_credentials.add(db, box, session, name, use_at_start=body.use)
        db.commit()
        key = llm_credentials.key_id(row.id)
    else:
        key = body.id or uuid.uuid4().hex
        if llm_credentials.row_id_of(key) is not None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "This id is kept for saved keys.")
        if not store.add_key(SessionKey(key, name, session, utc_now())):
            raise AppError(ErrorCode.CONFLICT, "This key is already kept for this session.")
    if body.use:
        store.set(session, key)
    logger.info(
        "LLM key added kind=%s provider=%s model=%s in_use=%s",
        body.kind, session.provider, session.model, body.use,
    )  # fmt: skip
    return LlmKey(
        id=key,
        name=name,
        provider=session.provider,
        model=session.model,
        base_url=session.base_url,
        kind=body.kind,
        in_use=body.use,
    )


@router.get("/providers")
def list_providers() -> list[ProviderInfo]:
    """The providers the user can pick."""
    return [
        ProviderInfo(id=p.id, label=p.label, needs_base_url=p.needs_base_url) for p in PROVIDERS
    ]


class ModelsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: ProviderId
    api_key: SecretStr = Field(min_length=1, max_length=MAX_API_KEY_LENGTH)
    base_url: HttpUrl | None = None


class ModelEntry(BaseModel):
    id: str
    label: str


class ModelsResponse(BaseModel):
    models: list[ModelEntry]


class TestResponse(BaseModel):
    ok: bool
    latency_ms: int


def _session_from(
    provider: ProviderId, model: str, api_key: SecretStr, base_url: HttpUrl | None
) -> LlmSession:
    """Validated session values.

    Errors: VALIDATION_ERROR if the key or model is blank, or base_url is missing for
    `openai_compatible` / given for a provider that does not use it.
    """
    key = api_key.get_secret_value().strip()
    model = model.strip()
    if not key or not model:
        raise AppError(ErrorCode.VALIDATION_ERROR, "Model and API key must not be blank.")
    _check_base_url(provider, base_url)
    return LlmSession(
        provider=provider,
        model=model,
        api_key=key,
        base_url=str(base_url) if base_url is not None else None,
    )


def _check_base_url(provider: ProviderId, base_url: HttpUrl | None) -> None:
    needs_base_url = PROVIDERS_BY_ID[provider].needs_base_url
    if needs_base_url and base_url is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, "This provider needs a base URL.")
    if not needs_base_url and base_url is not None:
        raise AppError(ErrorCode.VALIDATION_ERROR, "This provider does not use a base URL.")


@router.post("/models")
def post_models(body: ModelsRequest, request: Request) -> ModelsResponse:
    """Models the key can use, fetched live from the provider.

    Errors: LLM_AUTH_FAILED when the provider refuses or cannot be reached.
    """
    key = body.api_key.get_secret_value().strip()
    if not key:
        raise AppError(ErrorCode.VALIDATION_ERROR, "The API key must not be blank.")
    _check_base_url(body.provider, body.base_url)
    base_url = str(body.base_url) if body.base_url is not None else None
    models = list_models(body.provider, key, base_url, request.app.state.llm_fetch)
    return ModelsResponse(models=[ModelEntry(id=m.id, label=m.label) for m in models])


@router.post("/test")
def post_test(body: SessionRequest, request: Request) -> TestResponse:
    """One tiny completion with these settings; reports the round-trip time.

    Errors: LLM_AUTH_FAILED, LLM_RATE_LIMITED, LLM_BAD_RESPONSE.
    """
    session = _session_from(body.provider, body.model, body.api_key, body.base_url)
    # One attempt with a short timeout: the button should answer quickly.
    client = LlmClient(
        session,
        completion=request.app.state.llm_completion,
        backoff_s=(),
        timeout_s=LLM_TEST_TIMEOUT_S,
    )
    started = time.monotonic()
    client.ping()
    return TestResponse(ok=True, latency_ms=round((time.monotonic() - started) * 1000))


@router.get("/keys")
def get_keys(store: StoreDep, db: DbDep) -> KeysResponse:
    """Every key the user added, saved ones first, and which one is in use (D-084)."""
    in_use = store.active_id()
    keys = [
        _saved_key(row, in_use)
        for row in llm_credentials.rows(db)
        if row.provider in PROVIDERS_BY_ID
    ]
    keys += [_session_key(key, in_use) for key in store.session_keys()]
    found = any(key.in_use for key in keys)
    return KeysResponse(keys=keys, in_use=in_use if found else None)


@router.post("/keys", status_code=201)
def post_key(body: AddKeyRequest, store: StoreDep, box: BoxDep, db: DbDep) -> LlmKey:
    """Add a key, saved (encrypted) or for this session only, and use it unless `use` is
    false. Adding never removes another key.

    Errors: VALIDATION_ERROR, CONFLICT (a session key with this `id` is already kept).
    """
    return _add_key(body, store, box, db)


@router.post("/keys/{key_id}/use")
def use_key(key_id: str, store: StoreDep, box: BoxDep, db: DbDep) -> LlmKey:
    """Use this key from now on. A saved key is also the one loaded at the next start.

    Errors: NOT_FOUND when there is no such key, or a saved key cannot be read on this PC
    any more (it is removed).
    """
    row_id = llm_credentials.row_id_of(key_id)
    if row_id is None:
        kept = store.key(key_id)
        if kept is None:
            raise AppError(ErrorCode.NOT_FOUND, "This key is no longer there. Add it again.")
        store.set(kept.session, kept.id)
        return _session_key(kept, kept.id)
    row = llm_credentials.get(db, row_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "This key is no longer there. Add it again.")
    entry = _saved_key(row, key_id) if row.provider in PROVIDERS_BY_ID else None
    session = llm_credentials.open_row(db, box, row)
    if session is None or entry is None:
        db.commit()
        raise AppError(
            ErrorCode.NOT_FOUND,
            "This saved key can't be read on this PC any more, so it was removed. Add it again.",
        )
    llm_credentials.mark_at_start(db, row_id)
    db.commit()
    store.set(session, key_id)
    logger.info("LLM key in use provider=%s model=%s", session.provider, session.model)
    return entry


@router.delete("/keys/{key_id}", status_code=204)
def delete_key(key_id: str, store: StoreDep, db: DbDep) -> Response:
    """Delete a key: a saved key from the database, a session key from memory. Deleting the
    key in use leaves no key in use.

    Errors: NOT_FOUND when there is no such key.
    """
    row_id = llm_credentials.row_id_of(key_id)
    if row_id is None:
        found = store.remove_key(key_id)
    else:
        found = llm_credentials.remove(db, row_id)
        db.commit()
    if not found:
        raise AppError(ErrorCode.NOT_FOUND, "This key is no longer there.")
    store.stop_using(key_id)
    logger.info("LLM key deleted kind=%s", "session" if row_id is None else "saved")
    return Response(status_code=204)


@router.put("/session")
def put_session(body: SessionRequest, store: StoreDep, box: BoxDep, db: DbDep) -> SessionConfigured:
    """Add a key for this session only and use it (as `POST /api/llm/keys`, D-084).

    Errors: VALIDATION_ERROR if the key or model is blank, or base_url is missing for
    `openai_compatible` / given for a provider that does not use it.
    """
    added = _add_key(_as_new_key(body, "session"), store, box, db)
    return SessionConfigured(
        configured=True, provider=added.provider, model=added.model, saved=_saved_setup(db)
    )


@router.get("/session")
def get_session(store: StoreDep, db: DbDep) -> SessionStatus:
    """The key in use (provider and model), if any, and the saved key loaded at start."""
    session = store.get()
    saved = _saved_setup(db)
    if session is None:
        return SessionStatus(configured=False, saved=saved)
    return SessionStatus(
        configured=True, provider=session.provider, model=session.model, saved=saved
    )


@router.delete("/session", status_code=204)
def delete_session(store: StoreDep) -> Response:
    """Use no key and forget the session keys in memory. Saved keys stay saved."""
    store.clear()
    return Response(status_code=204)


@router.put("/saved")
def put_saved(body: SessionRequest, store: StoreDep, box: BoxDep, db: DbDep) -> SessionConfigured:
    """Save another key (encrypted) and use it now (as `POST /api/llm/keys`, D-084).

    It is loaded again when the backend starts (D-053).
    Errors: VALIDATION_ERROR as for `PUT /api/llm/session`.
    """
    added = _add_key(_as_new_key(body, "saved"), store, box, db)
    logger.info("LLM setup saved provider=%s model=%s", added.provider, added.model)
    return SessionConfigured(
        configured=True, provider=added.provider, model=added.model, saved=_saved_setup(db)
    )


@router.delete("/saved", status_code=204)
def delete_saved(store: StoreDep, db: DbDep) -> Response:
    """Delete every saved key. A saved key in use stays in use for this run, as a session
    key (D-053: the current session keeps running)."""
    in_use = store.active_id()
    row_id = llm_credentials.row_id_of(in_use) if in_use is not None else None
    session = store.get()
    if row_id is not None and session is not None:
        row = llm_credentials.get(db, row_id)
        name = _clean_name(row.name if row is not None else "", session.provider)
        kept = SessionKey(uuid.uuid4().hex, name, session, utc_now())
        store.add_key(kept)
        store.set(session, kept.id)
    llm_credentials.clear(db)
    db.commit()
    logger.info("saved LLM keys deleted")
    return Response(status_code=204)


def _as_new_key(body: SessionRequest, kind: KeyKind) -> AddKeyRequest:
    return AddKeyRequest(
        provider=body.provider,
        model=body.model,
        api_key=body.api_key,
        base_url=body.base_url,
        kind=kind,
    )
