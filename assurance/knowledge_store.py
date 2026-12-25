"""Vendor-neutral SQLite Shared Knowledge & EAC/AEIL Coordination Service.

Zero external dependencies (Python 3.12+ standard library + SQLite WAL + FTS5).
Supports:
- Persistent structured memory with full source & claim provenance
- Exact-match, SQLite FTS5, and deterministic TF-IDF/trigram cosine retrieval
- Idempotent deduplication and append-only version history
- Automatic and explicit contradiction detection (never silently overwrites)
- EAC blind proposals, independent adversarial evaluation, deterministic scoring
- Atomic SQLite task ownership leases & concurrency control (zero duplicate active tasks)
- Structured agent handoffs and persistent resumable checkpoints
- Continuous knowledge reevaluation queue
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KNOWLEDGE_KINDS = frozenset({
    "requirement",
    "architecture",
    "implementation",
    "proposal",
    "research",
    "decision",
    "defect",
    "failure",
    "evidence",
    "task",
})

VERIFICATION_STATUSES = frozenset({
    "verified",
    "locally_tested",
    "proposed",
    "unverified",
    "disputed",
    "superseded",
    "blocked",
})

EVALUATION_VERDICTS = frozenset({"support", "challenge", "reject"})
TASK_STATUSES = frozenset({"claimed", "completed", "released", "blocked"})

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_TOKEN_RE = re.compile(r"[a-z0-9]+")


class ConflictError(ValueError):
    """Raised when a concurrency or ownership invariant would be violated."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("ISO-8601 UTC timestamp string required")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.utcoffset() is None:
        raise ValueError("timestamp must include timezone")
    return parsed.astimezone(timezone.utc)


def _canonical_iso(value: str) -> str:
    return _parse_utc(value).isoformat(timespec="microseconds")


def _require_text(value: Any, field: str, *, allow_newlines: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    cleaned = value.strip()
    if not allow_newlines and _CONTROL_CHAR_RE.search(cleaned):
        raise ValueError(f"{field} contains forbidden control characters")
    return cleaned


def _normalize_claim(text: str) -> str:
    return " ".join(text.lower().split())


def _hash_canonical(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _feature_vector(text: str) -> Counter[str]:
    """Deterministic lexical + character-trigram feature bag for zero-dep semantic similarity."""
    norm = _normalize_claim(text)
    tokens = _TOKEN_RE.findall(norm)
    features: Counter[str] = Counter()
    for tok in tokens:
        features[f"w:{tok}"] += 2.0
        if len(tok) >= 4:
            padded = f"^{tok}$"
            for idx in range(len(padded) - 2):
                features[f"g:{padded[idx : idx + 3]}"] += 0.5
    return features


def _cosine_similarity(vec_a: Counter[str], vec_b: Counter[str]) -> float:
    if not vec_a or not vec_b:
        return 0.0
    common = set(vec_a.keys()) & set(vec_b.keys())
    if not common:
        return 0.0
    dot = sum(vec_a[k] * vec_b[k] for k in common)
    norm_a = math.sqrt(sum(v * v for v in vec_a.values()))
    norm_b = math.sqrt(sum(v * v for v in vec_b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _validate_evidence_list(evidence: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if evidence is None:
        return []
    if not isinstance(evidence, list):
        raise ValueError("evidence must be a list of evidence objects")
    normalized: list[dict[str, Any]] = []
    for item in evidence:
        if not isinstance(item, dict):
            raise ValueError("each evidence item must be an object")
        kind = _require_text(item.get("kind"), "evidence.kind")
        ref = _require_text(item.get("ref"), "evidence.ref")
        summary = _require_text(item.get("summary"), "evidence.summary", allow_newlines=True)
        verified = item.get("verified", False)
        if type(verified) is not bool:
            raise ValueError("evidence.verified must be a boolean")
        normalized.append({
            "kind": kind,
            "ref": ref,
            "summary": summary,
            "verified": verified,
        })
    return normalized


def _validate_str_list(items: list[str] | None, field: str) -> list[str]:
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError(f"{field} must be a list of strings")
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        clean = _require_text(item, f"{field}[]")
        if clean not in seen:
            seen.add(clean)
            result.append(clean)
    return result


class KnowledgeStore:
    """Durable SQLite-backed multi-agent knowledge, EAC, and task coordination store."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self.db = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA busy_timeout = 5000")
        if self.path != ":memory:" and not self.path.startswith("file::memory:"):
            self.db.execute("PRAGMA journal_mode = WAL")
        self._fts_enabled = False
        self._init_schema()

    def __enter__(self) -> KnowledgeStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    def _init_schema(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS knowledge_records (
                record_id TEXT PRIMARY KEY,
                topic_key TEXT NOT NULL,
                kind TEXT NOT NULL,
                claim TEXT NOT NULL,
                normalized_claim TEXT NOT NULL,
                dedup_hash TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL,
                contributing_agent TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                confidence REAL NOT NULL,
                verification_status TEXT NOT NULL,
                dependencies_json TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                content_fingerprint TEXT NOT NULL,
                reevaluate_after TEXT,
                superseded_by TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_knowledge_topic
                ON knowledge_records(topic_key);
            CREATE INDEX IF NOT EXISTS idx_knowledge_status
                ON knowledge_records(verification_status);

            CREATE TABLE IF NOT EXISTS knowledge_versions (
                record_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                claim TEXT NOT NULL,
                source TEXT NOT NULL,
                contributing_agent TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                confidence REAL NOT NULL,
                verification_status TEXT NOT NULL,
                dependencies_json TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                content_fingerprint TEXT NOT NULL,
                archived_at TEXT NOT NULL,
                PRIMARY KEY (record_id, version),
                FOREIGN KEY (record_id) REFERENCES knowledge_records(record_id)
            );

            CREATE TABLE IF NOT EXISTS contradictions (
                contradiction_id TEXT PRIMARY KEY,
                topic_key TEXT NOT NULL,
                record_a TEXT NOT NULL,
                record_b TEXT NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL,
                detected_at TEXT NOT NULL,
                resolved_at TEXT,
                winning_record_id TEXT,
                resolver_agent TEXT,
                resolution_evidence TEXT,
                resolution_note TEXT,
                UNIQUE (record_a, record_b),
                FOREIGN KEY (record_a) REFERENCES knowledge_records(record_id),
                FOREIGN KEY (record_b) REFERENCES knowledge_records(record_id)
            );

            CREATE TABLE IF NOT EXISTS eac_sessions (
                session_id TEXT PRIMARY KEY,
                topic_key TEXT NOT NULL,
                phase TEXT NOT NULL,
                created_at TEXT NOT NULL,
                revealed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS eac_proposals (
                proposal_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                author_agent TEXT NOT NULL,
                title TEXT NOT NULL,
                plan TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                commitment_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (session_id) REFERENCES eac_sessions(session_id)
            );

            CREATE TABLE IF NOT EXISTS eac_evaluations (
                evaluation_id TEXT PRIMARY KEY,
                proposal_id TEXT NOT NULL,
                evaluator_agent TEXT NOT NULL,
                verdict TEXT NOT NULL,
                findings_json TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (proposal_id, evaluator_agent),
                FOREIGN KEY (proposal_id) REFERENCES eac_proposals(proposal_id)
            );

            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                owner_agent TEXT NOT NULL,
                status TEXT NOT NULL,
                acceptance_criteria_json TEXT NOT NULL,
                claimed_at TEXT NOT NULL,
                lease_expires_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                evidence_ref TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS checkpoints (
                checkpoint_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                agent TEXT NOT NULL,
                step TEXT NOT NULL,
                state_json TEXT NOT NULL,
                commit_sha TEXT NOT NULL,
                timestamp TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_checkpoints_task_time
                ON checkpoints(task_id, timestamp DESC);

            CREATE TABLE IF NOT EXISTS handoffs (
                handoff_id TEXT PRIMARY KEY,
                from_agent TEXT NOT NULL,
                to_agent TEXT NOT NULL,
                task_id TEXT NOT NULL,
                summary TEXT NOT NULL,
                next_action TEXT NOT NULL,
                blockers_json TEXT NOT NULL,
                evidence_refs_json TEXT NOT NULL,
                status TEXT NOT NULL,
                timestamp TEXT NOT NULL
            );
            """
        )
        try:
            self.db.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
                    record_id UNINDEXED,
                    topic_key,
                    kind,
                    claim,
                    source,
                    contributing_agent
                )
                """
            )
            self._fts_enabled = True
        except sqlite3.OperationalError:
            self._fts_enabled = False

    def _sync_fts(self, record: dict[str, Any]) -> None:
        if not self._fts_enabled:
            return
        self.db.execute("DELETE FROM knowledge_fts WHERE record_id = ?", (record["record_id"],))
        self.db.execute(
            "INSERT INTO knowledge_fts(record_id, topic_key, kind, claim, source, contributing_agent) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                record["record_id"],
                record["topic_key"],
                record["kind"],
                record["claim"],
                record["source"],
                record["contributing_agent"],
            ),
        )

    def _row_to_record(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "record_id": row["record_id"],
            "topic_key": row["topic_key"],
            "kind": row["kind"],
            "claim": row["claim"],
            "source": row["source"],
            "contributing_agent": row["contributing_agent"],
            "timestamp": row["timestamp"],
            "confidence": row["confidence"],
            "verification_status": row["verification_status"],
            "dependencies": json.loads(row["dependencies_json"]),
            "evidence": json.loads(row["evidence_json"]),
            "version": row["version"],
            "content_fingerprint": row["content_fingerprint"],
            "reevaluate_after": row["reevaluate_after"],
            "superseded_by": row["superseded_by"],
        }

    # ------------------------------------------------------------------
    # Knowledge CRUD, Deduplication, Versioning & Contradiction Detection
    # ------------------------------------------------------------------

    def add_record(
        self,
        *,
        topic_key: str,
        kind: str,
        claim: str,
        source: str,
        contributing_agent: str,
        timestamp: str,
        confidence: float,
        verification_status: str,
        dependencies: list[str] | None = None,
        evidence: list[dict[str, Any]] | None = None,
        record_id: str | None = None,
        reevaluate_after: str | None = None,
    ) -> dict[str, Any]:
        """Insert a knowledge record with deduplication and automatic contradiction detection."""
        clean_topic = _require_text(topic_key, "topic_key")
        if kind not in KNOWLEDGE_KINDS:
            raise ValueError(f"invalid kind: {kind}")
        clean_claim = _require_text(claim, "claim", allow_newlines=True)
        clean_source = _require_text(source, "source")
        clean_agent = _require_text(contributing_agent, "contributing_agent").lower()
        clean_ts = _canonical_iso(timestamp)
        if type(confidence) not in (int, float) or not (0.0 <= float(confidence) <= 1.0):
            raise ValueError("confidence must be a number between 0.0 and 1.0")
        conf = float(confidence)
        if verification_status not in VERIFICATION_STATUSES:
            raise ValueError(f"invalid verification_status: {verification_status}")
        deps = _validate_str_list(dependencies, "dependencies")
        ev = _validate_evidence_list(evidence)
        reeval = _canonical_iso(reevaluate_after) if reevaluate_after is not None else None
        if record_id is not None:
            rid = _require_text(record_id, "record_id")
        else:
            rid = f"K-{uuid.uuid4().hex[:10].upper()}"

        norm_claim = _normalize_claim(clean_claim)
        dedup_hash = _hash_canonical([clean_topic, kind, norm_claim, clean_source, clean_agent])
        fingerprint = _hash_canonical({
            "topic_key": clean_topic,
            "kind": kind,
            "claim": clean_claim,
            "source": clean_source,
            "contributing_agent": clean_agent,
            "timestamp": clean_ts,
            "confidence": conf,
            "verification_status": verification_status,
            "dependencies": deps,
            "evidence": ev,
        })

        self.db.execute("BEGIN IMMEDIATE")
        try:
            existing_dup = self.db.execute(
                "SELECT * FROM knowledge_records WHERE dedup_hash = ?", (dedup_hash,)
            ).fetchone()
            if existing_dup is not None:
                self.db.execute("ROLLBACK")
                return {
                    "created": False,
                    "duplicate_of": existing_dup["record_id"],
                    "record": self._row_to_record(existing_dup),
                    "contradictions": [],
                }

            existing_id = self.db.execute(
                "SELECT record_id FROM knowledge_records WHERE record_id = ?", (rid,)
            ).fetchone()
            if existing_id is not None:
                raise ConflictError(f"record_id already exists: {rid}; use update_record() to version")

            self.db.execute(
                """
                INSERT INTO knowledge_records (
                    record_id, topic_key, kind, claim, normalized_claim, dedup_hash,
                    source, contributing_agent, timestamp, confidence, verification_status,
                    dependencies_json, evidence_json, version, content_fingerprint,
                    reevaluate_after, superseded_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, NULL)
                """,
                (
                    rid,
                    clean_topic,
                    kind,
                    clean_claim,
                    norm_claim,
                    dedup_hash,
                    clean_source,
                    clean_agent,
                    clean_ts,
                    conf,
                    verification_status,
                    json.dumps(deps),
                    json.dumps(ev, sort_keys=True),
                    fingerprint,
                    reeval,
                ),
            )
            row = self.db.execute(
                "SELECT * FROM knowledge_records WHERE record_id = ?", (rid,)
            ).fetchone()
            record = self._row_to_record(row)
            self._sync_fts(record)

            # Detect contradictions against active records on the same topic_key with a different claim
            peers = self.db.execute(
                """
                SELECT record_id, normalized_claim
                FROM knowledge_records
                WHERE topic_key = ?
                  AND record_id != ?
                  AND verification_status != 'superseded'
                  AND superseded_by IS NULL
                """,
                (clean_topic, rid),
            ).fetchall()

            new_contradictions: list[dict[str, Any]] = []
            for peer in peers:
                if peer["normalized_claim"] != norm_claim:
                    a_id, b_id = sorted((peer["record_id"], rid))
                    cid = f"C-{uuid.uuid4().hex[:10].upper()}"
                    cur = self.db.execute(
                        """
                        INSERT OR IGNORE INTO contradictions (
                            contradiction_id, topic_key, record_a, record_b,
                            reason, status, detected_at
                        ) VALUES (?, ?, ?, ?, ?, 'open', ?)
                        """,
                        (
                            cid,
                            clean_topic,
                            a_id,
                            b_id,
                            "conflicting claims on same topic_key",
                            clean_ts,
                        ),
                    )
                    if cur.rowcount == 1:
                        new_contradictions.append({
                            "contradiction_id": cid,
                            "topic_key": clean_topic,
                            "record_a": a_id,
                            "record_b": b_id,
                            "status": "open",
                        })

            self.db.execute("COMMIT")
            return {
                "created": True,
                "duplicate_of": None,
                "record": record,
                "contradictions": new_contradictions,
            }
        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def update_record(
        self,
        record_id: str,
        *,
        claim: str | None = None,
        source: str | None = None,
        contributing_agent: str,
        timestamp: str,
        confidence: float | None = None,
        verification_status: str | None = None,
        dependencies: list[str] | None = None,
        evidence: list[dict[str, Any]] | None = None,
        reevaluate_after: str | None = None,
    ) -> dict[str, Any]:
        """Create a new version of an existing record while preserving full prior history."""
        rid = _require_text(record_id, "record_id")
        clean_agent = _require_text(contributing_agent, "contributing_agent").lower()
        clean_ts = _canonical_iso(timestamp)

        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute(
                "SELECT * FROM knowledge_records WHERE record_id = ?", (rid,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown record_id: {rid}")

            # Archive current version before modifying
            self.db.execute(
                """
                INSERT INTO knowledge_versions (
                    record_id, version, claim, source, contributing_agent, timestamp,
                    confidence, verification_status, dependencies_json, evidence_json,
                    content_fingerprint, archived_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["record_id"],
                    row["version"],
                    row["claim"],
                    row["source"],
                    row["contributing_agent"],
                    row["timestamp"],
                    row["confidence"],
                    row["verification_status"],
                    row["dependencies_json"],
                    row["evidence_json"],
                    row["content_fingerprint"],
                    clean_ts,
                ),
            )

            new_claim = _require_text(claim, "claim", allow_newlines=True) if claim is not None else row["claim"]
            new_source = _require_text(source, "source") if source is not None else row["source"]
            if confidence is not None:
                if type(confidence) not in (int, float) or not (0.0 <= float(confidence) <= 1.0):
                    raise ValueError("confidence must be between 0.0 and 1.0")
                new_conf = float(confidence)
            else:
                new_conf = row["confidence"]

            if verification_status is not None:
                if verification_status not in VERIFICATION_STATUSES:
                    raise ValueError(f"invalid verification_status: {verification_status}")
                new_status = verification_status
            else:
                new_status = row["verification_status"]

            new_deps = _validate_str_list(dependencies, "dependencies") if dependencies is not None else json.loads(row["dependencies_json"])
            new_ev = _validate_evidence_list(evidence) if evidence is not None else json.loads(row["evidence_json"])
            new_reeval = _canonical_iso(reevaluate_after) if reevaluate_after is not None else row["reevaluate_after"]
            new_version = row["version"] + 1
            norm_claim = _normalize_claim(new_claim)
            dedup_hash = _hash_canonical([row["topic_key"], row["kind"], norm_claim, new_source, clean_agent, new_version])
            fingerprint = _hash_canonical({
                "topic_key": row["topic_key"],
                "kind": row["kind"],
                "claim": new_claim,
                "source": new_source,
                "contributing_agent": clean_agent,
                "timestamp": clean_ts,
                "confidence": new_conf,
                "verification_status": new_status,
                "dependencies": new_deps,
                "evidence": new_ev,
                "version": new_version,
            })

            self.db.execute(
                """
                UPDATE knowledge_records
                SET claim = ?, normalized_claim = ?, dedup_hash = ?, source = ?,
                    contributing_agent = ?, timestamp = ?, confidence = ?,
                    verification_status = ?, dependencies_json = ?, evidence_json = ?,
                    version = ?, content_fingerprint = ?, reevaluate_after = ?
                WHERE record_id = ?
                """,
                (
                    new_claim,
                    norm_claim,
                    dedup_hash,
                    new_source,
                    clean_agent,
                    clean_ts,
                    new_conf,
                    new_status,
                    json.dumps(new_deps),
                    json.dumps(new_ev, sort_keys=True),
                    new_version,
                    fingerprint,
                    new_reeval,
                    rid,
                ),
            )
            updated_row = self.db.execute(
                "SELECT * FROM knowledge_records WHERE record_id = ?", (rid,)
            ).fetchone()
            record = self._row_to_record(updated_row)
            self._sync_fts(record)
            if new_status != "superseded":
                peers = self.db.execute(
                    """
                    SELECT record_id, normalized_claim
                    FROM knowledge_records
                    WHERE topic_key = ?
                      AND record_id != ?
                      AND verification_status != 'superseded'
                      AND superseded_by IS NULL
                    """,
                    (row["topic_key"], rid),
                ).fetchall()
                for peer in peers:
                    if peer["normalized_claim"] != norm_claim:
                        a_id, b_id = sorted((peer["record_id"], rid))
                        cid = f"C-{uuid.uuid4().hex[:10].upper()}"
                        self.db.execute(
                            """
                            INSERT OR IGNORE INTO contradictions (
                                contradiction_id, topic_key, record_a, record_b,
                                reason, status, detected_at
                            ) VALUES (?, ?, ?, ?, ?, 'open', ?)
                            """,
                            (
                                cid,
                                row["topic_key"],
                                a_id,
                                b_id,
                                "conflicting claims after record update",
                                clean_ts,
                            ),
                        )
            self.db.execute("COMMIT")
            return record
        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def get_record(self, record_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM knowledge_records WHERE record_id = ?", (record_id,)
        ).fetchone()
        return self._row_to_record(row) if row else None

    def get_history(self, record_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM knowledge_versions WHERE record_id = ? ORDER BY version ASC",
            (record_id,),
        ).fetchall()
        history = [
            {
                "record_id": r["record_id"],
                "version": r["version"],
                "claim": r["claim"],
                "source": r["source"],
                "contributing_agent": r["contributing_agent"],
                "timestamp": r["timestamp"],
                "confidence": r["confidence"],
                "verification_status": r["verification_status"],
                "dependencies": json.loads(r["dependencies_json"]),
                "evidence": json.loads(r["evidence_json"]),
                "content_fingerprint": r["content_fingerprint"],
                "archived_at": r["archived_at"],
            }
            for r in rows
        ]
        current = self.get_record(record_id)
        if current is not None:
            history.append(current)
        return history

    def search(
        self,
        *,
        query: str | None = None,
        topic_key: str | None = None,
        kind: str | None = None,
        verification_status: str | None = None,
        contributing_agent: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Exact-match filtering plus combined SQLite FTS5 & deterministic semantic cosine ranking."""
        if not isinstance(limit, int) or limit < 1 or limit > 200:
            raise ValueError("limit must be an integer between 1 and 200")

        clauses: list[str] = []
        params: list[Any] = []
        if topic_key is not None:
            clauses.append("topic_key = ?")
            params.append(topic_key)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if verification_status is not None:
            clauses.append("verification_status = ?")
            params.append(verification_status)
        if contributing_agent is not None:
            clauses.append("contributing_agent = ?")
            params.append(contributing_agent.lower())

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.execute(
            f"SELECT * FROM knowledge_records{where} ORDER BY timestamp DESC, record_id ASC",
            params,
        ).fetchall()
        records = [self._row_to_record(r) for r in rows]

        if not query or not query.strip():
            return [{"record": rec, "score": 1.0, "match_type": "exact_filter"} for rec in records[:limit]]

        q_clean = query.strip()
        q_norm = _normalize_claim(q_clean)
        q_vec = _feature_vector(q_clean)

        fts_ranks: dict[str, float] = {}
        if self._fts_enabled:
            safe_terms = _TOKEN_RE.findall(q_norm)
            if safe_terms:
                fts_expr = " OR ".join(f'"{t}"' for t in safe_terms)
                try:
                    fts_rows = self.db.execute(
                        "SELECT record_id, bm25(knowledge_fts) AS rank FROM knowledge_fts WHERE knowledge_fts MATCH ?",
                        (fts_expr,),
                    ).fetchall()
                    for fr in fts_rows:
                        # bm25 returns more negative for better matches in SQLite FTS5
                        fts_ranks[fr["record_id"]] = 1.0 / (1.0 + max(0.0, float(fr["rank"]) + 10.0))
                except sqlite3.OperationalError:
                    pass

        scored: list[dict[str, Any]] = []
        for rec in records:
            haystack = f"{rec['topic_key']} {rec['kind']} {rec['claim']} {rec['source']}"
            exact_bonus = 1.0 if q_norm in _normalize_claim(haystack) else 0.0
            fts_score = fts_ranks.get(rec["record_id"], 0.0)
            sem_score = _cosine_similarity(q_vec, _feature_vector(haystack))
            total = round(exact_bonus * 2.0 + fts_score * 1.5 + sem_score, 6)
            if total > 0.08:
                match_type = "exact" if exact_bonus else ("fts5" if fts_score > 0 else "semantic")
                scored.append({"record": rec, "score": total, "match_type": match_type})

        scored.sort(key=lambda item: (-item["score"], item["record"]["record_id"]))
        return scored[:limit]

    def list_contradictions(self, *, status: str | None = None) -> list[dict[str, Any]]:
        if status is not None:
            rows = self.db.execute(
                "SELECT * FROM contradictions WHERE status = ? ORDER BY detected_at DESC, contradiction_id ASC",
                (status,),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM contradictions ORDER BY detected_at DESC, contradiction_id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def resolve_contradiction(
        self,
        *,
        contradiction_id: str,
        winning_record_id: str,
        resolver_agent: str,
        evidence_ref: str,
        resolution_note: str,
        timestamp: str,
    ) -> dict[str, Any]:
        """Resolve a contradiction with explicit evidence while preserving both records."""
        cid = _require_text(contradiction_id, "contradiction_id")
        winner = _require_text(winning_record_id, "winning_record_id")
        agent = _require_text(resolver_agent, "resolver_agent").lower()
        ev_ref = _require_text(evidence_ref, "evidence_ref")
        note = _require_text(resolution_note, "resolution_note", allow_newlines=True)
        ts = _canonical_iso(timestamp)

        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute(
                "SELECT * FROM contradictions WHERE contradiction_id = ?", (cid,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown contradiction_id: {cid}")
            if row["status"] == "resolved":
                raise ConflictError(f"contradiction already resolved: {cid}")
            if winner not in (row["record_a"], row["record_b"]):
                raise ValueError("winning_record_id must be one of the contradicting records")
            loser = row["record_b"] if winner == row["record_a"] else row["record_a"]

            self.db.execute(
                """
                UPDATE contradictions
                SET status = 'resolved', resolved_at = ?, winning_record_id = ?,
                    resolver_agent = ?, resolution_evidence = ?, resolution_note = ?
                WHERE contradiction_id = ?
                """,
                (ts, winner, agent, ev_ref, note, cid),
            )
            self.db.execute(
                "UPDATE knowledge_records SET verification_status = 'superseded', superseded_by = ? WHERE record_id = ?",
                (winner, loser),
            )
            updated = self.db.execute(
                "SELECT * FROM contradictions WHERE contradiction_id = ?", (cid,)
            ).fetchone()
            self.db.execute("COMMIT")
            return dict(updated)
        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def due_for_reevaluation(self, *, now: str | None = None) -> list[dict[str, Any]]:
        """Identify records needing reevaluation: expired TTL, open contradictions, disputed/unverified, or stale deps."""
        now_iso = _canonical_iso(now or _utc_now_iso())
        rows = self.db.execute(
            "SELECT * FROM knowledge_records WHERE verification_status != 'superseded'"
        ).fetchall()
        open_contradictions = self.db.execute(
            "SELECT record_a, record_b FROM contradictions WHERE status = 'open'"
        ).fetchall()
        contradicted_ids: set[str] = set()
        for c in open_contradictions:
            contradicted_ids.add(c["record_a"])
            contradicted_ids.add(c["record_b"])

        stale_ids = {
            r["record_id"]
            for r in self.db.execute(
                "SELECT record_id FROM knowledge_records WHERE verification_status IN ('superseded', 'disputed')"
            ).fetchall()
        }

        flagged: list[dict[str, Any]] = []
        for row in rows:
            rec = self._row_to_record(row)
            reasons: list[str] = []
            if rec["reevaluate_after"] and rec["reevaluate_after"] <= now_iso:
                reasons.append("reevaluation_window_elapsed")
            if rec["record_id"] in contradicted_ids:
                reasons.append("open_contradiction")
            if rec["verification_status"] in ("unverified", "disputed"):
                reasons.append(f"status_{rec['verification_status']}")
            if any(dep in stale_ids for dep in rec["dependencies"]):
                reasons.append("dependency_superseded_or_disputed")
            if reasons:
                flagged.append({"record_id": rec["record_id"], "topic_key": rec["topic_key"], "reasons": reasons})

        flagged.sort(key=lambda item: item["record_id"])
        return flagged

    # ------------------------------------------------------------------
    # EAC: Blind Proposals, Independent Evaluation & Deterministic Scoring
    # ------------------------------------------------------------------

    def create_session(self, *, session_id: str, topic_key: str, timestamp: str) -> dict[str, Any]:
        sid = _require_text(session_id, "session_id")
        topic = _require_text(topic_key, "topic_key")
        ts = _canonical_iso(timestamp)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                "INSERT INTO eac_sessions(session_id, topic_key, phase, created_at, revealed_at) VALUES (?, ?, 'blind', ?, NULL)",
                (sid, topic, ts),
            )
            self.db.execute("COMMIT")
            return {"session_id": sid, "topic_key": topic, "phase": "blind", "created_at": ts, "revealed_at": None}
        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def submit_proposal(
        self,
        *,
        session_id: str,
        author_agent: str,
        title: str,
        plan: str,
        evidence: list[dict[str, Any]] | None = None,
        timestamp: str,
        proposal_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit an independent proposal during the blind phase with cryptographic commitment."""
        sid = _require_text(session_id, "session_id")
        agent = _require_text(author_agent, "author_agent").lower()
        clean_title = _require_text(title, "title")
        clean_plan = _require_text(plan, "plan", allow_newlines=True)
        ev = _validate_evidence_list(evidence)
        ts = _canonical_iso(timestamp)
        pid = _require_text(proposal_id, "proposal_id") if proposal_id else f"P-{uuid.uuid4().hex[:10].upper()}"
        commitment = _hash_canonical({"session_id": sid, "author_agent": agent, "title": clean_title, "plan": clean_plan})

        self.db.execute("BEGIN IMMEDIATE")
        try:
            session = self.db.execute(
                "SELECT phase FROM eac_sessions WHERE session_id = ?", (sid,)
            ).fetchone()
            if session is None:
                raise KeyError(f"unknown session_id: {sid}")
            if session["phase"] != "blind":
                raise RuntimeError("blind proposal window is closed after reveal")

            self.db.execute(
                """
                INSERT INTO eac_proposals (
                    proposal_id, session_id, author_agent, title, plan,
                    evidence_json, commitment_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (pid, sid, agent, clean_title, clean_plan, json.dumps(ev, sort_keys=True), commitment, ts),
            )
            self.db.execute("COMMIT")
            return {
                "proposal_id": pid,
                "session_id": sid,
                "author_agent": agent,
                "title": clean_title,
                "plan": clean_plan,
                "evidence": ev,
                "commitment_hash": commitment,
                "created_at": ts,
            }
        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def list_proposals(self, *, session_id: str, requesting_agent: str) -> list[dict[str, Any]]:
        """During blind phase, only returns the requesting agent's own proposals."""
        sid = _require_text(session_id, "session_id")
        agent = _require_text(requesting_agent, "requesting_agent").lower()
        session = self.db.execute(
            "SELECT phase FROM eac_sessions WHERE session_id = ?", (sid,)
        ).fetchone()
        if session is None:
            raise KeyError(f"unknown session_id: {sid}")

        if session["phase"] == "blind":
            rows = self.db.execute(
                "SELECT * FROM eac_proposals WHERE session_id = ? AND author_agent = ? ORDER BY created_at ASC",
                (sid, agent),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM eac_proposals WHERE session_id = ? ORDER BY created_at ASC",
                (sid,),
            ).fetchall()
        return [
            {
                "proposal_id": r["proposal_id"],
                "session_id": r["session_id"],
                "author_agent": r["author_agent"],
                "title": r["title"],
                "plan": r["plan"],
                "evidence": json.loads(r["evidence_json"]),
                "commitment_hash": r["commitment_hash"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def reveal_session(self, *, session_id: str, timestamp: str) -> dict[str, Any]:
        sid = _require_text(session_id, "session_id")
        ts = _canonical_iso(timestamp)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            session = self.db.execute(
                "SELECT * FROM eac_sessions WHERE session_id = ?", (sid,)
            ).fetchone()
            if session is None:
                raise KeyError(f"unknown session_id: {sid}")
            if session["phase"] == "blind":
                self.db.execute(
                    "UPDATE eac_sessions SET phase = 'revealed', revealed_at = ? WHERE session_id = ?",
                    (ts, sid),
                )
            updated = self.db.execute(
                "SELECT * FROM eac_sessions WHERE session_id = ?", (sid,)
            ).fetchone()
            self.db.execute("COMMIT")
            return dict(updated)
        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def submit_evaluation(
        self,
        *,
        proposal_id: str,
        evaluator_agent: str,
        verdict: str,
        findings: list[str],
        evidence: list[dict[str, Any]] | None = None,
        timestamp: str,
    ) -> dict[str, Any]:
        """Record an independent adversarial evaluation. Rejects self-review and pre-reveal review."""
        pid = _require_text(proposal_id, "proposal_id")
        agent = _require_text(evaluator_agent, "evaluator_agent").lower()
        if verdict not in EVALUATION_VERDICTS:
            raise ValueError(f"invalid verdict: {verdict}")
        clean_findings = _validate_str_list(findings, "findings")
        ev = _validate_evidence_list(evidence)
        ts = _canonical_iso(timestamp)
        eid = f"E-{uuid.uuid4().hex[:10].upper()}"

        self.db.execute("BEGIN IMMEDIATE")
        try:
            prop = self.db.execute(
                """
                SELECT p.proposal_id, p.author_agent, s.phase
                FROM eac_proposals p
                JOIN eac_sessions s ON s.session_id = p.session_id
                WHERE p.proposal_id = ?
                """,
                (pid,),
            ).fetchone()
            if prop is None:
                raise KeyError(f"unknown proposal_id: {pid}")
            if prop["phase"] != "revealed":
                raise RuntimeError("cannot evaluate proposal before session reveal")
            if prop["author_agent"] == agent:
                raise ValueError("independent review required: author cannot evaluate own proposal")
            dup_eval = self.db.execute(
                "SELECT evaluation_id FROM eac_evaluations WHERE proposal_id = ? AND evaluator_agent = ?",
                (pid, agent),
            ).fetchone()
            if dup_eval is not None:
                raise ConflictError(f"evaluator {agent} already evaluated proposal {pid}")

            self.db.execute(
                """
                INSERT INTO eac_evaluations (
                    evaluation_id, proposal_id, evaluator_agent, verdict,
                    findings_json, evidence_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (eid, pid, agent, verdict, json.dumps(clean_findings), json.dumps(ev, sort_keys=True), ts),
            )
            self.db.execute("COMMIT")
            return {
                "evaluation_id": eid,
                "proposal_id": pid,
                "evaluator_agent": agent,
                "verdict": verdict,
                "findings": clean_findings,
                "evidence": ev,
                "created_at": ts,
            }
        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def score_proposal(self, proposal_id: str) -> dict[str, Any]:
        """Deterministic evidence-first scoring.

        Verified evidence takes precedence over agent consensus or vote counts:
        - Zero verified proposal evidence -> never passes (`insufficient_evidence`).
        - Any independent `reject` with verified counter-evidence -> `rejected`.
        - Requires at least one independent evaluation (`pending_independent_review`).
        """
        pid = _require_text(proposal_id, "proposal_id")
        prop = self.db.execute(
            "SELECT * FROM eac_proposals WHERE proposal_id = ?", (pid,)
        ).fetchone()
        if prop is None:
            raise KeyError(f"unknown proposal_id: {pid}")

        prop_evidence = json.loads(prop["evidence_json"])
        verified_prop_ev = sum(1 for e in prop_evidence if e.get("verified") is True)
        unverified_prop_ev = len(prop_evidence) - verified_prop_ev

        eval_rows = self.db.execute(
            "SELECT * FROM eac_evaluations WHERE proposal_id = ? ORDER BY created_at ASC",
            (pid,),
        ).fetchall()

        supports = 0
        challenges = 0
        rejects = 0
        verified_support_ev = 0
        verified_counter_ev = 0
        independent_evaluators: set[str] = set()

        for er in eval_rows:
            independent_evaluators.add(er["evaluator_agent"])
            ev_list = json.loads(er["evidence_json"])
            v_count = sum(1 for e in ev_list if e.get("verified") is True)
            if er["verdict"] == "support":
                supports += 1
                verified_support_ev += v_count
            elif er["verdict"] == "challenge":
                challenges += 1
                verified_counter_ev += v_count
            elif er["verdict"] == "reject":
                rejects += 1
                verified_counter_ev += v_count

        # Deterministic score: verified evidence dominates; unverified votes carry minimal weight
        score = (
            verified_prop_ev * 10
            + verified_support_ev * 6
            + supports * 1
            - verified_counter_ev * 12
            - rejects * 8
            - challenges * 3
            - (2 if unverified_prop_ev > 0 and verified_prop_ev == 0 else 0)
        )

        if verified_prop_ev == 0:
            decision = "insufficient_evidence"
        elif rejects > 0 and (verified_counter_ev > 0 or score < 0):
            decision = "rejected"
        elif not independent_evaluators:
            decision = "pending_independent_review"
        elif rejects > 0 or (challenges > 0 and verified_counter_ev > 0):
            decision = "needs_remediation"
        else:
            decision = "verified_ready_for_approval"

        return {
            "proposal_id": pid,
            "author_agent": prop["author_agent"],
            "decision": decision,
            "score": score,
            "verified_proposal_evidence": verified_prop_ev,
            "independent_evaluators": sorted(independent_evaluators),
            "verdicts": {"support": supports, "challenge": challenges, "reject": rejects},
            "verified_counter_evidence": verified_counter_ev,
        }

    # ------------------------------------------------------------------
    # Task Ownership, Concurrency Control, Checkpoints & Agent Handoffs
    # ------------------------------------------------------------------

    def claim_task(
        self,
        *,
        task_id: str,
        owner_agent: str,
        acceptance_criteria: list[str],
        timestamp: str,
        lease_seconds: int = 3600,
    ) -> dict[str, Any]:
        """Atomically claim a task lease; prevents duplicate active ownership across agents."""
        tid = _require_text(task_id, "task_id")
        owner = _require_text(owner_agent, "owner_agent").lower()
        criteria = _validate_str_list(acceptance_criteria, "acceptance_criteria")
        if not criteria:
            raise ValueError("acceptance_criteria must contain at least one measurable criterion")
        if type(lease_seconds) is not int or lease_seconds < 60 or lease_seconds > 86400:
            raise ValueError("lease_seconds must be an integer between 60 and 86400")
        now_dt = _parse_utc(timestamp)
        now_iso = now_dt.isoformat(timespec="microseconds")
        expires_iso = (now_dt + timedelta(seconds=lease_seconds)).isoformat(timespec="microseconds")

        self.db.execute("BEGIN IMMEDIATE")
        try:
            existing = self.db.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            if existing is not None:
                if existing["status"] == "claimed":
                    lease_active = existing["lease_expires_at"] > now_iso
                    if lease_active and existing["owner_agent"] != owner:
                        raise ConflictError(
                            f"task {tid} is actively claimed by {existing['owner_agent']} until {existing['lease_expires_at']}"
                        )
                self.db.execute(
                    """
                    UPDATE tasks
                    SET owner_agent = ?, status = 'claimed', acceptance_criteria_json = ?,
                        claimed_at = ?, lease_expires_at = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (owner, json.dumps(criteria), now_iso, expires_iso, now_iso, tid),
                )
            else:
                self.db.execute(
                    """
                    INSERT INTO tasks (
                        task_id, owner_agent, status, acceptance_criteria_json,
                        claimed_at, lease_expires_at, updated_at, evidence_ref
                    ) VALUES (?, ?, 'claimed', ?, ?, ?, ?, '')
                    """,
                    (tid, owner, json.dumps(criteria), now_iso, expires_iso, now_iso),
                )
            row = self.db.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            self.db.execute("COMMIT")
            return self._row_to_task(row)
        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def release_task(
        self,
        *,
        task_id: str,
        owner_agent: str,
        status: str,
        timestamp: str,
        evidence_ref: str = "",
    ) -> dict[str, Any]:
        """Transition a claimed task; only the active owner may complete or release it."""
        tid = _require_text(task_id, "task_id")
        owner = _require_text(owner_agent, "owner_agent").lower()
        if status not in ("completed", "released", "blocked"):
            raise ValueError("status must be 'completed', 'released', or 'blocked'")
        if status == "completed" and not (isinstance(evidence_ref, str) and evidence_ref.strip()):
            raise ValueError("completed task requires non-empty evidence_ref")
        now_iso = _canonical_iso(timestamp)

        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            if row is None:
                raise KeyError(f"unknown task_id: {tid}")
            if row["owner_agent"] != owner:
                raise ConflictError(f"task {tid} is owned by {row['owner_agent']}, not {owner}")
            self.db.execute(
                "UPDATE tasks SET status = ?, updated_at = ?, evidence_ref = ? WHERE task_id = ?",
                (status, now_iso, evidence_ref.strip(), tid),
            )
            updated = self.db.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            self.db.execute("COMMIT")
            return self._row_to_task(updated)
        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def _row_to_task(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_id": row["task_id"],
            "owner_agent": row["owner_agent"],
            "status": row["status"],
            "acceptance_criteria": json.loads(row["acceptance_criteria_json"]),
            "claimed_at": row["claimed_at"],
            "lease_expires_at": row["lease_expires_at"],
            "updated_at": row["updated_at"],
            "evidence_ref": row["evidence_ref"],
        }

    def save_checkpoint(
        self,
        *,
        task_id: str,
        agent: str,
        step: str,
        state: dict[str, Any],
        timestamp: str,
        commit_sha: str = "",
    ) -> dict[str, Any]:
        tid = _require_text(task_id, "task_id")
        clean_agent = _require_text(agent, "agent").lower()
        clean_step = _require_text(step, "step")
        if not isinstance(state, dict):
            raise ValueError("state must be a JSON object")
        ts = _canonical_iso(timestamp)
        cid = f"CHK-{uuid.uuid4().hex[:10].upper()}"
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                """
                INSERT INTO checkpoints (checkpoint_id, task_id, agent, step, state_json, commit_sha, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (cid, tid, clean_agent, clean_step, json.dumps(state, sort_keys=True), commit_sha.strip(), ts),
            )
            self.db.execute("COMMIT")
            return {
                "checkpoint_id": cid,
                "task_id": tid,
                "agent": clean_agent,
                "step": clean_step,
                "state": state,
                "commit_sha": commit_sha.strip(),
                "timestamp": ts,
            }
        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def latest_checkpoint(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM checkpoints WHERE task_id = ? ORDER BY timestamp DESC, checkpoint_id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "checkpoint_id": row["checkpoint_id"],
            "task_id": row["task_id"],
            "agent": row["agent"],
            "step": row["step"],
            "state": json.loads(row["state_json"]),
            "commit_sha": row["commit_sha"],
            "timestamp": row["timestamp"],
        }

    def publish_handoff(
        self,
        *,
        from_agent: str,
        to_agent: str,
        task_id: str,
        summary: str,
        next_action: str,
        blockers: list[str] | None = None,
        evidence_refs: list[str] | None = None,
        timestamp: str,
    ) -> dict[str, Any]:
        src = _require_text(from_agent, "from_agent").lower()
        dst = _require_text(to_agent, "to_agent").lower()
        tid = _require_text(task_id, "task_id")
        clean_summary = _require_text(summary, "summary", allow_newlines=True)
        clean_next = _require_text(next_action, "next_action", allow_newlines=True)
        clean_blockers = _validate_str_list(blockers, "blockers")
        clean_refs = _validate_str_list(evidence_refs, "evidence_refs")
        ts = _canonical_iso(timestamp)
        hid = f"HO-{uuid.uuid4().hex[:10].upper()}"
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                """
                INSERT INTO handoffs (
                    handoff_id, from_agent, to_agent, task_id, summary, next_action,
                    blockers_json, evidence_refs_json, status, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                """,
                (
                    hid,
                    src,
                    dst,
                    tid,
                    clean_summary,
                    clean_next,
                    json.dumps(clean_blockers),
                    json.dumps(clean_refs),
                    ts,
                ),
            )
            self.db.execute("COMMIT")
            return {
                "handoff_id": hid,
                "from_agent": src,
                "to_agent": dst,
                "task_id": tid,
                "summary": clean_summary,
                "next_action": clean_next,
                "blockers": clean_blockers,
                "evidence_refs": clean_refs,
                "status": "open",
                "timestamp": ts,
            }
        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def list_handoffs(self, *, to_agent: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if to_agent is not None:
            clauses.append("to_agent = ?")
            params.append(to_agent.lower())
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.execute(
            f"SELECT * FROM handoffs{where} ORDER BY timestamp DESC, handoff_id ASC",
            params,
        ).fetchall()
        return [
            {
                "handoff_id": r["handoff_id"],
                "from_agent": r["from_agent"],
                "to_agent": r["to_agent"],
                "task_id": r["task_id"],
                "summary": r["summary"],
                "next_action": r["next_action"],
                "blockers": json.loads(r["blockers_json"]),
                "evidence_refs": json.loads(r["evidence_refs_json"]),
                "status": r["status"],
                "timestamp": r["timestamp"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Canonical State Export
    # ------------------------------------------------------------------

    def export_state_snapshot(self, *, now: str | None = None) -> dict[str, Any]:
        """Export a deterministic canonical state snapshot readable by any agent."""
        as_of = _canonical_iso(now or _utc_now_iso())
        status_counts: dict[str, int] = {}
        for row in self.db.execute(
            "SELECT verification_status, COUNT(*) AS cnt FROM knowledge_records GROUP BY verification_status"
        ).fetchall():
            status_counts[row["verification_status"]] = row["cnt"]

        active_tasks = [
            self._row_to_task(r)
            for r in self.db.execute(
                "SELECT * FROM tasks WHERE status = 'claimed' ORDER BY task_id ASC"
            ).fetchall()
        ]
        open_contradictions = self.list_contradictions(status="open")
        open_handoffs = self.list_handoffs(status="open")
        reeval = self.due_for_reevaluation(now=as_of)

        return {
            "as_of": as_of,
            "fts5_enabled": self._fts_enabled,
            "record_counts_by_status": status_counts,
            "open_contradictions_count": len(open_contradictions),
            "open_contradictions": open_contradictions,
            "active_tasks": active_tasks,
            "open_handoffs": open_handoffs,
            "due_for_reevaluation": reeval,
        }
