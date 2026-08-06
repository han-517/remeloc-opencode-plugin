"""SQLite persistence for repository-local memory and evidence indexes."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from remeloc.models import HistoricalCase, HistoricalMemory, StructuralMemory

SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS commit_candidates (
    sha TEXT PRIMARY KEY,
    authored_at TEXT NOT NULL,
    author TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    files_json TEXT NOT NULL,
    parents_json TEXT NOT NULL,
    memory_created INTEGER NOT NULL DEFAULT 0
);
CREATE VIRTUAL TABLE IF NOT EXISTS commit_candidates_fts USING fts5(
    sha UNINDEXED,
    subject,
    body,
    files,
    tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS historical_cases (
    case_id TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    repo_fingerprint TEXT NOT NULL,
    created_at TEXT NOT NULL,
    task_type TEXT NOT NULL,
    subtype TEXT NOT NULL,
    task_text TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS historical_cases_fts USING fts5(
    case_id UNINDEXED,
    task_text,
    changed_files,
    changed_symbols,
    tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS historical_memories (
    memory_key TEXT PRIMARY KEY,
    repo_fingerprint TEXT NOT NULL,
    task_type TEXT NOT NULL,
    subtype TEXT NOT NULL,
    content TEXT NOT NULL,
    evidence_case_ids_json TEXT NOT NULL,
    status TEXT NOT NULL,
    last_updated TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS structural_memories (
    memory_id TEXT PRIMARY KEY,
    repo_fingerprint TEXT NOT NULL,
    owner_node_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    task_type TEXT NOT NULL,
    subtype TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE(repo_fingerprint, owner_node_id, content_hash)
);
CREATE INDEX IF NOT EXISTS structural_memories_owner
    ON structural_memories(repo_fingerprint, owner_node_id);

CREATE TABLE IF NOT EXISTS imported_agent_tasks (
    session_id TEXT PRIMARY KEY,
    repo_fingerprint TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    episode_ids_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence_usage (
    usage_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    state TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    details_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS evidence_usage_session
    ON evidence_usage(session_id, source_type, source_id, occurred_at);

CREATE TABLE IF NOT EXISTS memory_build_runs (
    run_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    input_json TEXT NOT NULL,
    output_json TEXT NOT NULL,
    error TEXT NOT NULL
);
"""


def _fts_query(text: str) -> str:
    """Build a conservative OR query accepted by SQLite FTS5."""

    tokens = re.findall(r"[\w./:-]+", text.lower(), flags=re.UNICODE)
    return " OR ".join('"{}"'.format(token.replace('"', '""')) for token in tokens)


class MemoryStore:
    """Repository-scoped store with explicit, inspectable records."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.executescript(SCHEMA)
            connection.commit()

    def set_metadata(self, key: str, value: str) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO metadata(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            connection.commit()

    def get_metadata(self, key: str) -> Optional[str]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT value FROM metadata WHERE key = ?", (key,)
            ).fetchone()
        return None if row is None else str(row["value"])

    def replace_commit_candidates(self, commits: Sequence[Dict[str, Any]]) -> None:
        """Refresh the lightweight commit-message index; create no memory."""

        with closing(self._connect()) as connection:
            connection.execute("DELETE FROM commit_candidates_fts")
            connection.execute("DELETE FROM commit_candidates")
            for commit in commits:
                files = list(commit.get("files", []))
                connection.execute(
                    """
                    INSERT INTO commit_candidates(
                        sha, authored_at, author, subject, body, files_json,
                        parents_json, memory_created
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        commit["sha"],
                        commit.get("authored_at", ""),
                        commit.get("author", ""),
                        commit.get("subject", ""),
                        commit.get("body", ""),
                        json.dumps(files, ensure_ascii=False),
                        json.dumps(commit.get("parents", []), ensure_ascii=False),
                    ),
                )
                connection.execute(
                    "INSERT INTO commit_candidates_fts(sha, subject, body, files) "
                    "VALUES(?, ?, ?, ?)",
                    (
                        commit["sha"],
                        commit.get("subject", ""),
                        commit.get("body", ""),
                        " ".join(files),
                    ),
                )
            connection.commit()

    def search_commit_candidates(
        self, query: str, limit: int = 8
    ) -> List[Dict[str, Any]]:
        fts = _fts_query(query)
        if not fts:
            return []
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT c.*, bm25(commit_candidates_fts) AS rank
                FROM commit_candidates_fts
                JOIN commit_candidates c USING(sha)
                WHERE commit_candidates_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (fts, limit),
            ).fetchall()
        return [self._commit_row(row) for row in rows]

    def get_commit_candidate(self, sha: str) -> Optional[Dict[str, Any]]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM commit_candidates WHERE sha LIKE ? ORDER BY sha LIMIT 1",
                (f"{sha}%",),
            ).fetchone()
        return None if row is None else self._commit_row(row)

    @staticmethod
    def _commit_row(row: sqlite3.Row) -> Dict[str, Any]:
        result = dict(row)
        result["files"] = json.loads(result.pop("files_json"))
        result["parents"] = json.loads(result.pop("parents_json"))
        result["memory_created"] = bool(result["memory_created"])
        return result

    def mark_commit_memory_created(self, sha: str) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                "UPDATE commit_candidates SET memory_created = 1 WHERE sha = ?", (sha,)
            )
            connection.commit()

    def upsert_historical_case(self, case: HistoricalCase) -> None:
        payload = json.dumps(case.to_dict(), ensure_ascii=False)
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO historical_cases(
                    case_id, source_type, repo_fingerprint, created_at,
                    task_type, subtype, task_text, payload_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(case_id) DO UPDATE SET
                    task_type=excluded.task_type,
                    subtype=excluded.subtype,
                    task_text=excluded.task_text,
                    payload_json=excluded.payload_json
                """,
                (
                    case.case_id,
                    case.source_type,
                    case.repo_fingerprint,
                    case.created_at,
                    case.task_type,
                    case.subtype,
                    case.task_text,
                    payload,
                ),
            )
            connection.execute(
                "DELETE FROM historical_cases_fts WHERE case_id = ?", (case.case_id,)
            )
            connection.execute(
                """
                INSERT INTO historical_cases_fts(
                    case_id, task_text, changed_files, changed_symbols
                ) VALUES(?, ?, ?, ?)
                """,
                (
                    case.case_id,
                    case.task_text,
                    " ".join(case.changed_files),
                    " ".join(case.changed_symbols),
                ),
            )
            connection.commit()

    def get_historical_case(self, case_id: str) -> Optional[HistoricalCase]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT payload_json FROM historical_cases WHERE case_id = ?",
                (case_id,),
            ).fetchone()
        if row is None:
            return None
        return HistoricalCase.from_dict(json.loads(row["payload_json"]))

    def search_historical_cases(
        self, query: str, limit: int = 8
    ) -> List[HistoricalCase]:
        fts = _fts_query(query)
        if not fts:
            return []
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT c.payload_json
                FROM historical_cases_fts
                JOIN historical_cases c USING(case_id)
                WHERE historical_cases_fts MATCH ?
                ORDER BY bm25(historical_cases_fts)
                LIMIT ?
                """,
                (fts, limit),
            ).fetchall()
        return [
            HistoricalCase.from_dict(json.loads(row["payload_json"])) for row in rows
        ]

    def get_historical_memory(
        self, repo_fingerprint: str, task_type: str, subtype: str
    ) -> Optional[HistoricalMemory]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT * FROM historical_memories
                WHERE repo_fingerprint = ? AND task_type = ? AND subtype = ?
                """,
                (repo_fingerprint, task_type, subtype),
            ).fetchone()
        if row is None:
            return None
        return HistoricalMemory(
            repo_fingerprint=row["repo_fingerprint"],
            task_type=row["task_type"],
            subtype=row["subtype"],
            content=row["content"],
            evidence_case_ids=json.loads(row["evidence_case_ids_json"]),
            status=row["status"],
            last_updated=row["last_updated"],
        )

    def upsert_historical_memory(self, memory: HistoricalMemory) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO historical_memories(
                    memory_key, repo_fingerprint, task_type, subtype, content,
                    evidence_case_ids_json, status, last_updated
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(memory_key) DO UPDATE SET
                    content=excluded.content,
                    evidence_case_ids_json=excluded.evidence_case_ids_json,
                    status=excluded.status,
                    last_updated=excluded.last_updated
                """,
                (
                    memory.memory_key,
                    memory.repo_fingerprint,
                    memory.task_type,
                    memory.subtype,
                    memory.content,
                    json.dumps(memory.evidence_case_ids, ensure_ascii=False),
                    memory.status,
                    memory.last_updated,
                ),
            )
            connection.commit()

    def list_historical_memories(self) -> List[HistoricalMemory]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM historical_memories ORDER BY task_type, subtype"
            ).fetchall()
        return [
            HistoricalMemory(
                repo_fingerprint=row["repo_fingerprint"],
                task_type=row["task_type"],
                subtype=row["subtype"],
                content=row["content"],
                evidence_case_ids=json.loads(row["evidence_case_ids_json"]),
                status=row["status"],
                last_updated=row["last_updated"],
            )
            for row in rows
        ]

    def upsert_structural_memory(self, memory: StructuralMemory) -> bool:
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO structural_memories(
                    memory_id, repo_fingerprint, owner_node_id, source_id,
                    task_type, subtype, content_hash, payload_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    memory.memory_id,
                    memory.repo_fingerprint,
                    memory.owner_node_id,
                    memory.source_id,
                    memory.task_type,
                    memory.subtype,
                    memory.content_hash,
                    json.dumps(memory.to_dict(), ensure_ascii=False),
                ),
            )
            inserted = cursor.rowcount > 0
            connection.commit()
        return inserted

    def list_structural_memories(
        self, repo_fingerprint: str, owner_node_id: Optional[str] = None
    ) -> List[StructuralMemory]:
        query = (
            "SELECT payload_json FROM structural_memories WHERE repo_fingerprint = ?"
        )
        parameters: List[Any] = [repo_fingerprint]
        if owner_node_id is not None:
            query += " AND owner_node_id = ?"
            parameters.append(owner_node_id)
        query += " ORDER BY owner_node_id, memory_id"
        with closing(self._connect()) as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [StructuralMemory(**json.loads(row["payload_json"])) for row in rows]

    def record_agent_task_import(
        self,
        session_id: str,
        repo_fingerprint: str,
        source_path: str,
        source_hash: str,
        imported_at: str,
        episode_ids: Sequence[str],
    ) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO imported_agent_tasks(
                    session_id, repo_fingerprint, source_path, source_hash,
                    imported_at, episode_ids_json
                ) VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    source_path=excluded.source_path,
                    source_hash=excluded.source_hash,
                    imported_at=excluded.imported_at,
                    episode_ids_json=excluded.episode_ids_json
                """,
                (
                    session_id,
                    repo_fingerprint,
                    source_path,
                    source_hash,
                    imported_at,
                    json.dumps(list(episode_ids), ensure_ascii=False),
                ),
            )
            connection.commit()

    def record_evidence_usage(
        self,
        usage_id: str,
        session_id: str,
        source_type: str,
        source_id: str,
        state: str,
        occurred_at: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO evidence_usage(
                    usage_id, session_id, source_type, source_id, state,
                    occurred_at, details_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    usage_id,
                    session_id,
                    source_type,
                    source_id,
                    state,
                    occurred_at,
                    json.dumps(details or {}, ensure_ascii=False),
                ),
            )
            connection.commit()

    def eligible_commit_usage(self, session_id: str) -> List[Dict[str, Any]]:
        """Return commits actually expanded/confirmed/applied in this session."""

        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT source_id, state, occurred_at, details_json
                FROM evidence_usage
                WHERE session_id = ? AND source_type = 'commit'
                  AND state IN ('expanded', 'source_confirmed', 'applied')
                ORDER BY occurred_at
                """,
                (session_id,),
            ).fetchall()
        return [
            {
                "sha": row["source_id"],
                "state": row["state"],
                "occurred_at": row["occurred_at"],
                "details": json.loads(row["details_json"]),
            }
            for row in rows
        ]

    def record_build_run(self, record: Dict[str, Any]) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO memory_build_runs(
                    run_id, session_id, status, started_at, finished_at,
                    input_json, output_json, error
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["run_id"],
                    record["session_id"],
                    record["status"],
                    record["started_at"],
                    record.get("finished_at", ""),
                    json.dumps(record.get("input", {}), ensure_ascii=False),
                    json.dumps(record.get("output", {}), ensure_ascii=False),
                    record.get("error", ""),
                ),
            )
            connection.commit()
