"""Atomic SQLite WAL store for Watchpost channels, messages, threads, events, and bindings."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from watchpost.models import (
    AutonomyMode,
    ChannelConfig,
    ChatType,
    MediaArtifact,
    MediaRef,
    Mention,
    NormalizedMessage,
    ThreadEvent,
    ThreadRecord,
    ThreadStatus,
    TriageMode,
    TriggerMode,
)

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS channels (
    id TEXT PRIMARY KEY,
    adapter TEXT NOT NULL,
    external_chat_id TEXT NOT NULL,
    name TEXT NOT NULL,
    chat_type TEXT NOT NULL DEFAULT 'p2p',
    trigger_mode TEXT NOT NULL DEFAULT 'all',
    autonomy_mode TEXT NOT NULL DEFAULT 'diagnose_only',
    ignore_bots INTEGER NOT NULL DEFAULT 1,
    persona_text TEXT NOT NULL DEFAULT '',
    whisper_prompt TEXT NOT NULL DEFAULT '',
    same_sender_window_s INTEGER NOT NULL DEFAULT 300,
    handoff_window_s INTEGER NOT NULL DEFAULT 43200,
    background_window_s INTEGER NOT NULL DEFAULT 64800,
    group_sender_ttl_s INTEGER NOT NULL DEFAULT 900,
    group_reply_ttl_s INTEGER NOT NULL DEFAULT 86400,
    session_ttl_s INTEGER NOT NULL DEFAULT 3600,
    max_catchup_age_s INTEGER NOT NULL DEFAULT 7200,
    cursor_pos INTEGER NOT NULL DEFAULT 0,
    cursor_ms INTEGER NOT NULL DEFAULT 0,
    workspace_dir TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    candidate TEXT NOT NULL,
    category TEXT NOT NULL,
    reason TEXT NOT NULL,
    would_trigger INTEGER NOT NULL,
    policy_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(channel_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_observe_time ON observations(created_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    external_msg_id TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    create_ms INTEGER NOT NULL DEFAULT 0,
    create_time TEXT NOT NULL DEFAULT '',
    sender_id TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    sender_type TEXT NOT NULL DEFAULT 'user',
    is_owner INTEGER NOT NULL DEFAULT 0,
    is_bot INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    msg_type TEXT NOT NULL DEFAULT 'text',
    raw_content TEXT NOT NULL DEFAULT '',
    clean_text TEXT NOT NULL DEFAULT '',
    reply_to_id TEXT NOT NULL DEFAULT '',
    reply_preview TEXT NOT NULL DEFAULT '',
    mentions_json TEXT NOT NULL DEFAULT '[]',
    mentions_owner INTEGER NOT NULL DEFAULT 0,
    mentions_all INTEGER NOT NULL DEFAULT 0,
    media_json TEXT NOT NULL DEFAULT '[]',
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    UNIQUE(channel_id, external_msg_id),
    FOREIGN KEY(channel_id) REFERENCES channels(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_channel_pos ON messages(channel_id, position, create_ms);

CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    backend TEXT NOT NULL,
    backend_thread_ref TEXT NOT NULL,
    sender_id TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    root_msg_id TEXT NOT NULL DEFAULT '',
    message_ids_json TEXT NOT NULL DEFAULT '[]',
    triage_mode TEXT NOT NULL DEFAULT 'mode_1_qa',
    pending_go INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY(channel_id) REFERENCES channels(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_threads_channel_updated ON threads(channel_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS thread_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    summary_bubbles_json TEXT NOT NULL DEFAULT '[]',
    suggested_reply TEXT NOT NULL DEFAULT '',
    needs_attention TEXT NOT NULL DEFAULT '',
    raw_text TEXT NOT NULL DEFAULT '',
    draft_copied INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    FOREIGN KEY(thread_id) REFERENCES threads(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS outbound_bindings (
    notifier TEXT NOT NULL,
    external_reply_token TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(notifier, external_reply_token),
    FOREIGN KEY(thread_id) REFERENCES threads(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS tracked_backend_refs (
    backend TEXT NOT NULL,
    backend_thread_ref TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(backend, backend_thread_ref)
);

CREATE TABLE IF NOT EXISTS backend_completions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    backend TEXT NOT NULL,
    backend_thread_ref TEXT NOT NULL,
    digest TEXT NOT NULL,
    raw_text TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_backend_completions_ref_id ON backend_completions(backend, backend_thread_ref, id DESC);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


_POLICY_FIELDS = {"topic_scope", "allowed_senders", "qa_action", "worker_privilege", "merge_policy"}


def _row_to_channel(row: sqlite3.Row) -> ChannelConfig:
    try:
        policy = json.loads(row["policy_json"])
        if not isinstance(policy, dict) or policy.keys() - _POLICY_FIELDS:
            raise ValueError("invalid channel policy")
        return _channel_with_policy(row, policy)
    except (ValueError, TypeError, RecursionError):
        # Do not silently relax an unreadable sender or merge policy.
        logging.getLogger("watchpost.store").warning("Disabled channel %s with invalid stored policy", row["id"])
        return _channel_with_policy(row, {}, disabled=True)


def _channel_with_policy(row: sqlite3.Row, policy: dict[str, Any], *, disabled: bool = False) -> ChannelConfig:
    ws_dir = row["workspace_dir"] if "workspace_dir" in row.keys() else ""
    return ChannelConfig(
        id=row["id"],
        adapter=row["adapter"],
        external_chat_id=row["external_chat_id"],
        name=row["name"],
        chat_type=ChatType(row["chat_type"]),
        trigger_mode=TriggerMode(row["trigger_mode"]),
        autonomy_mode=AutonomyMode.observe if disabled else AutonomyMode(row["autonomy_mode"]),
        ignore_bots=bool(row["ignore_bots"]),
        persona_text=row["persona_text"],
        whisper_prompt=row["whisper_prompt"],
        same_sender_window_s=int(row["same_sender_window_s"]),
        handoff_window_s=int(row["handoff_window_s"]),
        background_window_s=int(row["background_window_s"]),
        group_sender_ttl_s=int(row["group_sender_ttl_s"]),
        group_reply_ttl_s=int(row["group_reply_ttl_s"]),
        session_ttl_s=int(row["session_ttl_s"]),
        max_catchup_age_s=int(row["max_catchup_age_s"]),
        cursor_pos=int(row["cursor_pos"]),
        cursor_ms=int(row["cursor_ms"]),
        workspace_dir=str(ws_dir or ""),
        enabled=not disabled and bool(row["enabled"]),
        **policy,
    )


def _row_to_message(row: sqlite3.Row) -> NormalizedMessage:
    return NormalizedMessage(
        message_id=row["external_msg_id"],
        channel_id=row["channel_id"],
        position=int(row["position"]),
        create_ms=int(row["create_ms"]),
        create_time=row["create_time"],
        sender_id=row["sender_id"],
        sender_name=row["sender_name"],
        sender_type=row["sender_type"],
        is_owner=bool(row["is_owner"]),
        is_bot=bool(row["is_bot"]),
        deleted=bool(row["deleted"]),
        msg_type=row["msg_type"],
        raw_content=row["raw_content"],
        clean_text=row["clean_text"],
        reply_to_id=row["reply_to_id"],
        reply_preview=row["reply_preview"],
        mentions=[Mention(**x) for x in json.loads(row["mentions_json"] or "[]")],
        mentions_owner=bool(row["mentions_owner"]),
        mentions_all=bool(row["mentions_all"]),
        media_refs=[MediaRef(**x) for x in json.loads(row["media_json"] or "[]")],
        artifacts=[MediaArtifact(**x) for x in json.loads(row["artifacts_json"] or "[]")],
    )


def _row_to_thread(row: sqlite3.Row) -> ThreadRecord:
    return ThreadRecord(
        id=row["id"],
        channel_id=row["channel_id"],
        backend=row["backend"],
        backend_thread_ref=row["backend_thread_ref"],
        sender_id=row["sender_id"],
        sender_name=row["sender_name"],
        title=row["title"],
        status=ThreadStatus(row["status"]),
        admission_key=row["admission_key"],
        root_msg_id=row["root_msg_id"],
        message_ids=list(json.loads(row["message_ids_json"] or "[]")),
        triage_mode=TriageMode(row["triage_mode"]),
        pending_go=bool(row["pending_go"]),
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


class WatchpostStore:
    """Thread-safe SQLite WAL persistence backend."""

    CURRENT_SCHEMA_VERSION = 3

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path).expanduser()
        parent = self.db_path.parent
        parent_existed = parent.exists()
        parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix" and not parent_existed:
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
            if ver < 1:
                cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(channels)").fetchall()}
                if "workspace_dir" not in cols:
                    conn.execute("ALTER TABLE channels ADD COLUMN workspace_dir TEXT NOT NULL DEFAULT ''")
                conn.execute("PRAGMA user_version = 1")
            if ver < 3:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("PRAGMA user_version").fetchone()[0] < 3:
                    conn.execute("ALTER TABLE channels ADD COLUMN policy_json TEXT NOT NULL DEFAULT '{}'")
                    conn.execute("ALTER TABLE threads ADD COLUMN admission_key TEXT NOT NULL DEFAULT ''")
                    conn.execute("PRAGMA user_version = 3")
        self._tighten_db_permissions()

    def _tighten_db_permissions(self) -> None:
        if os.name != "posix":
            return
        for candidate in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
        ):
            if candidate.exists():
                try:
                    os.chmod(candidate, 0o600)
                except OSError:
                    pass

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level="IMMEDIATE")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def upsert_channel(self, channel: ChannelConfig) -> ChannelConfig:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO channels (
                    id, adapter, external_chat_id, name, chat_type, trigger_mode, autonomy_mode,
                    ignore_bots, persona_text, whisper_prompt, same_sender_window_s, handoff_window_s,
                    background_window_s, group_sender_ttl_s, group_reply_ttl_s, session_ttl_s,
                    max_catchup_age_s, cursor_pos, cursor_ms, workspace_dir, enabled, updated_at, policy_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    adapter=excluded.adapter,
                    external_chat_id=excluded.external_chat_id,
                    name=excluded.name,
                    chat_type=excluded.chat_type,
                    trigger_mode=excluded.trigger_mode,
                    policy_json=excluded.policy_json,
                    autonomy_mode=excluded.autonomy_mode,
                    ignore_bots=excluded.ignore_bots,
                    persona_text=excluded.persona_text,
                    whisper_prompt=excluded.whisper_prompt,
                    same_sender_window_s=excluded.same_sender_window_s,
                    handoff_window_s=excluded.handoff_window_s,
                    background_window_s=excluded.background_window_s,
                    group_sender_ttl_s=excluded.group_sender_ttl_s,
                    group_reply_ttl_s=excluded.group_reply_ttl_s,
                    session_ttl_s=excluded.session_ttl_s,
                    max_catchup_age_s=excluded.max_catchup_age_s,
                    workspace_dir=excluded.workspace_dir,
                    enabled=excluded.enabled,
                    updated_at=excluded.updated_at
                """,
                (
                    channel.id,
                    channel.adapter,
                    channel.external_chat_id,
                    channel.name,
                    channel.chat_type.value,
                    channel.trigger_mode.value,
                    channel.autonomy_mode.value,
                    int(channel.ignore_bots),
                    channel.persona_text,
                    channel.whisper_prompt,
                    channel.same_sender_window_s,
                    channel.handoff_window_s,
                    channel.background_window_s,
                    channel.group_sender_ttl_s,
                    channel.group_reply_ttl_s,
                    channel.session_ttl_s,
                    channel.max_catchup_age_s,
                    channel.cursor_pos,
                    channel.cursor_ms,
                    channel.workspace_dir,
                    int(channel.enabled),
                    now,
                    channel.model_dump_json(include=_POLICY_FIELDS),
                ),
            )
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel.id,)).fetchone()
        return _row_to_channel(row)

    def get_channel(self, channel_id: str) -> ChannelConfig | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
            return _row_to_channel(row) if row else None

    def list_channels(self) -> list[ChannelConfig]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM channels ORDER BY name ASC").fetchall()
            return [_row_to_channel(r) for r in rows]

    def update_channel_settings(
        self,
        channel_id: str,
        *,
        enabled: bool | None = None,
        autonomy_mode: AutonomyMode | None = None,
        trigger_mode: TriggerMode | None = None,
        persona_text: str | None = None,
        whisper_prompt: str | None = None,
    ) -> ChannelConfig | None:
        updates: list[str] = []
        params: list[Any] = []
        if enabled is not None:
            updates.append("enabled = ?")
            params.append(int(enabled))
        if autonomy_mode is not None:
            updates.append("autonomy_mode = ?")
            params.append(autonomy_mode.value)
        if trigger_mode is not None:
            updates.append("trigger_mode = ?")
            params.append(trigger_mode.value)
        if persona_text is not None:
            updates.append("persona_text = ?")
            params.append(persona_text)
        if whisper_prompt is not None:
            updates.append("whisper_prompt = ?")
            params.append(whisper_prompt)
        if not updates:
            return self.get_channel(channel_id)
        updates.append("updated_at = ?")
        params.append(time.time())
        params.append(channel_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE channels SET {', '.join(updates)} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
            return _row_to_channel(row) if row else None

    def record_observation(
        self, channel: ChannelConfig, msg: NormalizedMessage, category: str, reason: str, would_trigger: bool,
    ) -> None:
        candidate = "p2p" if channel.chat_type == ChatType.p2p else "mention" if msg.mentions_owner else "inferred"
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO observations
                   (channel_id,message_id,sender_id,sender_name,candidate,category,reason,would_trigger,policy_json,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(channel_id,message_id) DO NOTHING""",
                (channel.id, msg.message_id, msg.sender_id, msg.sender_name, candidate, category, reason,
                 int(would_trigger), json.dumps(channel.admission_policy(), ensure_ascii=False), time.time()),
            )

    def list_observations(self, *, limit: int = 50, since: float = 0, positives: bool = False) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM observations WHERE created_at >= ? AND would_trigger >= ?
                   ORDER BY created_at DESC, id DESC LIMIT ?""",
                (since, int(positives), max(1, min(500, limit))),
            ).fetchall()
        results = []
        for row in rows:
            item = dict(row)
            item["policy"] = json.loads(item.pop("policy_json"))
            item["would_trigger"] = bool(item["would_trigger"])
            results.append(item)
        return results

    def prune_observations(self, *, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else now) - 30 * 86400
        with self._connect() as conn:
            return conn.execute("DELETE FROM observations WHERE created_at < ?", (cutoff,)).rowcount

    def observation_counts(self, since: float) -> tuple[int, int]:
        with self._connect() as conn:
            total, positives = conn.execute(
                "SELECT count(*), coalesce(sum(would_trigger),0) FROM observations WHERE created_at >= ?", (since,)
            ).fetchone()
        return total, positives

    def advance_channel_cursor(self, channel_id: str, cursor_pos: int, cursor_ms: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE channels
                SET cursor_pos = MAX(cursor_pos, ?),
                    cursor_ms = MAX(cursor_ms, ?),
                    updated_at = ?
                WHERE id = ?
                """,
                (cursor_pos, cursor_ms, time.time(), channel_id),
            )

    def record_messages(self, channel_id: str, msgs: list[NormalizedMessage]) -> None:
        if not msgs:
            return
        with self._connect() as conn:
            for msg in msgs:
                uid = f"{channel_id}:{msg.message_id}"
                conn.execute(
                    """
                    INSERT INTO messages (
                        id, channel_id, external_msg_id, position, create_ms, create_time,
                        sender_id, sender_name, sender_type, is_owner, is_bot, deleted, msg_type,
                        raw_content, clean_text, reply_to_id, reply_preview,
                        mentions_json, mentions_owner, mentions_all, media_json, artifacts_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(channel_id, external_msg_id) DO UPDATE SET
                        artifacts_json=excluded.artifacts_json,
                        deleted=excluded.deleted
                    """,
                    (
                        uid,
                        channel_id,
                        msg.message_id,
                        msg.position,
                        msg.create_ms,
                        msg.create_time,
                        msg.sender_id,
                        msg.sender_name,
                        msg.sender_type,
                        int(msg.is_owner),
                        int(msg.is_bot),
                        int(msg.deleted),
                        msg.msg_type,
                        msg.raw_content,
                        msg.clean_text,
                        msg.reply_to_id,
                        msg.reply_preview,
                        json.dumps([m.model_dump() for m in msg.mentions], ensure_ascii=False),
                        int(msg.mentions_owner),
                        int(msg.mentions_all),
                        json.dumps([r.model_dump() for r in msg.media_refs], ensure_ascii=False),
                        json.dumps([a.model_dump() for a in msg.artifacts], ensure_ascii=False),
                    ),
                )

    def get_recent_messages(self, channel_id: str, *, limit: int = 50) -> list[NormalizedMessage]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM messages
                WHERE channel_id = ? AND deleted = 0 AND msg_type != 'system'
                ORDER BY position DESC, create_ms DESC
                LIMIT ?
                """,
                (channel_id, int(limit)),
            ).fetchall()
        return [_row_to_message(r) for r in reversed(rows)]

    def get_messages_by_external_ids(self, channel_id: str, message_ids: list[str]) -> list[NormalizedMessage]:
        clean_ids = [mid for mid in message_ids if mid]
        if not clean_ids:
            return []
        placeholders = ",".join("?" for _ in clean_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM messages WHERE channel_id = ? AND external_msg_id IN ({placeholders})",
                [channel_id, *clean_ids],
            ).fetchall()
        return [_row_to_message(r) for r in rows]

    def create_or_update_thread(self, thread: ThreadRecord) -> ThreadRecord:
        now = time.time()
        created = thread.created_at or now
        updated = thread.updated_at or now
        mids = thread.message_ids[-50:]
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO threads (
                    id, channel_id, backend, backend_thread_ref, sender_id, sender_name, title,
                    status, root_msg_id, message_ids_json, triage_mode, pending_go, created_at, updated_at, admission_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    backend_thread_ref = CASE
                        WHEN substr(excluded.backend_thread_ref, 1, 8) = 'pending_'
                         AND threads.backend_thread_ref != ''
                         AND substr(threads.backend_thread_ref, 1, 8) != 'pending_'
                        THEN threads.backend_thread_ref
                        ELSE excluded.backend_thread_ref
                    END,
                    title=excluded.title,
                    status=excluded.status,
                    message_ids_json=excluded.message_ids_json,
                    triage_mode=excluded.triage_mode,
                    pending_go=excluded.pending_go,
                    updated_at=excluded.updated_at
                """,
                (
                    thread.id,
                    thread.channel_id,
                    thread.backend,
                    thread.backend_thread_ref,
                    thread.sender_id,
                    thread.sender_name,
                    thread.title,
                    thread.status.value,
                    thread.root_msg_id,
                    json.dumps(mids, ensure_ascii=False),
                    thread.triage_mode.value,
                    int(thread.pending_go),
                    created,
                    updated,
                    thread.admission_key,
                ),
            )
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread.id,)).fetchone()
        return _row_to_thread(row)

    def get_thread(self, thread_id: str) -> ThreadRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            return _row_to_thread(row) if row else None

    def dismiss_thread_go(self, thread_id: str) -> ThreadRecord | None:
        now = time.time()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE threads
                SET pending_go = 0,
                    status = CASE WHEN status = 'awaiting_go' THEN 'completed' ELSE status END,
                    updated_at = ?
                WHERE id = ?
                """,
                (now, thread_id),
            )
            updated = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
        return _row_to_thread(updated) if updated else None

    def claim_pending_go(self, thread_id: str) -> bool:
        """Atomically consume pending_go=1 and mark status='active' so duplicate 'go' taps execute once."""
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE threads
                SET pending_go = 0,
                    status = 'active',
                    updated_at = ?
                WHERE id = ? AND pending_go = 1
                """,
                (now, thread_id),
            )
            return int(cur.rowcount or 0) > 0

    def set_thread_status(
        self,
        thread_id: str,
        *,
        status: ThreadStatus,
        clear_pending_go: bool = False,
    ) -> ThreadRecord | None:
        """Atomically update thread status (and optionally clear pending_go) without overwriting concurrent pending_go writes."""
        now = time.time()
        with self._connect() as conn:
            if clear_pending_go:
                conn.execute(
                    """
                    UPDATE threads
                    SET status = ?, pending_go = 0, updated_at = ?
                    WHERE id = ?
                    """,
                    (status.value, now, thread_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE threads
                    SET status = CASE WHEN pending_go = 1 AND ? IN ('completed', 'error') THEN 'awaiting_go' ELSE ? END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (status.value, status.value, now, thread_id),
                )
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
        return _row_to_thread(row) if row else None

    def dismiss_all_pending_go(self) -> int:
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE threads
                SET pending_go = 0,
                    status = CASE WHEN status = 'awaiting_go' THEN 'completed' ELSE status END,
                    updated_at = ?
                WHERE pending_go = 1 OR status = 'awaiting_go'
                """,
                (now,),
            )
            return int(cur.rowcount or 0)

    def recover_stale_active_threads(self) -> int:
        """Mark orphaned `active` (and zombie `awaiting_go` with `pending_go=0`) threads as `error` without altering `updated_at`."""
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM threads WHERE status = ? OR (status = ? AND pending_go = 0)",
                (ThreadStatus.active.value, ThreadStatus.awaiting_go.value),
            ).fetchall()
            if not rows:
                return 0
            conn.execute(
                "UPDATE threads SET status = ?, pending_go = 0 WHERE status = ? OR (status = ? AND pending_go = 0)",
                (ThreadStatus.error.value, ThreadStatus.active.value, ThreadStatus.awaiting_go.value),
            )
            for row in rows:
                conn.execute(
                    """
                    INSERT INTO thread_events (
                        thread_id, kind, summary_bubbles_json, suggested_reply, needs_attention,
                        raw_text, draft_copied, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["id"],
                        "error",
                        "[]",
                        "",
                        "",
                        "Interrupted: Watchpost restarted while turn was active.",
                        0,
                        now,
                    ),
                )
            return len(rows)

    def list_threads(self, *, limit: int = 50) -> list[ThreadRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM threads ORDER BY updated_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [_row_to_thread(r) for r in rows]

    def list_channel_group_threads(self, channel_id: str, *, limit: int = 20) -> list[ThreadRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM threads WHERE channel_id = ? ORDER BY updated_at DESC LIMIT ?",
                (channel_id, int(limit)),
            ).fetchall()
        return [_row_to_thread(r) for r in rows]

    def get_recent_cross_channel_context(
        self,
        *,
        exclude_channel_id: str,
        workspace_dir: str = "",
        window_s: float = 7200.0,
        limit: int = 5,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return compact summaries of recent non-personal threads in other channels sharing the workspace."""
        eff_limit = max(0, int(limit))
        eff_window = float(window_s)
        if eff_limit <= 0 or eff_window <= 0:
            return []

        now = float(now_ts) if now_ts is not None else time.time()
        cutoff = now - eff_window
        ws_clean = workspace_dir.strip()

        with self._connect() as conn:
            if ws_clean:
                rows = conn.execute(
                    """
                    SELECT t.id, t.channel_id, t.sender_name, t.title, t.status, t.pending_go, t.updated_at,
                           c.name AS channel_name, c.adapter AS adapter
                    FROM threads t
                    JOIN channels c ON c.id = t.channel_id
                    WHERE t.channel_id != ?
                      AND c.adapter != 'owner_direct'
                      AND t.status != ?
                      AND t.updated_at >= ?
                      AND (c.workspace_dir = '' OR c.workspace_dir = ?)
                    ORDER BY t.updated_at DESC
                    LIMIT ?
                    """,
                    (exclude_channel_id, ThreadStatus.active.value, cutoff, ws_clean, eff_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT t.id, t.channel_id, t.sender_name, t.title, t.status, t.pending_go, t.updated_at,
                           c.name AS channel_name, c.adapter AS adapter
                    FROM threads t
                    JOIN channels c ON c.id = t.channel_id
                    WHERE t.channel_id != ?
                      AND c.adapter != 'owner_direct'
                      AND t.status != ?
                      AND t.updated_at >= ?
                    ORDER BY t.updated_at DESC
                    LIMIT ?
                    """,
                    (exclude_channel_id, ThreadStatus.active.value, cutoff, eff_limit),
                ).fetchall()

            results: list[dict[str, Any]] = []
            for r in rows:
                ev = conn.execute(
                    """
                    SELECT summary_bubbles_json, raw_text
                    FROM thread_events
                    WHERE thread_id = ? AND kind IN ('agent_reply', 'error')
                    ORDER BY id DESC LIMIT 1
                    """,
                    (r["id"],),
                ).fetchone()
                summary = ""
                if ev is not None:
                    try:
                        bubbles = json.loads(ev["summary_bubbles_json"] or "[]")
                    except Exception:
                        bubbles = []
                    if isinstance(bubbles, list) and bubbles:
                        summary = " ".join(str(b).strip() for b in bubbles[:2] if str(b).strip())
                    if not summary:
                        summary = str(ev["raw_text"] or "")
                summary = " ".join(summary.split())
                if len(summary) > 180:
                    summary = summary[:177].rstrip() + "..."
                uts = float(r["updated_at"] or 0.0)
                age_min = max(0, int((now - uts) // 60)) if uts > 0 else 0
                results.append(
                    {
                        "thread_id": str(r["id"] or ""),
                        "channel_name": str(r["channel_name"] or r["channel_id"] or ""),
                        "adapter": str(r["adapter"] or ""),
                        "sender_name": str(r["sender_name"] or ""),
                        "title": str(r["title"] or ""),
                        "status": str(r["status"] or ""),
                        "pending_go": bool(r["pending_go"]),
                        "summary": summary,
                        "age_min": age_min,
                    }
                )
            return results

    def find_active_p2p_thread(self, channel_id: str, *, ttl_s: float, now_ts: float | None = None) -> ThreadRecord | None:
        now = now_ts if now_ts is not None else time.time()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM threads WHERE channel_id = ? ORDER BY updated_at DESC LIMIT 1",
                (channel_id,),
            ).fetchone()
        if not row:
            return None
        th = _row_to_thread(row)
        if (now - th.updated_at) <= ttl_s:
            return th
        return None

    def add_thread_event(self, event: ThreadEvent) -> ThreadEvent:
        ts = event.created_at or time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO thread_events (
                    thread_id, kind, summary_bubbles_json, suggested_reply, needs_attention,
                    raw_text, draft_copied, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.thread_id,
                    event.kind,
                    json.dumps(event.summary_bubbles, ensure_ascii=False),
                    event.suggested_reply,
                    event.needs_attention,
                    event.raw_text,
                    int(event.draft_copied),
                    ts,
                ),
            )
            ev_id = int(cur.lastrowid or 0)
        return event.model_copy(update={"id": ev_id, "created_at": ts})

    def list_thread_events(self, thread_id: str) -> list[ThreadEvent]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM thread_events WHERE thread_id = ? ORDER BY id ASC",
                (thread_id,),
            ).fetchall()
        return [
            ThreadEvent(
                id=int(r["id"]),
                thread_id=r["thread_id"],
                kind=r["kind"],
                summary_bubbles=list(json.loads(r["summary_bubbles_json"] or "[]")),
                suggested_reply=r["suggested_reply"],
                needs_attention=r["needs_attention"],
                raw_text=r["raw_text"],
                draft_copied=bool(r["draft_copied"]),
                created_at=float(r["created_at"]),
            )
            for r in rows
        ]

    def mark_draft_copied(self, thread_id: str) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE thread_events
                SET draft_copied = 1
                WHERE thread_id = ? AND suggested_reply != ''
                """,
                (thread_id,),
            )
            return int(cur.rowcount)

    def bind_outbound(self, notifier: str, token: str, thread_id: str) -> None:
        if not token:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO outbound_bindings (notifier, external_reply_token, thread_id, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(notifier, external_reply_token) DO UPDATE SET
                    thread_id=excluded.thread_id,
                    created_at=excluded.created_at
                """,
                (notifier, token, thread_id, time.time()),
            )

    def resolve_outbound(self, notifier: str, token: str) -> str:
        if not token:
            return ""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT thread_id FROM outbound_bindings WHERE notifier = ? AND external_reply_token = ?",
                (notifier, token),
            ).fetchone()
        return str(row["thread_id"]) if row else ""

    def get_latest_outbound_thread(self, notifier: str) -> tuple[str, float] | None:
        """Return `(thread_id, created_at)` for the most recently bound outbound bubble."""
        clean_notifier = (notifier or "").strip()
        if not clean_notifier:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT thread_id, created_at
                FROM outbound_bindings
                WHERE notifier = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (clean_notifier,),
            ).fetchone()
        if not row:
            return None
        return str(row["thread_id"]), float(row["created_at"] or 0.0)

    def get_metrics(self) -> dict[str, int]:
        with self._connect() as conn:
            ch_count = int(conn.execute("SELECT COUNT(*) FROM channels WHERE adapter != 'owner_direct'").fetchone()[0])
            msg_count = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
            th_count = int(conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0])
            go_count = int(conn.execute("SELECT COUNT(*) FROM threads WHERE pending_go = 1").fetchone()[0])
            copied_count = int(conn.execute("SELECT COUNT(*) FROM thread_events WHERE draft_copied = 1").fetchone()[0])
        return {
            "channels": ch_count,
            "messages": msg_count,
            "threads": th_count,
            "awaiting_go": go_count,
            "drafts_copied": copied_count,
        }

    def register_backend_ref(self, backend: str, ref: str) -> None:
        if not backend or not ref:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tracked_backend_refs (backend, backend_thread_ref, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(backend, backend_thread_ref) DO NOTHING
                """,
                (backend, ref, time.time()),
            )

    def is_tracked_backend_ref(self, backend: str, ref: str) -> bool:
        if not backend or not ref:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM tracked_backend_refs WHERE backend = ? AND backend_thread_ref = ? LIMIT 1",
                (backend, ref),
            ).fetchone()
        return row is not None

    def record_backend_completion(
        self,
        backend: str,
        ref: str,
        *,
        raw_text: str,
        error: str = "",
        digest: str = "",
    ) -> int:
        import hashlib

        eff_digest = digest or hashlib.sha256(f"{raw_text}\n--ERR--\n{error}".encode("utf-8")).hexdigest()
        with self._connect() as conn:
            prev = conn.execute(
                """
                SELECT id, digest FROM backend_completions
                WHERE backend = ? AND backend_thread_ref = ?
                ORDER BY id DESC LIMIT 1
                """,
                (backend, ref),
            ).fetchone()
            if prev and prev["digest"] == eff_digest:
                return 0
            cur = conn.execute(
                """
                INSERT INTO backend_completions (backend, backend_thread_ref, digest, raw_text, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (backend, ref, eff_digest, raw_text, error, time.time()),
            )
            return int(cur.lastrowid or 0)

    def get_latest_completion_id(self, backend: str, ref: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM backend_completions WHERE backend = ? AND backend_thread_ref = ?",
                (backend, ref),
            ).fetchone()
        return int(row[0] or 0) if row else 0

    def get_new_completion(self, backend: str, ref: str, *, after_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, raw_text, error, digest, created_at
                FROM backend_completions
                WHERE backend = ? AND backend_thread_ref = ? AND id > ?
                ORDER BY id ASC LIMIT 1
                """,
                (backend, ref, int(after_id)),
            ).fetchone()
        if not row:
            return None
        return {
            "id": int(row["id"]),
            "raw_text": str(row["raw_text"] or ""),
            "error": str(row["error"] or ""),
            "digest": str(row["digest"] or ""),
            "created_at": float(row["created_at"] or 0.0),
        }

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM kv_state WHERE key = ? LIMIT 1", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value_json"])
        except Exception:
            return default

    def set_kv(self, key: str, value: Any) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_state (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), time.time()),
            )
