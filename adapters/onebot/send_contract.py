"""OneBot outbound send contract and in-process idempotency primitives.

This module intentionally has no NoneBot dependency so the delivery contract can be
unit-tested in the core development environment.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from clonoth_sdk.types import DeliveryContext as OutboundSendContext


class OneBotSendError(RuntimeError):
    """A classified outbound failure.

    ``retryable`` means a retry is believed not to duplicate a successfully delivered
    message. Ambiguous acknowledgement timeouts are therefore non-retryable.
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        ambiguous_ack: bool = False,
        definitely_not_sent: bool = False,
        cause: BaseException | None = None,
    ):
        super().__init__(message)
        self.retryable = retryable
        self.ambiguous_ack = ambiguous_ack
        self.definitely_not_sent = definitely_not_sent
        self.cause = cause


class OneBotAttachmentBatchError(OneBotSendError):
    """One or more attachments failed after all batch items were attempted."""

    def __init__(self, errors: list[BaseException]):
        self.errors = tuple(errors)
        retryable = all(getattr(error, "retryable", False) is True for error in errors)
        ambiguous = any(getattr(error, "ambiguous_ack", False) is True for error in errors)
        super().__init__(
            f"{len(errors)} OneBot attachment(s) failed: "
            + "; ".join(str(error) for error in errors),
            retryable=retryable,
            ambiguous_ack=ambiguous,
        )


class OneBotAmbiguousAckError(OneBotSendError):
    """Platform may have accepted the send; automatic replay is unsafe."""

    def __init__(self, message: str, *, cause: BaseException | None = None):
        super().__init__(message, retryable=False, ambiguous_ack=True, cause=cause)


class OneBotSendNotStartedError(OneBotSendError):
    """Cancellation/failure happened before platform send began; release is safe."""

    def __init__(self, message: str, *, cause: BaseException | None = None):
        super().__init__(
            message, retryable=True, definitely_not_sent=True, cause=cause,
        )


class OneBotNotConnectedError(OneBotSendError):
    """No QQ bot is connected (adapter just started, NapCat reconnecting); nothing was sent.

    A transient state, not a contract violation: the outbox retries with backoff.
    """

    def __init__(self, message: str, *, cause: BaseException | None = None):
        super().__init__(message, retryable=True, definitely_not_sent=True, cause=cause)


class OneBotSendContractError(OneBotSendError):
    """Invalid local send request; retrying without changing inputs cannot help."""

    def __init__(self, message: str):
        super().__init__(message, retryable=False)


class IdempotencyOwnershipError(OneBotSendError):
    """A stale logical-send owner attempted to commit/release a claim."""

    def __init__(self, key: str):
        super().__init__(f"OneBot idempotency ownership lost: {key}", retryable=True)
        self.key = key


class OneBotSendInProgress(OneBotSendError):
    """Another owner still holds the same logical delivery claim."""

    def __init__(self, key: str):
        super().__init__(f"OneBot send already in progress: {key}", retryable=True)
        self.key = key


@dataclass(frozen=True)
class IdempotencyClaim:
    key: str
    acquired: bool
    state: str
    owner: str = ""


class TwoPhaseIdempotencyStore:
    """SQLite/WAL pending→sent idempotency store spanning callback and restarts."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        pending_ttl: float = 900.0,
        sent_ttl: float = 7 * 24 * 3600.0,
        max_items: int = 50_000,
        clock: Callable[[], float] = time.time,
    ) -> None:
        root = Path(os.environ.get("CLONOTH_WORKSPACE") or Path.cwd())
        configured = Path(path) if path is not None else Path("data/onebot_outbound_idempotency.sqlite3")
        self.path = (configured if configured.is_absolute() else root / configured).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.pending_ttl = max(300.0, pending_ttl)
        self.lease_seconds = self.pending_ttl
        self.sent_ttl = sent_ttl
        self.max_items = max_items
        self._clock = clock
        self._lock = asyncio.Lock()
        self._db = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA busy_timeout=30000")
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS claims (key TEXT PRIMARY KEY,state TEXT NOT NULL,updated REAL NOT NULL,owner TEXT NOT NULL,lease_until REAL NOT NULL DEFAULT 0,retention_until REAL NOT NULL DEFAULT 0,platform_message_id TEXT NOT NULL DEFAULT '',last_error TEXT NOT NULL DEFAULT '')"
            )
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(claims)")}
            if "lease_until" not in columns:
                self._db.execute("ALTER TABLE claims ADD COLUMN lease_until REAL NOT NULL DEFAULT 0")
            if "retention_until" not in columns:
                self._db.execute("ALTER TABLE claims ADD COLUMN retention_until REAL NOT NULL DEFAULT 0")
            if "platform_message_id" not in columns:
                self._db.execute("ALTER TABLE claims ADD COLUMN platform_message_id TEXT NOT NULL DEFAULT ''")
            if "last_error" not in columns:
                self._db.execute("ALTER TABLE claims ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
            self._db.execute("COMMIT")
        except Exception:
            self._db.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self._db.close()

    def _prune_locked(self, now: float) -> None:
        self._db.execute(
            "DELETE FROM claims WHERE state='pending' AND lease_until<=?",
            (now,),
        )
        self._db.execute(
            "DELETE FROM claims WHERE state='sent' AND retention_until>0 AND retention_until<=?",
            (now,),
        )
        count = int(self._db.execute("SELECT COUNT(*) FROM claims").fetchone()[0])
        if self.max_items > 0 and count > self.max_items:
            # Never prune a valid pending owner merely to satisfy the bound. Remove
            # oldest sent tombstones only; pending rows may temporarily exceed it.
            self._db.execute(
                "DELETE FROM claims WHERE key IN (SELECT key FROM claims WHERE state='sent' ORDER BY updated LIMIT ?)",
                (count - self.max_items,),
            )

    async def begin(self, key: str) -> IdempotencyClaim:
        if not key:
            raise OneBotSendContractError("idempotency key must not be empty")
        async with self._lock:
            now = self._clock()
            owner = uuid.uuid4().hex
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._prune_locked(now)
                row = self._db.execute(
                    "SELECT state,last_error FROM claims WHERE key=?", (key,)
                ).fetchone()
                if row is not None and str(row[0]) == "ambiguous":
                    raise OneBotAmbiguousAckError(
                        f"OneBot delivery is dead-lettered as ambiguous: {key} ({row[1]})"
                    )
                if row is not None:
                    self._db.execute("COMMIT")
                    return IdempotencyClaim(key=key, acquired=False, state=str(row[0]))
                self._db.execute(
                    "INSERT INTO claims(key,state,updated,owner,lease_until) VALUES(?, 'pending', ?, ?, ?)",
                    (key, now, owner, now + self.lease_seconds),
                )
                self._db.execute("COMMIT")
                return IdempotencyClaim(key=key, acquired=True, state="pending", owner=owner)
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    async def heartbeat(self, claim: IdempotencyClaim) -> float:
        if not claim.acquired:
            raise IdempotencyOwnershipError(claim.key)
        async with self._lock:
            now = self._clock()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute(
                    "UPDATE claims SET updated=?,lease_until=? WHERE key=? AND state='pending' AND owner=?",
                    (now, now + self.lease_seconds, claim.key, claim.owner),
                )
                if cursor.rowcount != 1:
                    raise IdempotencyOwnershipError(claim.key)
                self._prune_locked(now)
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return now + self.lease_seconds

    async def commit(
        self, claim: IdempotencyClaim, *, sent_ttl: float | None = None,
    ) -> None:
        if not claim.acquired:
            raise IdempotencyOwnershipError(claim.key)
        async with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                now = self._clock()
                ttl = self.sent_ttl if sent_ttl is None else max(1.0, sent_ttl)
                cursor = self._db.execute(
                    "UPDATE claims SET state='sent',updated=?,owner='',lease_until=0,retention_until=? WHERE key=? AND state='pending' AND owner=?",
                    (now, now + ttl, claim.key, claim.owner),
                )
                if cursor.rowcount != 1:
                    raise IdempotencyOwnershipError(claim.key)
                self._prune_locked(now)
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    async def mark_ambiguous(
        self,
        claim: IdempotencyClaim,
        *,
        platform_message_id: str = "",
        error: BaseException | str = "cancelled during platform acknowledgement",
    ) -> None:
        if not claim.acquired:
            raise IdempotencyOwnershipError(claim.key)
        detail = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
        async with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute(
                    """UPDATE claims SET state='ambiguous',updated=?,owner='',lease_until=0,
                    platform_message_id=?,last_error=?
                    WHERE key=? AND state='pending' AND owner=?""",
                    (self._clock(), str(platform_message_id), detail[:2000], claim.key, claim.owner),
                )
                if cursor.rowcount != 1:
                    raise IdempotencyOwnershipError(claim.key)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    async def release(self, claim: IdempotencyClaim) -> None:
        if not claim.acquired:
            raise IdempotencyOwnershipError(claim.key)
        async with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute(
                    "DELETE FROM claims WHERE key=? AND state='pending' AND owner=?",
                    (claim.key, claim.owner),
                )
                if cursor.rowcount != 1:
                    raise IdempotencyOwnershipError(claim.key)
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    async def state(self, key: str) -> str | None:
        async with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._prune_locked(self._clock())
                row = self._db.execute("SELECT state FROM claims WHERE key=?", (key,)).fetchone()
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            return str(row[0]) if row else None

    async def wait_for_resolution(self, key: str, timeout: float = 30.0) -> str | None:
        """Wait for the owner; raise an explicit retryable conflict on timeout."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = await self.state(key)
            if state != "pending":
                return state
            await asyncio.sleep(0.02)
        raise OneBotSendInProgress(key)


async def protected_claim_send(
    store: TwoPhaseIdempotencyStore,
    claim: IdempotencyClaim,
    operation: Callable[[], Awaitable[Any]],
    *,
    sent_ttl: float | None = None,
    message_id_getter: Callable[[Any], str] = lambda result: str(result or ""),
) -> Any:
    """Shield platform send+commit and persist unknown cancellation as ambiguous."""
    async def send_and_commit() -> Any:
        try:
            result = await operation()
        except asyncio.CancelledError as exc:
            await asyncio.shield(store.mark_ambiguous(claim, error=exc))
            raise OneBotAmbiguousAckError(
                f"OneBot send cancelled with ambiguous acknowledgement: {claim.key}",
                cause=exc,
            ) from exc
        except Exception as exc:
            classified = classify_send_exception(exc)
            if classified.ambiguous_ack:
                await store.mark_ambiguous(claim, error=classified)
            else:
                await store.release(claim)
            raise classified from exc

        platform_message_id = message_id_getter(result)
        try:
            await store.commit(claim, sent_ttl=sent_ttl)
        except asyncio.CancelledError as exc:
            await asyncio.shield(store.mark_ambiguous(
                claim, platform_message_id=platform_message_id, error=exc,
            ))
            raise OneBotAmbiguousAckError(
                f"OneBot commit cancelled after platform send: {claim.key}", cause=exc,
            ) from exc
        except Exception as exc:
            await store.mark_ambiguous(
                claim, platform_message_id=platform_message_id, error=exc,
            )
            raise OneBotAmbiguousAckError(
                f"OneBot platform sent but idempotency commit failed: {claim.key}",
                cause=exc,
            ) from exc
        return result

    protected = asyncio.create_task(send_and_commit())
    while True:
        try:
            return await asyncio.shield(protected)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and hasattr(current, "uncancel"):
                current.uncancel()
            if protected.done():
                return protected.result()


def validate_send_request(bot: Any, target: Mapping[str, Any] | None) -> str:
    """Validate mandatory routing inputs and return the normalized target identity."""
    if bot is None:
        raise OneBotNotConnectedError("OneBot send: QQ bot not connected")
    if target is None:
        raise OneBotSendContractError("OneBot send missing target")
    return target_identity(target)


def classify_send_exception(exc: BaseException) -> OneBotSendError:
    """Classify known OneBot/NapCat failures by retry safety."""
    if isinstance(exc, OneBotSendError):
        return exc
    # nonebot：连接已不在（ApiNotAvailable）或发帧时 WebSocket 已关（WebSocketClosed），请求都没发出去。
    if any(cls.__name__ in ("ApiNotAvailable", "WebSocketClosed") for cls in type(exc).__mro__):
        return OneBotNotConnectedError(f"OneBot connection unavailable: {type(exc).__name__}: {exc}", cause=exc)
    text = f"{getattr(exc, 'message', '') or ''} {getattr(exc, 'wording', '') or ''} {exc}".lower()
    ambiguous_timeout = "timeout" in text and (
        "sendmsg" in text
        or "call api" in text
        or "networkerror" in text
        or "network error" in text
    )
    retryable = bool(
        "enoent" in text
        or "no such file" in text
        or isinstance(exc, (ConnectionError, ConnectionResetError))
        or "connection refused" in text
        or "connection reset" in text
    )
    if ambiguous_timeout:
        return OneBotAmbiguousAckError(
            f"OneBot send acknowledgement is ambiguous: {exc}", cause=exc,
        )
    if retryable:
        return OneBotSendError(f"OneBot send failed: {exc}", retryable=True, cause=exc)
    permanent = any(token in text for token in (
        "invalid", "bad request", "forbidden", "not found", "unknown group", "unknown user",
    ))
    if permanent:
        return OneBotSendError(f"OneBot permanent send failure: {exc}", retryable=False, cause=exc)
    return OneBotAmbiguousAckError(f"OneBot send ack is unknown: {exc}", cause=exc)


def target_identity(target: Mapping[str, Any]) -> str:
    target_type = str(target.get("type") or "").strip()
    if target_type == "group":
        target_id = target.get("group_id")
    elif target_type == "private":
        target_id = target.get("user_id")
    else:
        raise OneBotSendContractError(f"unknown QQ target type: {dict(target)!r}")
    if target_id is None or str(target_id).strip() == "":
        raise OneBotSendContractError(f"{target_type} target missing {'group_id' if target_type == 'group' else 'user_id'}")
    return f"{target_type}:{target_id}"


def make_idempotency_key(
    target: Mapping[str, Any],
    content_identity: str,
    *,
    event_id: str = "",
) -> str:
    """Prefer outbound event identity, falling back to target + content digest."""
    target_key = target_identity(target)
    content_digest = hashlib.sha256(content_identity.encode("utf-8", "ignore")).hexdigest()
    if event_id:
        return f"event:{event_id}:{target_key}"
    return f"content:{target_key}:{content_digest}"


def image_content_identity(data: bytes) -> str:
    """Return one identity for local-path and base64 representations of an image."""
    return f"image:sha256:{hashlib.sha256(data).hexdigest()}"


def context_from_sources(
    *,
    trigger: Any = None,
    main_state: Any = None,
    platform_data: Mapping[str, Any] | None = None,
    event_data: Mapping[str, Any] | None = None,
    conversation_key: str = "",
) -> OutboundSendContext:
    """Build context from old and future SDK callback parameter shapes.

    Existing SDK versions expose ``trigger`` and ``main_state`` only. Future callers
    may place event metadata in either platform_data dictionary or pass event_data.
    """
    merged: dict[str, Any] = {}
    trigger_data = getattr(trigger, "platform_data", None)
    if isinstance(trigger_data, Mapping):
        merged.update(trigger_data)
    state_data = getattr(main_state, "platform_data", None)
    if isinstance(state_data, Mapping):
        merged.update(state_data)
    if isinstance(platform_data, Mapping):
        merged.update(platform_data)
    if isinstance(event_data, Mapping):
        merged.update(event_data)
    payload = merged.get("payload") if isinstance(merged.get("payload"), Mapping) else {}

    def _integer(value: Any) -> int | None:
        try:
            return int(value) if value is not None and str(value) != "" else None
        except (TypeError, ValueError):
            return None

    return OutboundSendContext(
        event_seq=_integer(merged.get("event_seq", merged.get("seq"))) or 0,
        event_id=str(merged.get("event_id") or ""),
        task_id=str(payload.get("task_id") or merged.get("task_id") or getattr(trigger, "task_id", "") or ""),
        source_inbound_seq=_integer(
            payload.get("source_inbound_seq", merged.get("source_inbound_seq", getattr(trigger, "inbound_seq", None)))
        ) or 0,
        conversation_key=str(
            payload.get("conversation_key")
            or merged.get("conversation_key")
            or conversation_key
            or getattr(trigger, "conversation_key", "")
            or ""
        ),
        attempt=_integer(merged.get("attempt")) or 1,
        idempotency_key=str(merged.get("idempotency_key") or ""),
        replay_generation=_integer(merged.get("replay_generation")) or 0,
        force_replay=bool(merged.get("force_replay", False)),
    )
