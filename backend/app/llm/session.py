"""The LLM session: provider, model, and API key, held in process memory only.

Never persisted, logged, or returned by the API (hard rule 4; saved keys are stored
encrypted by `app.db.repositories.llm_credentials`, D-053). Restarting the backend forgets
it. Thread-safe because the job runner (M7) reads it from another thread. Since D-084 the
store also keeps the keys added "for this session" so the user can switch between them.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime

from app.llm.providers import ProviderId


@dataclass(frozen=True)
class LlmSession:
    provider: ProviderId
    model: str
    api_key: str
    base_url: str | None

    def __repr__(self) -> str:
        # Keeps the key out of tracebacks and debug output.
        return f"LlmSession(provider={self.provider!r}, model={self.model!r}, api_key='***')"


@dataclass(frozen=True)
class SessionKey:
    """A key kept for this run only (D-084): never saved, gone when the backend stops."""

    id: str
    name: str
    session: LlmSession
    added_at: datetime


class LlmSessionStore:
    """The key in use (at most one) and the keys kept for this run only (D-084)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session: LlmSession | None = None
        self._active_id: str | None = None
        self._keys: dict[str, SessionKey] = {}

    def set(self, session: LlmSession, key_id: str | None = None) -> None:
        """Use `session` from now on; `key_id` names the key it comes from."""
        with self._lock:
            self._session = session
            self._active_id = key_id

    def get(self) -> LlmSession | None:
        with self._lock:
            return self._session

    def active_id(self) -> str | None:
        """The id of the key in use, if any."""
        with self._lock:
            return self._active_id if self._session is not None else None

    def clear(self) -> None:
        """Use no key and forget the session keys. Saved keys stay saved."""
        with self._lock:
            self._session = None
            self._active_id = None
            self._keys.clear()

    def stop_using(self, key_id: str) -> None:
        """Use no key when `key_id` is the one in use."""
        with self._lock:
            if self._active_id == key_id:
                self._session = None
                self._active_id = None

    def add_key(self, key: SessionKey) -> bool:
        """Keep `key` for this run; False when its id is taken."""
        with self._lock:
            if key.id in self._keys:
                return False
            self._keys[key.id] = key
            return True

    def key(self, key_id: str) -> SessionKey | None:
        with self._lock:
            return self._keys.get(key_id)

    def remove_key(self, key_id: str) -> bool:
        """Forget one session key; False if there is no such key."""
        with self._lock:
            return self._keys.pop(key_id, None) is not None

    def session_keys(self) -> list[SessionKey]:
        """The session keys, oldest first."""
        with self._lock:
            return sorted(self._keys.values(), key=lambda key: key.added_at)

    def secrets(self) -> tuple[str, ...]:
        """Values the log redactor must hide: every key held in memory."""
        with self._lock:
            values = [key.session.api_key for key in self._keys.values()]
            if self._session is not None:
                values.append(self._session.api_key)
            return tuple(dict.fromkeys(values))
