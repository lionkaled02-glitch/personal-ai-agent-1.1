"""Cooperative cancellation tokens for missions and subtasks (Phase 2 / M2a).

Design (PHASE2_ARCHITECTURE.md §3.4.1):

- A :class:`CancellationToken` is an explicit object backed by a
  ``threading.Event``. A child token links to its parent (mission → child,
  depth ≤ 2), so a mission cancel from **any** thread is visible to every
  child immediately, without any thread inheriting a context.
- The token travels between threads only as an explicit function argument.
  :func:`cancellation_scope` installs it in a ``ContextVar`` on the thread
  that actually runs ``Agent.run``, and always resets it in ``finally``, so a
  reused pool thread returns to "no token" even if the job raised.
- The ContextVar is a same-thread carrier from the worker function down to
  the executor/agent check points. Nothing relies on ContextVar inheritance
  in either direction, and tools must never read it.
- No token in scope means no cancellation checks: plain tasks behave exactly
  as before (D11).

Cancellation is cooperative only. Nothing here interrupts a running tool or
model call; the executor and agent stop at their next check point.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

_MAX_REASON_CHARS = 200


class CancellationToken:
    """A thread-safe, idempotent cancel flag with an optional parent link."""

    __slots__ = ("_event", "_lock", "_parent", "_reason")

    def __init__(self, parent: CancellationToken | None = None) -> None:
        if parent is not None and parent.parent is not None:
            raise ValueError("cancellation tokens are limited to depth 2 (mission -> child)")
        self._parent = parent
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason: str | None = None

    @property
    def parent(self) -> CancellationToken | None:
        return self._parent

    def set(self, reason: str) -> bool:
        """Request cancellation. Idempotent: the first reason wins.

        Returns True only for the call that actually set this token.
        """
        text = (reason or "cancelled").strip()[:_MAX_REASON_CHARS] or "cancelled"
        with self._lock:
            if self._event.is_set():
                return False
            self._reason = text
            self._event.set()
            return True

    def is_set(self) -> bool:
        """True if this token or its parent was set."""
        if self._event.is_set():
            return True
        return self._parent is not None and self._parent.is_set()

    @property
    def reason(self) -> str | None:
        """This token's reason, else the parent's reason, else None."""
        if self._event.is_set():
            with self._lock:
                return self._reason
        if self._parent is not None:
            return self._parent.reason
        return None

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"CancellationToken(set={self.is_set()}, reason={self.reason!r})"


_current: ContextVar[CancellationToken | None] = ContextVar(
    "agent_core_cancellation_token", default=None
)


def current_cancellation() -> CancellationToken | None:
    """The token installed on *this* thread by :func:`cancellation_scope`."""
    return _current.get()


def active_cancellation() -> CancellationToken | None:
    """The current token, only if it has been set (used by check points)."""
    token = _current.get()
    if token is not None and token.is_set():
        return token
    return None


@contextmanager
def cancellation_scope(token: CancellationToken | None) -> Iterator[CancellationToken | None]:
    """Install ``token`` (or explicitly *no* token) for the current thread.

    Must be entered on the thread that runs the agent. The previous value is
    restored in ``finally``, even when the body raises.
    """
    ctx_token: Token[CancellationToken | None] = _current.set(token)
    try:
        yield token
    finally:
        _current.reset(ctx_token)
