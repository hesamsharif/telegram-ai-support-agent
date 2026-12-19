"""SQLite + FTS5 + Embedding hybrid knowledge base and pending-approval store."""

from __future__ import annotations

import functools
import json
import math
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class KBEntry:
    """Distilled troubleshooting entry in the support knowledge base."""

    id: int | None
    category: str
    app_name: str
    problem_summary: str
    sample_questions: str
    canonical_answer: str
    keywords: str
    source_count: int = 1
    embedding: list[float] | None = None
    score: float = 0.0
    recommended_forwards: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class PendingDraft:
    """Pending reply awaiting admin approval or edit in Control Bot."""

    draft_id: str
    chat_id: int
    chat_title: str
    is_dm: bool
    reply_to_msg_id: int
    student_name: str
    question_text: str
    has_image: bool
    draft_reply: str
    confidence: float
    category: str
    reasoning: str
    status: str = "pending"


def sanitize_fts_query(raw: str) -> str:
    """Strip FTS5 special operators so Persian/English punctuation never throws syntax errors."""
    cleaned = re.sub(r'["*()\-+:^?!/\\{}\[\]<>~@#$%&|=.,;،؛؟]+', " ", raw)
    tokens = [t.strip() for t in cleaned.split() if len(t.strip()) >= 2]
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens[:12])


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _synchronized(fn: Any) -> Any:
    """Serialize SQLite access across threads using SupportDatabase._lock (RLock)."""

    @functools.wraps(fn)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return fn(self, *args, **kwargs)

    return wrapper


class SupportDatabase:
    """Manages SQLite FTS5 knowledge base, embeddings, pending drafts, and runtime stats."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    @_synchronized
    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> SupportDatabase:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @_synchronized
    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            PRAGMA journal_mode=WAL;

            CREATE TABLE IF NOT EXISTS kb_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                app_name TEXT NOT NULL DEFAULT '',
                problem_summary TEXT NOT NULL,
                sample_questions TEXT NOT NULL,
                canonical_answer TEXT NOT NULL,
                keywords TEXT NOT NULL DEFAULT '',
                source_count INTEGER NOT NULL DEFAULT 1,
                embedding_json TEXT DEFAULT '',
                recommended_forwards_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(
                category,
                app_name,
                problem_summary,
                sample_questions,
                canonical_answer,
                keywords,
                content='kb_entries',
                content_rowid='id'
            );

            CREATE TRIGGER IF NOT EXISTS kb_ai AFTER INSERT ON kb_entries BEGIN
                INSERT INTO kb_fts(rowid, category, app_name, problem_summary, sample_questions, canonical_answer, keywords)
                VALUES (new.id, new.category, new.app_name, new.problem_summary, new.sample_questions, new.canonical_answer, new.keywords);
            END;

            CREATE TRIGGER IF NOT EXISTS kb_ad AFTER DELETE ON kb_entries BEGIN
                INSERT INTO kb_fts(kb_fts, rowid, category, app_name, problem_summary, sample_questions, canonical_answer, keywords)
                VALUES ('delete', old.id, old.category, old.app_name, old.problem_summary, old.sample_questions, old.canonical_answer, old.keywords);
            END;

            CREATE TRIGGER IF NOT EXISTS kb_au AFTER UPDATE ON kb_entries BEGIN
                INSERT INTO kb_fts(kb_fts, rowid, category, app_name, problem_summary, sample_questions, canonical_answer, keywords)
                VALUES ('delete', old.id, old.category, old.app_name, old.problem_summary, old.sample_questions, old.canonical_answer, old.keywords);
                INSERT INTO kb_fts(rowid, category, app_name, problem_summary, sample_questions, canonical_answer, keywords)
                VALUES (new.id, new.category, new.app_name, new.problem_summary, new.sample_questions, new.canonical_answer, new.keywords);
            END;

            CREATE TABLE IF NOT EXISTS raw_qa (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_type TEXT NOT NULL,
                question_text TEXT NOT NULL,
                answer_text TEXT NOT NULL,
                freq_count INTEGER NOT NULL DEFAULT 1,
                timestamp TEXT NOT NULL DEFAULT ''
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS raw_qa_fts USING fts5(
                question_text,
                answer_text,
                content='raw_qa',
                content_rowid='id'
            );

            CREATE TRIGGER IF NOT EXISTS raw_ai AFTER INSERT ON raw_qa BEGIN
                INSERT INTO raw_qa_fts(rowid, question_text, answer_text)
                VALUES (new.id, new.question_text, new.answer_text);
            END;

            CREATE TRIGGER IF NOT EXISTS raw_ad AFTER DELETE ON raw_qa BEGIN
                INSERT INTO raw_qa_fts(raw_qa_fts, rowid, question_text, answer_text)
                VALUES ('delete', old.id, old.question_text, old.answer_text);
            END;

            CREATE TABLE IF NOT EXISTS pending_drafts (
                draft_id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                chat_title TEXT NOT NULL,
                is_dm INTEGER NOT NULL,
                reply_to_msg_id INTEGER NOT NULL,
                student_name TEXT NOT NULL,
                question_text TEXT NOT NULL,
                has_image INTEGER NOT NULL DEFAULT 0,
                draft_reply TEXT NOT NULL,
                confidence REAL NOT NULL,
                category TEXT NOT NULL,
                reasoning TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS runtime_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        cols = {
            str(r["name"])
            for r in self.conn.execute("PRAGMA table_info(kb_entries)").fetchall()
        }
        if "recommended_forwards_json" not in cols:
            self.conn.execute(
                "ALTER TABLE kb_entries ADD COLUMN recommended_forwards_json TEXT NOT NULL DEFAULT '[]'"
            )
        self.conn.commit()

    @_synchronized
    def clear_kb(self) -> None:
        self.conn.execute("DELETE FROM kb_entries")
        self.conn.commit()

    @_synchronized
    def clear_raw_qa(self) -> None:
        self.conn.execute("DELETE FROM raw_qa")
        self.conn.commit()

    @_synchronized
    def bulk_insert_raw_qa(self, rows: list[tuple[str, str, str, int, str]]) -> int:
        if not rows:
            return 0
        self.conn.executemany(
            """
            INSERT INTO raw_qa (chat_type, question_text, answer_text, freq_count, timestamp)
            VALUES (?, ?, ?, ?, ?)
            """,
            rows,
        )
        self.conn.commit()
        return len(rows)

    @_synchronized
    def search_raw_qa(self, query_text: str, limit: int = 4) -> list[dict[str, Any]]:
        fts_q = sanitize_fts_query(query_text)
        if not fts_q:
            return []
        try:
            rows = self.conn.execute(
                """
                SELECT r.question_text, r.answer_text, r.freq_count, bm25(raw_qa_fts) AS rank
                FROM raw_qa_fts f
                JOIN raw_qa r ON r.id = f.rowid
                WHERE raw_qa_fts MATCH ? AND length(r.answer_text) >= 20
                ORDER BY rank ASC, r.freq_count DESC
                LIMIT ?
                """,
                (fts_q, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [
            {
                "question": str(r["question_text"])[:350],
                "answer": str(r["answer_text"])[:600],
                "repeat_count": int(r["freq_count"]),
            }
            for r in rows
        ]

    @_synchronized
    def add_entry(self, entry: KBEntry) -> int:
        now = datetime.now(timezone.utc).isoformat()
        emb_json = json.dumps(entry.embedding) if entry.embedding else ""
        fwd_json = json.dumps(entry.recommended_forwards or [], ensure_ascii=False)
        cur = self.conn.execute(
            """
            INSERT INTO kb_entries (
                category, app_name, problem_summary, sample_questions,
                canonical_answer, keywords, source_count, embedding_json,
                recommended_forwards_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry.category,
                entry.app_name,
                entry.problem_summary,
                entry.sample_questions,
                entry.canonical_answer,
                entry.keywords,
                entry.source_count,
                emb_json,
                fwd_json,
                now,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def _row_to_entry(self, row: sqlite3.Row, score: float = 0.0) -> KBEntry:
        emb: list[float] | None = None
        raw_emb = row["embedding_json"]
        if raw_emb:
            try:
                emb = json.loads(raw_emb)
            except ValueError:
                emb = None
        fwds: list[dict[str, Any]] = []
        raw_fwds = row["recommended_forwards_json"] if "recommended_forwards_json" in row.keys() else "[]"
        if raw_fwds:
            try:
                parsed = json.loads(raw_fwds)
                if isinstance(parsed, list):
                    fwds = parsed
            except ValueError:
                fwds = []
        return KBEntry(
            id=int(row["id"]),
            category=str(row["category"]),
            app_name=str(row["app_name"]),
            problem_summary=str(row["problem_summary"]),
            sample_questions=str(row["sample_questions"]),
            canonical_answer=str(row["canonical_answer"]),
            keywords=str(row["keywords"]),
            source_count=int(row["source_count"]),
            embedding=emb,
            score=score,
            recommended_forwards=fwds,
        )

    @_synchronized
    def list_all_entries(self) -> list[KBEntry]:
        rows = self.conn.execute("SELECT * FROM kb_entries ORDER BY source_count DESC, id ASC").fetchall()
        return [self._row_to_entry(r) for r in rows]

    @_synchronized
    def list_kb_entries(self, query: str = "", limit: int = 50) -> list[KBEntry]:
        """List KB entries, optionally filtered via FTS5 search."""
        q = query.strip()
        if q:
            return self.search_fts(q, limit=limit)
        rows = self.conn.execute(
            "SELECT * FROM kb_entries ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [self._row_to_entry(r) for r in rows]

    @_synchronized
    def delete_kb_entry(self, entry_id: int) -> bool:
        """Delete a KB entry by ID (FTS5 trigger cleans up kb_fts)."""
        cur = self.conn.execute("DELETE FROM kb_entries WHERE id = ?", (entry_id,))
        self.conn.commit()
        return cur.rowcount > 0

    @_synchronized
    def search_fts(self, query_text: str, limit: int = 8) -> list[KBEntry]:
        fts_q = sanitize_fts_query(query_text)
        if not fts_q:
            return []
        try:
            rows = self.conn.execute(
                """
                SELECT e.*, bm25(kb_fts) AS rank
                FROM kb_fts f
                JOIN kb_entries e ON e.id = f.rowid
                WHERE kb_fts MATCH ?
                ORDER BY rank ASC
                LIMIT ?
                """,
                (fts_q, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [self._row_to_entry(r, score=max(0.0, 1.0 / (1.0 + abs(float(r["rank"]))))) for r in rows]

    @_synchronized
    def hybrid_search(
        self,
        query_text: str,
        query_embedding: list[float] | None = None,
        limit: int = 5,
    ) -> list[KBEntry]:
        """Combine FTS5 keyword rank and embedding cosine similarity."""
        scores_by_id: dict[int, float] = {}
        entries_by_id: dict[int, KBEntry] = {}

        for rank_idx, entry in enumerate(self.search_fts(query_text, limit=12)):
            assert entry.id is not None
            entries_by_id[entry.id] = entry
            scores_by_id[entry.id] = scores_by_id.get(entry.id, 0.0) + (1.0 / (rank_idx + 1)) * 0.45

        if query_embedding:
            for entry in self.list_all_entries():
                if not entry.embedding or entry.id is None:
                    continue
                sim = cosine_similarity(query_embedding, entry.embedding)
                if sim > 0.25:
                    entries_by_id[entry.id] = entry
                    scores_by_id[entry.id] = scores_by_id.get(entry.id, 0.0) + sim * 0.75

        ranked = sorted(
            entries_by_id.values(),
            key=lambda e: scores_by_id.get(e.id or 0, 0.0),
            reverse=True,
        )
        for e in ranked:
            e.score = round(scores_by_id.get(e.id or 0, 0.0), 4)
        return ranked[:limit]

    @_synchronized
    def get_stats(self) -> dict[str, Any]:
        total = int(self.conn.execute("SELECT COUNT(*) FROM kb_entries").fetchone()[0])
        raw_total = int(self.conn.execute("SELECT COUNT(*) FROM raw_qa").fetchone()[0])
        cats = self.conn.execute(
            "SELECT category, COUNT(*) AS cnt FROM kb_entries GROUP BY category ORDER BY cnt DESC"
        ).fetchall()
        sent_count = int(self.get_meta("sent_replies_count", "0") or "0")
        return {
            "total_entries": total,
            "raw_qa_count": raw_total,
            "categories": {str(r["category"]): int(r["cnt"]) for r in cats},
            "sent_replies_count": sent_count,
        }

    @_synchronized
    def save_draft(self, draft: PendingDraft) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """
            INSERT OR REPLACE INTO pending_drafts (
                draft_id, chat_id, chat_title, is_dm, reply_to_msg_id,
                student_name, question_text, has_image, draft_reply,
                confidence, category, reasoning, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                draft.draft_id,
                draft.chat_id,
                draft.chat_title,
                1 if draft.is_dm else 0,
                draft.reply_to_msg_id,
                draft.student_name,
                draft.question_text,
                1 if draft.has_image else 0,
                draft.draft_reply,
                draft.confidence,
                draft.category,
                draft.reasoning,
                draft.status,
                now,
            ),
        )
        self.conn.commit()

    @_synchronized
    def get_draft(self, draft_id: str) -> PendingDraft | None:
        r = self.conn.execute("SELECT * FROM pending_drafts WHERE draft_id = ?", (draft_id,)).fetchone()
        if not r:
            return None
        return PendingDraft(
            draft_id=str(r["draft_id"]),
            chat_id=int(r["chat_id"]),
            chat_title=str(r["chat_title"]),
            is_dm=bool(r["is_dm"]),
            reply_to_msg_id=int(r["reply_to_msg_id"]),
            student_name=str(r["student_name"]),
            question_text=str(r["question_text"]),
            has_image=bool(r["has_image"]),
            draft_reply=str(r["draft_reply"]),
            confidence=float(r["confidence"]),
            category=str(r["category"]),
            reasoning=str(r["reasoning"]),
            status=str(r["status"]),
        )

    @_synchronized
    def update_draft_status(self, draft_id: str, status: str) -> None:
        self.conn.execute("UPDATE pending_drafts SET status = ? WHERE draft_id = ?", (status, draft_id))
        self.conn.commit()

    @_synchronized
    def resolve_pending_drafts_for_chat(
        self,
        chat_id: int,
        *,
        status: str = "replied_externally",
        exclude_draft_id: str | None = None,
    ) -> int:
        """Mark all pending drafts for a chat as resolved when a reply is sent."""
        if exclude_draft_id:
            cur = self.conn.execute(
                "UPDATE pending_drafts SET status = ? WHERE chat_id = ? AND status = 'pending' AND draft_id != ?",
                (status, int(chat_id), exclude_draft_id),
            )
        else:
            cur = self.conn.execute(
                "UPDATE pending_drafts SET status = ? WHERE chat_id = ? AND status = 'pending'",
                (status, int(chat_id)),
            )
        self.conn.commit()
        return int(cur.rowcount or 0)

    @_synchronized
    def list_pending_drafts(self, status: str = "pending", limit: int = 50) -> list[PendingDraft]:
        """Return drafts matching status, newest first."""
        rows = self.conn.execute(
            "SELECT * FROM pending_drafts WHERE status = ? ORDER BY created_at DESC LIMIT ?",
            (status, limit),
        ).fetchall()
        return [
            PendingDraft(
                draft_id=str(r["draft_id"]),
                chat_id=int(r["chat_id"]),
                chat_title=str(r["chat_title"]),
                is_dm=bool(r["is_dm"]),
                reply_to_msg_id=int(r["reply_to_msg_id"]),
                student_name=str(r["student_name"]),
                question_text=str(r["question_text"]),
                has_image=bool(r["has_image"]),
                draft_reply=str(r["draft_reply"]),
                confidence=float(r["confidence"]),
                category=str(r["category"]),
                reasoning=str(r["reasoning"]),
                status=str(r["status"]),
            )
            for r in rows
        ]

    @_synchronized
    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO runtime_meta (key, value) VALUES (?, ?)",
            (key, value),
        )
        self.conn.commit()

    @_synchronized
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        r = self.conn.execute("SELECT value FROM runtime_meta WHERE key = ?", (key,)).fetchone()
        return str(r["value"]) if r else default

    @_synchronized
    def increment_sent_count(self) -> int:
        cur = int(self.get_meta("sent_replies_count", "0") or "0") + 1
        self.set_meta("sent_replies_count", str(cur))
        return cur
