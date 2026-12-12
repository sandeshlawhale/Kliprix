"""Saved LLM keys (D-053, several since D-084): one row each, the API key encrypted with
`SecretBox`. The saved key used last is marked `use_at_start` and loaded on the next start.
"""

from __future__ import annotations

import logging

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.secret_box import SecretBox, SecretBoxError
from app.db.models import LlmCredentialRow, utc_now
from app.llm.providers import PROVIDERS_BY_ID
from app.llm.session import LlmSession

logger = logging.getLogger(__name__)

# A saved key's id in the API: this prefix and its row id. Session keys never use it.
SAVED_PREFIX = "saved-"


def key_id(row_id: int) -> str:
    return f"{SAVED_PREFIX}{row_id}"


def row_id_of(key: str) -> int | None:
    """The row id of a saved key's id; None for any other id."""
    digits = key.removeprefix(SAVED_PREFIX)
    if digits == key or not digits.isdigit() or len(digits) > 9:
        return None
    return int(digits)


def add(
    session: Session, box: SecretBox, llm: LlmSession, name: str, use_at_start: bool
) -> LlmCredentialRow:
    """Save another key; it never replaces one. The caller commits."""
    if use_at_start:
        _unmark(session)
    row = LlmCredentialRow(
        provider=llm.provider,
        model=llm.model,
        base_url=llm.base_url,
        api_key_enc=box.encrypt(llm.api_key),
        saved_at=utc_now(),
        name=name,
        use_at_start=1 if use_at_start else 0,
    )
    session.add(row)
    session.flush()
    return row


def rows(session: Session) -> list[LlmCredentialRow]:
    """Every saved key, oldest first."""
    query = select(LlmCredentialRow).order_by(LlmCredentialRow.saved_at, LlmCredentialRow.id)
    return list(session.scalars(query))


def get(session: Session, row_id: int) -> LlmCredentialRow | None:
    return session.get(LlmCredentialRow, row_id)


def open_row(session: Session, box: SecretBox, row: LlmCredentialRow) -> LlmSession | None:
    """The saved key, decrypted; None when it cannot be used.

    A row that cannot be decrypted (key file lost, other Windows user) or names an unknown
    provider is removed so the app asks for the key again. The caller commits.
    """
    if row.provider not in PROVIDERS_BY_ID:
        logger.warning("saved LLM key removed: unknown provider %s", row.provider)
        session.delete(row)
        return None
    try:
        api_key = box.decrypt(row.api_key_enc)
    except SecretBoxError:
        logger.warning("saved LLM key removed: it cannot be decrypted on this install")
        session.delete(row)
        return None
    return LlmSession(
        provider=PROVIDERS_BY_ID[row.provider].id,
        model=row.model,
        api_key=api_key,
        base_url=row.base_url,
    )


def at_start(session: Session) -> LlmCredentialRow | None:
    """The saved key loaded when the backend starts, if any."""
    query = (
        select(LlmCredentialRow)
        .where(LlmCredentialRow.use_at_start == 1)
        .order_by(LlmCredentialRow.saved_at.desc(), LlmCredentialRow.id.desc())
    )
    return session.scalars(query).first()


def load_at_start(session: Session, box: SecretBox) -> tuple[int, LlmSession] | None:
    """The row id and decrypted key to use from the start; None if there is none.
    The caller commits (an unreadable row is removed)."""
    row = at_start(session)
    if row is None:
        return None
    row_id = row.id
    opened = open_row(session, box, row)
    return (row_id, opened) if opened is not None else None


def mark_at_start(session: Session, row_id: int) -> None:
    """Load this saved key at the next start (it is the one used last). The caller commits."""
    _unmark(session)
    session.execute(
        update(LlmCredentialRow).where(LlmCredentialRow.id == row_id).values(use_at_start=1)
    )


def remove(session: Session, row_id: int) -> bool:
    """Delete one saved key; False if there is no such key. The caller commits."""
    row = session.get(LlmCredentialRow, row_id)
    if row is None:
        return False
    session.delete(row)
    return True


def clear(session: Session) -> None:
    """Delete every saved key. The caller commits."""
    session.execute(delete(LlmCredentialRow))


def _unmark(session: Session) -> None:
    session.execute(
        update(LlmCredentialRow).where(LlmCredentialRow.use_at_start == 1).values(use_at_start=0)
    )
