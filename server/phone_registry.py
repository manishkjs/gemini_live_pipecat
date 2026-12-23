"""Phone-call limits and state shared by every Cloud Run instance.

``VobizCallStore`` lives in one process, so with N instances a limit of 3 calls
becomes 3N and a call ended on one instance can still be answered by another.
This registry keeps the shared facts in one small document that is updated with
optimistic concurrency. Phone numbers and IP addresses are stored only as hashes.
"""
from __future__ import annotations

import hashlib
import threading
import time
from typing import Any, Optional

REGISTRY_DOC = "phone_calls"
_ENDED_TTL_SECS = 900.0
# Tolerate modest NTP skew across Cloud Run instances without pruning fresh timestamps.
_MAX_CLOCK_SKEW_SECS = 60.0


def _hash(value: str) -> str:
    return hashlib.sha256((value or "unknown").encode("utf-8")).hexdigest()[:24]


def _recent(times: Any, now: float, window: float) -> list[float]:
    return [t for t in times or [] if -_MAX_CLOCK_SKEW_SECS <= now - t < window]


def _prune(doc: dict[str, Any], now: float) -> dict[str, Any]:
    return {
        "active": {k: v for k, v in (doc.get("active") or {}).items() if v.get("exp", 0) > now},
        "ended": {k: t for k, t in (doc.get("ended") or {}).items() if now - t < _ENDED_TTL_SECS},
        "ip": dict(doc.get("ip") or {}),
        "num": dict(doc.get("num") or {}),
    }


class PhoneRegistry:
    """Cross-instance dial quota and call state on top of a shared session store."""

    def __init__(self, store: Any):
        self._store = store

    @property
    def enabled(self) -> bool:
        return self._store is not None

    def reserve(
        self,
        session_id: str,
        *,
        client_ip: str,
        to_number: str,
        max_concurrent: int,
        per_ip_limit: int,
        ip_window_secs: float,
        per_number_limit: int,
        number_window_secs: float,
        hold_secs: float,
        cancel_event: Optional[threading.Event] = None,
    ) -> tuple[bool, str]:
        """Atomically claim a call slot; ``hold_secs`` frees it if an instance dies mid-call."""
        if not self.enabled:
            return True, ""
        ip_key, num_key = _hash(client_ip), _hash(to_number)
        outcome = (True, "")

        def update(doc: dict[str, Any]) -> Optional[dict[str, Any]]:
            nonlocal outcome
            if cancel_event is not None and cancel_event.is_set():
                outcome = (False, "Reservation timed out.")
                return None
            now = time.time()
            state = _prune(doc, now)
            if session_id in state["ended"]:
                # A slow timed-out reserve must never resurrect a call that already ended.
                outcome = (False, "Call already ended.")
                return None
            if session_id in state["active"]:
                outcome = (True, "")
                return None
            state["ip"] = {k: v for k, t in state["ip"].items() if (v := _recent(t, now, ip_window_secs))}
            state["num"] = {
                k: v for k, t in state["num"].items() if (v := _recent(t, now, number_window_secs))
            }
            active = len(state["active"])
            if active >= max_concurrent:
                outcome = (
                    False,
                    f"Concurrent call limit reached ({active}/{max_concurrent}). "
                    "Wait for an active call to finish.",
                )
                return None
            if len(state["ip"].get(ip_key, [])) >= per_ip_limit:
                outcome = (False, f"Rate limit exceeded: max {per_ip_limit} calls per {int(ip_window_secs)}s from this client.")
                return None
            if len(state["num"].get(num_key, [])) >= per_number_limit:
                outcome = (False, f"Rate limit exceeded: max {per_number_limit} calls per {int(number_window_secs)}s to this number.")
                return None
            state["ip"].setdefault(ip_key, []).append(now)
            state["num"].setdefault(num_key, []).append(now)
            state["active"][session_id] = {"st": "ringing", "exp": now + hold_secs}
            outcome = (True, "")
            return state

        self._store.update_document(REGISTRY_DOC, update)
        return outcome

    def mark_connected(
        self,
        session_id: str,
        owner: Optional[str] = None,
        *,
        hold_secs: Optional[float] = None,
        allow_unreserved: bool = False,
        max_concurrent: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        """Atomically claim active audio ownership for ``session_id``.

        Returns one of ``disabled``, ``connected``, ``ended``, ``already_connected``,
        ``capacity_reached``, ``cancelled``, or ``unknown``.
        """
        if not self.enabled:
            return "disabled"
        status = "unknown"

        def update(doc: dict[str, Any]) -> Optional[dict[str, Any]]:
            nonlocal status
            if cancel_event is not None and cancel_event.is_set():
                status = "cancelled"
                return None
            now = time.time()
            state = _prune(doc, now)
            if session_id in state["ended"]:
                status = "ended"
                return None
            entry = state["active"].get(session_id)
            if entry is None:
                if allow_unreserved and hold_secs is not None and owner:
                    if max_concurrent is not None and len(state["active"]) >= max_concurrent:
                        status = "capacity_reached"
                        return None
                    state["active"][session_id] = {
                        "st": "connected",
                        "owner": owner,
                        "exp": now + hold_secs,
                    }
                    status = "connected"
                    return state
                status = "unknown"
                return None
            if entry.get("st") == "connected":
                if owner is not None and entry.get("owner") == owner:
                    status = "connected"
                else:
                    status = "already_connected"
                return None
            entry["st"] = "connected"
            if owner:
                entry["owner"] = owner
            if hold_secs is not None:
                entry["exp"] = now + hold_secs
            status = "connected"
            return state

        self._store.update_document(REGISTRY_DOC, update)
        return status

    def finish(self, session_id: str, *, owner: Optional[str] = None) -> bool:
        """Release the call slot and remember that the call is over.

        When ``owner`` is supplied, finishes ONLY if ``session_id`` is currently
        owned by ``owner``, so unowned ringing calls and active calls owned by
        other instances are never disturbed by stray or duplicate WebSockets.
        """
        if not self.enabled:
            return False
        finished = True

        def update(doc: dict[str, Any]) -> Optional[dict[str, Any]]:
            nonlocal finished
            now = time.time()
            state = _prune(doc, now)
            entry = state["active"].get(session_id)
            if owner is not None:
                if entry is None or entry.get("owner") != owner:
                    finished = False
                    return None
            elif session_id in state["ended"] and entry is None:
                finished = True
                return None
            state["active"].pop(session_id, None)
            state["ended"][session_id] = now
            finished = True
            return state

        self._store.update_document(REGISTRY_DOC, update)
        return finished

    def state(self, session_id: str) -> Optional[str]:
        """Return ``ringing``, ``connected``, ``ended`` or ``None`` when unknown."""
        if not self.enabled:
            return None
        doc = _prune(self._store.read_document(REGISTRY_DOC), time.time())
        if session_id in doc["ended"]:
            return "ended"
        return (doc["active"].get(session_id) or {}).get("st")


_registry: Optional[PhoneRegistry] = None


def get_phone_registry() -> PhoneRegistry:
    """Return the process-wide registry (disabled when no shared store is configured)."""
    global _registry
    if _registry is None:
        from shared_session_store import build_default_shared_store

        _registry = PhoneRegistry(build_default_shared_store())
    return _registry
