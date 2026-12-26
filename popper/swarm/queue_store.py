"""Hash-chained rebuildable SQLite debate queue for M10 5-role research swarm.

Completely decoupled from `research.sqlite` and holdouts; supports `?mode=ro`
read-only inspection and cryptographic tamper detection via `verify_chain()`.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from ..core import ProtocolError, canonical, digest
from ..eventlog import GENESIS_HASH
from .protocol import AdjudicationDecision, SWARM_SCHEMA_VERSION, SwarmEnvelope

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS debate_entries (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_kind TEXT NOT NULL,
    entry_id TEXT NOT NULL UNIQUE,
    round_idx INTEGER NOT NULL,
    role TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    prev_sha256 TEXT NOT NULL,
    entry_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_debate_round ON debate_entries(round_idx, entry_kind);
CREATE INDEX IF NOT EXISTS idx_debate_role ON debate_entries(role);
"""


def _compute_entry_sha256(
    *,
    entry_kind: str,
    entry_id: str,
    round_idx: int,
    role: str,
    payload_json: str,
    prev_sha256: str,
) -> str:
    return digest({
        "entry_kind": entry_kind,
        "entry_id": entry_id,
        "round_idx": round_idx,
        "role": role,
        "payload_json": payload_json,
        "prev_sha256": prev_sha256,
    })


class SwarmDebateStore:
    """Append-only hash-chained SQLite sidecar for 5-role swarm debate transcripts."""

    def __init__(self, db_path: str | Path, *, readonly: bool = False) -> None:
        self.db_path = Path(db_path).resolve()
        self.readonly = bool(readonly)
        if self.readonly:
            if not self.db_path.is_file():
                raise ProtocolError(f"Swarm debate store does not exist: {self.db_path.name}")
            uri = self.db_path.as_uri() + "?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        if not self.readonly:
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                ("schema_version", SWARM_SCHEMA_VERSION),
            )
            self._conn.commit()

    def close(self) -> None:
        if getattr(self, "_conn", None) is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "SwarmDebateStore":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _require_writable(self) -> None:
        if self.readonly:
            raise ProtocolError("Read-only SwarmDebateStore cannot be modified")

    def clear(self) -> None:
        self._require_writable()
        with self._conn:
            self._conn.execute("DELETE FROM debate_entries")

    def _chain_head(self) -> str:
        row = self._conn.execute(
            "SELECT entry_sha256 FROM debate_entries ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        return row["entry_sha256"] if row is not None else GENESIS_HASH

    def _append(
        self,
        *,
        entry_kind: str,
        entry_id: str,
        round_idx: int,
        role: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        self._require_writable()
        payload_json = canonical(payload)
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._conn:
            prev_sha = self._chain_head()
            entry_sha = _compute_entry_sha256(
                entry_kind=entry_kind,
                entry_id=entry_id,
                round_idx=round_idx,
                role=role,
                payload_json=payload_json,
                prev_sha256=prev_sha,
            )
            cur = self._conn.execute(
                """
                INSERT INTO debate_entries(
                    entry_kind, entry_id, round_idx, role,
                    payload_json, prev_sha256, entry_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_kind,
                    entry_id,
                    round_idx,
                    role,
                    payload_json,
                    prev_sha,
                    entry_sha,
                    created_at,
                ),
            )
            seq = cur.lastrowid
        return {
            "seq": seq,
            "entry_kind": entry_kind,
            "entry_id": entry_id,
            "round_idx": round_idx,
            "role": role,
            "payload": payload,
            "prev_sha256": prev_sha,
            "entry_sha256": entry_sha,
            "created_at": created_at,
        }

    def append_envelope(self, envelope: SwarmEnvelope | dict[str, Any]) -> dict[str, Any]:
        payload = envelope.to_dict() if hasattr(envelope, "to_dict") else dict(envelope)
        entry_id = str(payload.get("envelope_id") or "").strip()
        role = str(payload.get("role") or "").strip()
        round_idx = payload.get("round_idx")
        if not entry_id or not role or type(round_idx) is not int or round_idx < 1:
            raise ProtocolError("Swarm envelope requires envelope_id, role, and round_idx >= 1")
        return self._append(
            entry_kind="envelope",
            entry_id=entry_id,
            round_idx=round_idx,
            role=role,
            payload=payload,
        )

    def append_decision(self, decision: AdjudicationDecision | dict[str, Any]) -> dict[str, Any]:
        payload = decision.to_dict() if hasattr(decision, "to_dict") else dict(decision)
        entry_id = str(payload.get("decision_id") or "").strip()
        round_idx = payload.get("round_idx")
        if not entry_id or type(round_idx) is not int or round_idx < 1:
            raise ProtocolError("AdjudicationDecision requires decision_id and round_idx >= 1")
        return self._append(
            entry_kind="decision",
            entry_id=entry_id,
            round_idx=round_idx,
            role="adjudicator",
            payload=payload,
        )

    def verify_chain(self) -> dict[str, Any]:
        """Verify cryptographic hash-chain continuity across every debate entry."""
        rows = self._conn.execute(
            "SELECT * FROM debate_entries ORDER BY seq ASC"
        ).fetchall()
        expected_prev = GENESIS_HASH
        for idx, row in enumerate(rows, start=1):
            if row["prev_sha256"] != expected_prev:
                return {
                    "ok": False,
                    "count": len(rows),
                    "reason": f"Chain discontinuity at seq={row['seq']} (entry #{idx})",
                }
            recomputed = _compute_entry_sha256(
                entry_kind=row["entry_kind"],
                entry_id=row["entry_id"],
                round_idx=row["round_idx"],
                role=row["role"],
                payload_json=row["payload_json"],
                prev_sha256=row["prev_sha256"],
            )
            if recomputed != row["entry_sha256"]:
                return {
                    "ok": False,
                    "count": len(rows),
                    "reason": f"Hash mismatch (tampered payload) at seq={row['seq']} ({row['entry_id']})",
                }
            expected_prev = row["entry_sha256"]
        return {"ok": True, "count": len(rows), "reason": None}

    @staticmethod
    def _decode_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "seq": row["seq"],
            "entry_kind": row["entry_kind"],
            "entry_id": row["entry_id"],
            "round_idx": row["round_idx"],
            "role": row["role"],
            "payload": json.loads(row["payload_json"]),
            "prev_sha256": row["prev_sha256"],
            "entry_sha256": row["entry_sha256"],
            "created_at": row["created_at"],
        }

    def list_envelopes(
        self,
        *,
        round_idx: int | None = None,
        role: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["entry_kind = 'envelope'"]
        params: list[Any] = []
        if round_idx is not None:
            clauses.append("round_idx = ?")
            params.append(round_idx)
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        where = " WHERE " + " AND ".join(clauses)
        rows = self._conn.execute(
            f"SELECT * FROM debate_entries{where} ORDER BY seq ASC", params
        ).fetchall()
        return [self._decode_row(r) for r in rows]

    def list_decisions(self, *, round_idx: int | None = None) -> list[dict[str, Any]]:
        clauses = ["entry_kind = 'decision'"]
        params: list[Any] = []
        if round_idx is not None:
            clauses.append("round_idx = ?")
            params.append(round_idx)
        where = " WHERE " + " AND ".join(clauses)
        rows = self._conn.execute(
            f"SELECT * FROM debate_entries{where} ORDER BY seq ASC", params
        ).fetchall()
        return [self._decode_row(r) for r in rows]

    def summary(self) -> dict[str, Any]:
        chain = self.verify_chain()
        envelopes = self.list_envelopes()
        decisions = self.list_decisions()
        by_role: dict[str, int] = {}
        for item in envelopes:
            r = item["role"]
            by_role[r] = by_role.get(r, 0) + 1
        rounds = sorted({item["round_idx"] for item in envelopes} | {d["round_idx"] for d in decisions})
        latest_decision = decisions[-1]["payload"] if decisions else None
        return {
            "schema_version": SWARM_SCHEMA_VERSION,
            "chain_ok": chain["ok"],
            "chain_reason": chain["reason"],
            "total_entries": chain["count"],
            "envelope_count": len(envelopes),
            "decision_count": len(decisions),
            "envelopes_by_role": dict(sorted(by_role.items())),
            "rounds": rounds,
            "latest_decision": latest_decision,
            "authority_boundary": "single_scientific_authority",
            "confirmation_unlocked": False,
        }


__all__ = ["SwarmDebateStore"]
