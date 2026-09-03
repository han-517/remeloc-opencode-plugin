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
    status TEXT NOT NULL DEFAULT 'draft',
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
    status TEXT NOT NULL DEFAULT 'draft',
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

CREATE TABLE IF NOT EXISTS memory_build_reviews (
    run_id TEXT PRIMARY KEY,
    decision TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    reason TEXT NOT NULL,
    reviewed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS commit_memory_conversions (
    sha TEXT NOT NULL,
    task_type TEXT NOT NULL,
    subtype TEXT NOT NULL,
    evidence_version TEXT NOT NULL,
    status TEXT NOT NULL,
    PRIMARY KEY(sha, task_type, subtype, evidence_version)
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
            for table in ("historical_cases", "structural_memories"):
                columns = {
                    str(row[1])
                    for row in connection.execute(f"PRAGMA table_info({table})")
                }
                if "status" not in columns:
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN status TEXT NOT NULL "
                        "DEFAULT 'draft'"
                    )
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

    def rekey_repository(self, old: str, new: str) -> Dict[str, int]:
        """Atomically migrate published/draft memory to a stable repository key."""

        counts = {
            "historical_cases": 0,
            "historical_memories": 0,
            "structural_memories": 0,
            "imported_agent_tasks": 0,
        }
        if not old or old == new:
            return counts
        with closing(self._connect()) as connection:
            for row in connection.execute(
                "SELECT case_id, payload_json FROM historical_cases "
                "WHERE repo_fingerprint = ?",
                (old,),
            ).fetchall():
                payload = json.loads(row["payload_json"])
                payload["repo_fingerprint"] = new
                connection.execute(
                    "UPDATE historical_cases SET repo_fingerprint = ?, "
                    "payload_json = ? WHERE case_id = ?",
                    (new, json.dumps(payload, ensure_ascii=False), row["case_id"]),
                )
                counts["historical_cases"] += 1

            for row in connection.execute(
                "SELECT * FROM historical_memories WHERE repo_fingerprint = ?",
                (old,),
            ).fetchall():
                new_key = f"{new}:{row['task_type']}:{row['subtype']}"
                existing = connection.execute(
                    "SELECT * FROM historical_memories WHERE memory_key = ?",
                    (new_key,),
                ).fetchone()
                old_ids = json.loads(row["evidence_case_ids_json"])
                content = str(row["content"]).replace(old, new)
                if existing is None:
                    connection.execute(
                        "UPDATE historical_memories SET memory_key = ?, "
                        "repo_fingerprint = ?, content = ? WHERE memory_key = ?",
                        (new_key, new, content, row["memory_key"]),
                    )
                else:
                    existing_ids = json.loads(existing["evidence_case_ids_json"])
                    evidence_ids = list(dict.fromkeys([*existing_ids, *old_ids]))
                    use_old = str(row["last_updated"]) > str(existing["last_updated"])
                    merged_content = content if use_old else str(existing["content"])
                    merged_status = (
                        "validated"
                        if "validated" in {row["status"], existing["status"]}
                        else str(existing["status"])
                    )
                    connection.execute(
                        "UPDATE historical_memories SET content = ?, "
                        "evidence_case_ids_json = ?, status = ?, last_updated = ? "
                        "WHERE memory_key = ?",
                        (
                            merged_content,
                            json.dumps(evidence_ids, ensure_ascii=False),
                            merged_status,
                            max(
                                str(row["last_updated"]), str(existing["last_updated"])
                            ),
                            new_key,
                        ),
                    )
                    connection.execute(
                        "DELETE FROM historical_memories WHERE memory_key = ?",
                        (row["memory_key"],),
                    )
                counts["historical_memories"] += 1

            for row in connection.execute(
                "SELECT * FROM structural_memories WHERE repo_fingerprint = ?",
                (old,),
            ).fetchall():
                payload = json.loads(row["payload_json"])
                payload["repo_fingerprint"] = new
                existing = connection.execute(
                    "SELECT memory_id, status, payload_json FROM structural_memories "
                    "WHERE repo_fingerprint = ? AND owner_node_id = ? "
                    "AND content_hash = ?",
                    (new, row["owner_node_id"], row["content_hash"]),
                ).fetchone()
                if existing is not None and existing["memory_id"] != row["memory_id"]:
                    if (
                        row["status"] == "validated"
                        and existing["status"] != "validated"
                    ):
                        existing_payload = json.loads(existing["payload_json"])
                        existing_payload["status"] = "validated"
                        connection.execute(
                            "UPDATE structural_memories SET status = 'validated', "
                            "payload_json = ? WHERE memory_id = ?",
                            (
                                json.dumps(existing_payload, ensure_ascii=False),
                                existing["memory_id"],
                            ),
                        )
                    connection.execute(
                        "DELETE FROM structural_memories WHERE memory_id = ?",
                        (row["memory_id"],),
                    )
                else:
                    connection.execute(
                        "UPDATE structural_memories SET repo_fingerprint = ?, "
                        "payload_json = ? WHERE memory_id = ?",
                        (
                            new,
                            json.dumps(payload, ensure_ascii=False),
                            row["memory_id"],
                        ),
                    )
                counts["structural_memories"] += 1

            cursor = connection.execute(
                "UPDATE imported_agent_tasks SET repo_fingerprint = ? "
                "WHERE repo_fingerprint = ?",
                (new, old),
            )
            counts["imported_agent_tasks"] = max(cursor.rowcount, 0)
            connection.commit()
        return counts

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
        terms = re.findall(
            r"[a-z0-9_./:-]{3,}|[\u3400-\u9fff]{2,}",
            query.lower(),
        )
        with closing(self._connect()) as connection:
            rows = []
            if fts:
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
            fallback_rows = []
            if terms:
                haystack = "lower(subject || ' ' || body || ' ' || files_json)"
                where = " OR ".join(f"{haystack} LIKE ?" for _ in terms)
                fallback_rows = connection.execute(
                    f"SELECT c.*, 0.0 AS rank FROM commit_candidates c "
                    f"WHERE {where} ORDER BY authored_at DESC LIMIT ?",
                    [
                        *(f"%{term}%" for term in terms),
                        max(limit * 20, 200),
                    ],
                ).fetchall()

        ranked: Dict[str, tuple[tuple[int, float, str], Dict[str, Any]]] = {}
        for row in [*rows, *fallback_rows]:
            candidate = self._commit_row(row)
            subject = str(candidate.get("subject") or "").lower()
            searchable = " ".join(
                [
                    subject,
                    str(candidate.get("body") or "").lower(),
                    " ".join(candidate.get("files") or []).lower(),
                ]
            )
            lexical_score = sum(
                3 if term in subject else 1 if term in searchable else 0
                for term in terms
            )
            key = (
                lexical_score,
                -float(candidate.get("rank") or 0.0),
                str(candidate.get("authored_at") or ""),
            )
            current = ranked.get(candidate["sha"])
            if current is None or key > current[0]:
                ranked[candidate["sha"]] = (key, candidate)
        return [
            candidate
            for _, candidate in sorted(
                ranked.values(), key=lambda item: item[0], reverse=True
            )[:limit]
        ]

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

    def memory_inventory(self, status: str = "validated") -> Dict[str, int]:
        """Return usable memory counts for agent-side cold-store decisions."""

        tables = (
            "historical_cases",
            "historical_memories",
            "structural_memories",
        )
        with closing(self._connect()) as connection:
            return {
                table: int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE status = ?", (status,)
                    ).fetchone()[0]
                )
                for table in tables
            }

    def upsert_historical_case(self, case: HistoricalCase) -> None:
        payload = json.dumps(case.to_dict(), ensure_ascii=False)
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO historical_cases(
                    case_id, source_type, repo_fingerprint, created_at,
                    task_type, subtype, task_text, status, payload_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(case_id) DO UPDATE SET
                    task_type=excluded.task_type,
                    subtype=excluded.subtype,
                    task_text=excluded.task_text,
                    status=excluded.status,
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
                    case.status,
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
                "SELECT payload_json, status FROM historical_cases WHERE case_id = ?",
                (case_id,),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        payload["status"] = row["status"]
        return HistoricalCase.from_dict(payload)

    def list_agent_task_cases(self, session_id: str) -> List[HistoricalCase]:
        """Return every case derived from one agent session, regardless of status."""

        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT payload_json, status FROM historical_cases
                WHERE source_type = 'agent_task'
                ORDER BY created_at, case_id
                """
            ).fetchall()
        cases: List[HistoricalCase] = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            if str(payload.get("source_session_id") or "") != session_id:
                continue
            payload["status"] = row["status"]
            cases.append(HistoricalCase.from_dict(payload))
        return cases

    def delete_case_artifacts(self, case_ids: Sequence[str]) -> Dict[str, int]:
        """Delete superseded cases and their Structural Memories atomically."""

        unique_ids = list(dict.fromkeys(str(case_id) for case_id in case_ids))
        if not unique_ids:
            return {"historical_cases": 0, "structural_memories": 0}
        placeholders = ", ".join("?" for _ in unique_ids)
        with closing(self._connect()) as connection:
            structural_count = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM structural_memories "
                    f"WHERE source_id IN ({placeholders})",
                    unique_ids,
                ).fetchone()[0]
            )
            connection.execute(
                f"DELETE FROM structural_memories WHERE source_id IN ({placeholders})",
                unique_ids,
            )
            connection.execute(
                f"DELETE FROM historical_cases_fts WHERE case_id IN ({placeholders})",
                unique_ids,
            )
            connection.execute(
                f"DELETE FROM historical_cases WHERE case_id IN ({placeholders})",
                unique_ids,
            )
            connection.commit()
        return {
            "historical_cases": len(unique_ids),
            "structural_memories": structural_count,
        }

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
                  AND c.status = 'validated'
                ORDER BY bm25(historical_cases_fts)
                LIMIT ?
                """,
                (fts, limit),
            ).fetchall()
        return [
            HistoricalCase.from_dict(json.loads(row["payload_json"])) for row in rows
        ]

    def list_historical_cases(
        self,
        repo_fingerprint: str,
        task_type: str,
        subtype: str,
        status: str = "validated",
    ) -> List[HistoricalCase]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT payload_json, status FROM historical_cases
                WHERE repo_fingerprint = ? AND task_type = ? AND subtype = ?
                  AND status = ?
                ORDER BY created_at, case_id
                """,
                (repo_fingerprint, task_type, subtype, status),
            ).fetchall()
        cases: List[HistoricalCase] = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            payload["status"] = row["status"]
            cases.append(HistoricalCase.from_dict(payload))
        return cases

    def get_historical_memory(
        self, repo_fingerprint: str, task_type: str, subtype: str
    ) -> Optional[HistoricalMemory]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT * FROM historical_memories
                WHERE repo_fingerprint = ? AND task_type = ? AND subtype = ?
                  AND status = 'validated'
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

    def list_historical_memories(
        self, status: Optional[str] = None
    ) -> List[HistoricalMemory]:
        with closing(self._connect()) as connection:
            query = "SELECT * FROM historical_memories"
            parameters: List[Any] = []
            if status is not None:
                query += " WHERE status = ?"
                parameters.append(status)
            rows = connection.execute(
                query + " ORDER BY task_type, subtype", parameters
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

    def delete_historical_memory(
        self, repo_fingerprint: str, task_type: str, subtype: str
    ) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """
                DELETE FROM historical_memories
                WHERE repo_fingerprint = ? AND task_type = ? AND subtype = ?
                """,
                (repo_fingerprint, task_type, subtype),
            )
            connection.commit()

    def set_historical_case_status(self, case_id: str, status: str) -> None:
        case = self.get_historical_case(case_id)
        if case is None:
            return
        case.status = status
        self.upsert_historical_case(case)

    def upsert_structural_memory(self, memory: StructuralMemory) -> bool:
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO structural_memories(
                    memory_id, repo_fingerprint, owner_node_id, source_id,
                    task_type, subtype, content_hash, status, payload_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    memory.memory_id,
                    memory.repo_fingerprint,
                    memory.owner_node_id,
                    memory.source_id,
                    memory.task_type,
                    memory.subtype,
                    memory.content_hash,
                    memory.status,
                    json.dumps(memory.to_dict(), ensure_ascii=False),
                ),
            )
            inserted = cursor.rowcount > 0
            connection.commit()
        return inserted

    def list_structural_memories(
        self,
        repo_fingerprint: str,
        owner_node_id: Optional[str] = None,
        status: str = "validated",
    ) -> List[StructuralMemory]:
        query = (
            "SELECT payload_json, status FROM structural_memories "
            "WHERE repo_fingerprint = ?"
        )
        parameters: List[Any] = [repo_fingerprint]
        if owner_node_id is not None:
            query += " AND owner_node_id = ?"
            parameters.append(owner_node_id)
        query += " AND status = ? ORDER BY owner_node_id, memory_id"
        parameters.append(status)
        with closing(self._connect()) as connection:
            rows = connection.execute(query, parameters).fetchall()
        memories: List[StructuralMemory] = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            payload["status"] = row["status"]
            memories.append(StructuralMemory(**payload))
        return memories

    def set_structural_memory_status(self, memory_id: str, status: str) -> None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT payload_json FROM structural_memories WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
            if row is None:
                return
            payload = json.loads(row["payload_json"])
            payload["status"] = status
            connection.execute(
                """
                UPDATE structural_memories SET status = ?, payload_json = ?
                WHERE memory_id = ?
                """,
                (status, json.dumps(payload, ensure_ascii=False), memory_id),
            )
            connection.commit()

    def remove_unpublished_session_artifacts(self, session_id: str) -> Dict[str, int]:
        """Remove only draft/rejected artifacts for a session before rebuilding."""

        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT case_id, payload_json FROM historical_cases
                WHERE status != 'validated'
                """
            ).fetchall()
            case_ids: List[str] = []
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"])
                except json.JSONDecodeError:
                    continue
                if str(payload.get("source_session_id") or "") == session_id:
                    case_ids.append(str(row["case_id"]))
            if not case_ids:
                return {"historical_cases": 0, "structural_memories": 0}
            placeholders = ", ".join("?" for _ in case_ids)
            structural_count = connection.execute(
                f"""
                SELECT COUNT(*) FROM structural_memories
                WHERE source_id IN ({placeholders}) AND status != 'validated'
                """,
                case_ids,
            ).fetchone()[0]
            connection.execute(
                f"""DELETE FROM structural_memories
                WHERE source_id IN ({placeholders}) AND status != 'validated'""",
                case_ids,
            )
            connection.execute(
                f"DELETE FROM historical_cases_fts WHERE case_id IN ({placeholders})",
                case_ids,
            )
            connection.execute(
                f"""DELETE FROM historical_cases
                WHERE case_id IN ({placeholders}) AND status != 'validated'""",
                case_ids,
            )
            connection.commit()
        return {
            "historical_cases": len(case_ids),
            "structural_memories": int(structural_count),
        }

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

    def commit_usage(
        self,
        session_id: str,
        states: Sequence[str],
    ) -> List[Dict[str, Any]]:
        if not states:
            return []
        placeholders = ", ".join("?" for _ in states)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"""
                SELECT source_id, state, occurred_at, details_json
                FROM evidence_usage
                WHERE session_id = ? AND source_type = 'commit'
                  AND state IN ({placeholders})
                ORDER BY occurred_at
                """,
                (session_id, *states),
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

    def eligible_commit_usage(self, session_id: str) -> List[Dict[str, Any]]:
        """Return commits explicitly confirmed or applied in this session."""

        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT source_id, state, occurred_at, details_json
                FROM evidence_usage
                WHERE session_id = ? AND source_type = 'commit'
                  AND state IN ('source_confirmed', 'applied')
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

    def update_build_run_output(self, run_id: str, output: Dict[str, Any]) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                "UPDATE memory_build_runs SET output_json = ? WHERE run_id = ?",
                (json.dumps(output, ensure_ascii=False), run_id),
            )
            connection.commit()

    def get_build_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM memory_build_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["input"] = json.loads(result.pop("input_json"))
        result["output"] = json.loads(result.pop("output_json"))
        return result

    def get_build_review(self, run_id: str) -> Optional[Dict[str, str]]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM memory_build_reviews WHERE run_id = ?", (run_id,)
            ).fetchone()
        return (
            None
            if row is None
            else {key: str(value) for key, value in dict(row).items()}
        )

    def record_build_review(
        self,
        *,
        run_id: str,
        decision: str,
        reviewer: str,
        reason: str,
        reviewed_at: str,
    ) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO memory_build_reviews(
                    run_id, decision, reviewer, reason, reviewed_at
                ) VALUES(?, ?, ?, ?, ?)
                """,
                (run_id, decision, reviewer, reason, reviewed_at),
            )
            connection.execute(
                """
                UPDATE memory_build_runs SET status = ?, finished_at = ?
                WHERE run_id = ?
                """,
                (decision, reviewed_at, run_id),
            )
            connection.commit()

    def has_validated_commit_conversion(
        self, sha: str, task_type: str, subtype: str
    ) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT 1 FROM commit_memory_conversions
                WHERE sha = ? AND task_type = ? AND subtype = ?
                  AND status = 'validated'
                LIMIT 1
                """,
                (sha, task_type, subtype),
            ).fetchone()
        return row is not None

    def record_commit_conversion(
        self,
        *,
        sha: str,
        task_type: str,
        subtype: str,
        evidence_version: str,
        status: str,
    ) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO commit_memory_conversions(
                    sha, task_type, subtype, evidence_version, status
                ) VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(sha, task_type, subtype, evidence_version)
                DO UPDATE SET status = excluded.status
                """,
                (sha, task_type, subtype, evidence_version, status),
            )
            if status == "validated":
                connection.execute(
                    "UPDATE commit_candidates SET memory_created = 1 WHERE sha = ?",
                    (sha,),
                )
            connection.commit()
