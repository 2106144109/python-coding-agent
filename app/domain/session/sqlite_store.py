from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from app.domain.session import (
    SessionInfo,
    SessionMessagePage,
    SessionRecord,
    SessionSummary,
    _collect_user_message_text,
)
from app.message_v2 import AssistantMessage, Message, UserMessage, utc_now_iso


class SQLiteSessionStore:
    """SQLite WAL-backed session store providing atomic writes and indexed queries.

    Drop-in replacement for JSON-file SessionStore:
    - Uses PRAGMA journal_mode=WAL + busy_timeout so concurrent readers (SSE/API)
      and writers (agent turns / parallel evals) never corrupt session files.
    - Stores session metadata and individual messages in normalized tables so
      `append_message` is a single atomic INSERT rather than rewriting whole JSON files.
    - Supports indexed filtering by evidence_phase, mode, parent_session_id, and awaiting_input.
    """

    def __init__(self, root: Path, workspace: Path | None = None, *, db_filename: str = "sessions.db") -> None:
        self.root = root
        self.workspace = workspace
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / db_filename
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        last_exc: sqlite3.OperationalError | None = None
        for attempt in range(5):
            try:
                with self._lock, self._connect() as conn:
                    conn.executescript(
                        """
                        CREATE TABLE IF NOT EXISTS sessions (
                            id TEXT PRIMARY KEY,
                            parent_session_id TEXT,
                            mode TEXT NOT NULL,
                            agent_name TEXT,
                            evidence_phase TEXT NOT NULL,
                            awaiting_input INTEGER NOT NULL DEFAULT 0,
                            updated_at TEXT NOT NULL,
                            info_json TEXT NOT NULL
                        );
                        CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions(updated_at DESC);
                        CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_session_id);
                        CREATE INDEX IF NOT EXISTS idx_sessions_phase ON sessions(evidence_phase);

                        CREATE TABLE IF NOT EXISTS messages (
                            id TEXT NOT NULL,
                            session_id TEXT NOT NULL,
                            seq INTEGER NOT NULL,
                            role TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            payload_json TEXT NOT NULL,
                            PRIMARY KEY (session_id, id),
                            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                        );
                        CREATE INDEX IF NOT EXISTS idx_messages_session_seq ON messages(session_id, seq ASC);
                        """
                    )
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 4:
                    raise
                last_exc = exc
                time.sleep(0.1 * (attempt + 1))
        if last_exc is not None:
            raise last_exc

    def _default_info(self, session_id: str) -> SessionInfo:
        return SessionInfo(
            id=session_id,
            title=f"New session - {session_id}",
            directory=str((self.workspace or self.root).resolve()),
        )

    def _deserialize_message(self, payload_json: str) -> UserMessage | AssistantMessage:
        raw = json.loads(payload_json)
        if raw.get("role") == "user":
            return UserMessage.model_validate(raw)
        return AssistantMessage.model_validate(raw)

    def _session_exists(self, conn: sqlite3.Connection, session_id: str) -> bool:
        row = conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return row is not None

    def _upsert_info(self, conn: sqlite3.Connection, session_id: str, info: SessionInfo) -> None:
        info.id = session_id
        info.updated_at = utc_now_iso()
        conn.execute(
            """
            INSERT INTO sessions (id, parent_session_id, mode, agent_name, evidence_phase, awaiting_input, updated_at, info_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                parent_session_id = excluded.parent_session_id,
                mode = excluded.mode,
                agent_name = excluded.agent_name,
                evidence_phase = excluded.evidence_phase,
                awaiting_input = excluded.awaiting_input,
                updated_at = excluded.updated_at,
                info_json = excluded.info_json
            """,
            (
                session_id,
                info.parent_session_id,
                info.mode,
                info.agent_name,
                info.evidence.phase,
                1 if info.awaiting_input else 0,
                info.updated_at,
                info.model_dump_json(),
            ),
        )

    def load_record(self, session_id: str) -> SessionRecord:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT info_json FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                return SessionRecord(info=self._default_info(session_id))
            info = SessionInfo.model_validate(json.loads(row["info_json"]))
            info.id = session_id
            msg_rows = conn.execute(
                "SELECT payload_json FROM messages WHERE session_id = ? ORDER BY seq ASC",
                (session_id,),
            ).fetchall()
            messages = [self._deserialize_message(r["payload_json"]) for r in msg_rows]
            return SessionRecord(info=info, messages=messages)

    def save_record(self, session_id: str, record: SessionRecord) -> None:
        with self._lock, self._connect() as conn:
            self._upsert_info(conn, session_id, record.info)
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            for seq, msg in enumerate(record.messages):
                conn.execute(
                    """
                    INSERT INTO messages (id, session_id, seq, role, created_at, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (msg.id, session_id, seq, msg.role, msg.created_at, msg.model_dump_json()),
                )

    def load_messages(self, session_id: str) -> list[Message]:
        return self.load_record(session_id).messages

    def save_messages(self, session_id: str, messages: list[Message]) -> None:
        record = self.load_record(session_id)
        record.messages = messages
        self.save_record(session_id, record)

    def append_message(self, session_id: str, message: Message) -> Message:
        """O(1) atomic INSERT into messages table without rewriting earlier messages."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT info_json FROM sessions WHERE id = ?", (session_id,)).fetchone()
            info = SessionInfo.model_validate(json.loads(row["info_json"])) if row else self._default_info(session_id)
            self._upsert_info(conn, session_id, info)
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), -1) + 1 AS next_seq FROM messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            next_seq = int(seq_row["next_seq"])
            conn.execute(
                """
                INSERT OR REPLACE INTO messages (id, session_id, seq, role, created_at, payload_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (message.id, session_id, next_seq, message.role, message.created_at, message.model_dump_json()),
            )
            return message

    def update_message(self, session_id: str, message: Message) -> Message:
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT seq FROM messages WHERE session_id = ? AND id = ?",
                (session_id, message.id),
            ).fetchone()
            if existing is None:
                return self.append_message(session_id, message)
            row = conn.execute("SELECT info_json FROM sessions WHERE id = ?", (session_id,)).fetchone()
            info = SessionInfo.model_validate(json.loads(row["info_json"])) if row else self._default_info(session_id)
            self._upsert_info(conn, session_id, info)
            conn.execute(
                "UPDATE messages SET role = ?, payload_json = ? WHERE session_id = ? AND id = ?",
                (message.role, message.model_dump_json(), session_id, message.id),
            )
            return message

    def get_message(self, session_id: str, message_id: str) -> Message | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM messages WHERE session_id = ? AND id = ?",
                (session_id, message_id),
            ).fetchone()
            return self._deserialize_message(row["payload_json"]) if row else None

    def set_summary(self, session_id: str, summary: SessionSummary) -> None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT info_json FROM sessions WHERE id = ?", (session_id,)).fetchone()
            info = SessionInfo.model_validate(json.loads(row["info_json"])) if row else self._default_info(session_id)
            info.summary = summary
            self._upsert_info(conn, session_id, info)

    def clear(self, session_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    def fork_session(
        self,
        source_session_id: str,
        target_session_id: str,
        *,
        title: str | None = None,
        include_messages: bool = True,
    ) -> SessionRecord:
        with self._lock, self._connect() as conn:
            if not self._session_exists(conn, source_session_id):
                raise KeyError(f"Unknown session: {source_session_id}")
            if self._session_exists(conn, target_session_id):
                raise FileExistsError(f"Session already exists: {target_session_id}")
        source = self.load_record(source_session_id)
        forked = SessionRecord.model_validate(source.model_dump())
        forked.info.id = target_session_id
        forked.info.parent_session_id = source_session_id
        forked.info.title = title or f"Fork of {source.info.title}"
        forked.info.awaiting_input = False
        forked.info.pending_question_id = None
        forked.info.pending_question = None
        forked.info.abort_requested = False
        if not include_messages:
            forked.messages = []
        self.save_record(target_session_id, forked)
        return forked

    def request_abort(self, session_id: str) -> SessionInfo:
        record = self.load_record(session_id)
        if not record.messages and record.info.title.startswith("New session - "):
            raise KeyError(f"Unknown session: {session_id}")
        record.info.abort_requested = True
        self.save_record(session_id, record)
        return record.info

    def consume_abort(self, session_id: str) -> bool:
        record = self.load_record(session_id)
        if not record.info.abort_requested:
            return False
        record.info.abort_requested = False
        self.save_record(session_id, record)
        return True

    def prepare_retry(self, session_id: str) -> str:
        record = self.load_record(session_id)
        if not record.messages and record.info.title.startswith("New session - "):
            raise KeyError(f"Unknown session: {session_id}")
        last_user_index = -1
        retry_text = ""
        for index in range(len(record.messages) - 1, -1, -1):
            message = record.messages[index]
            if isinstance(message, UserMessage):
                retry_text = _collect_user_message_text(message)
                last_user_index = index
                break
        if last_user_index < 0 or not retry_text:
            raise ValueError(f"Session has no retryable user message: {session_id}")
        record.messages = record.messages[:last_user_index]
        record.info.awaiting_input = False
        record.info.pending_question_id = None
        record.info.pending_question = None
        record.info.abort_requested = False
        self.save_record(session_id, record)
        return retry_text

    def list_message_page(
        self,
        session_id: str,
        *,
        limit: int = 20,
        before: str | None = None,
        after: str | None = None,
    ) -> SessionMessagePage:
        record = self.load_record(session_id)
        if not record.messages and record.info.title.startswith("New session - "):
            raise KeyError(f"Unknown session: {session_id}")
        messages = record.messages
        total = len(messages)
        bounded_limit = max(1, min(int(limit), 200))
        start = 0
        end = total
        if before:
            index = next((i for i, m in enumerate(messages) if m.id == before), -1)
            end = index if index >= 0 else total
            start = max(0, end - bounded_limit)
        elif after:
            index = next((i for i, m in enumerate(messages) if m.id == after), -1)
            start = (index + 1) if index >= 0 else 0
            end = min(total, start + bounded_limit)
        else:
            start = max(0, total - bounded_limit)
            end = total
        page_messages = messages[start:end]
        return SessionMessagePage(
            session_id=session_id,
            messages=page_messages,
            next_before=messages[start].id if start > 0 and page_messages else None,
            next_after=messages[end - 1].id if end < total and page_messages else None,
            has_more_before=start > 0,
            has_more_after=end < total,
        )

    def list_children(self, parent_session_id: str) -> list[SessionInfo]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT info_json FROM sessions WHERE parent_session_id = ? ORDER BY updated_at DESC",
                (parent_session_id,),
            ).fetchall()
            return [SessionInfo.model_validate(json.loads(r["info_json"])) for r in rows]

    def list_sessions(self) -> list[SessionInfo]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT info_json FROM sessions ORDER BY updated_at DESC").fetchall()
            return [SessionInfo.model_validate(json.loads(r["info_json"])) for r in rows]

    def query_sessions(
        self,
        *,
        evidence_phase: str | None = None,
        mode: str | None = None,
        awaiting_input: bool | None = None,
    ) -> list[SessionInfo]:
        """Indexed SQL filter over sessions by phase, mode, or awaiting_input."""
        clauses: list[str] = []
        params: list[Any] = []
        if evidence_phase is not None:
            clauses.append("evidence_phase = ?")
            params.append(evidence_phase)
        if mode is not None:
            clauses.append("mode = ?")
            params.append(mode)
        if awaiting_input is not None:
            clauses.append("awaiting_input = ?")
            params.append(1 if awaiting_input else 0)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(f"SELECT info_json FROM sessions {where} ORDER BY updated_at DESC", params).fetchall()
            return [SessionInfo.model_validate(json.loads(r["info_json"])) for r in rows]


__all__ = ["SQLiteSessionStore"]
