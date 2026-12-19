"""Almacén persistente de memoria episódica/operativa para el agente TrackFlow (`services/agent/memory_store.py`).

Decisiones arquitectónicas (Hito — Memoria y Auto-mejora de Agentes, Parte 1):
- **Separación estricta respecto al RAG (`*_knowledge`)**: este almacén vive en una base SQLite
  relacional/KV independiente (`AGENT_MEMORY_DB_PATH`, por defecto `services/api/agent_memory.db`).
  Nunca escribe ni modifica colecciones `*_knowledge` de Qdrant (que permanecen estrictamente de solo lectura).
- **Consolidación por clave estructurada (`carrier + país`, `región de incidente + país`, `cliente B2B`)**:
  en lugar de acumular decenas de fragmentos sueltos por ticket o turno, cada hecho aprobado se consolida
  en `agent_memories` mediante `memory_key`, actualizando su contenido y acumulando `confirmations_count`.
- **Propuesta única pendiente y log auditable obligatorio**:
  - `pending_memory_proposals` restringe a **1 propuesta pendiente activa** por `thread_id`.
  - `memory_audit_log` registra toda propuesta y decisión (`proposed`, `approved`, `edited_and_approved`,
    `rejected`, `discarded_ambiguous`, `discarded_expired`, `blocked_guardrail`) con quién y cuándo.
- **Limpieza y expiración automática (`consolidate_and_cleanup`)**:
  aplica TTL por categoría (`14 días` para contextos temporales como huelgas, `180 días` para reglas de
  carrier y preferencias B2B) y acota capacidad máxima (`MAX_ACTIVE_MEMORIES = 100`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any
import uuid

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MEMORY_DB_PATH = REPO_ROOT / "services" / "api" / "agent_memory.db"

MAX_ACTIVE_MEMORIES = 100
PENDING_PROPOSAL_TTL_HOURS = 24
CATEGORY_TTL_DAYS: dict[str, int] = {
    "recurring_incident_context": 14,
    "carrier_rule": 180,
    "b2b_report_preference": 180,
}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def resolve_memory_db_path(explicit_path: Path | str | None = None) -> Path:
    if explicit_path is not None:
        return Path(explicit_path)
    env_path = (os.getenv("AGENT_MEMORY_DB_PATH") or "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_MEMORY_DB_PATH


class MemoryStore:
    """Interfaz explícita de lectura, propuestas pendientes, consolidación y auditoría de memoria."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        max_active_memories: int = MAX_ACTIVE_MEMORIES,
    ) -> None:
        self._explicit_path = Path(db_path) if db_path is not None else None
        self.max_active_memories = max_active_memories
        self.init_schema()

    @property
    def db_path(self) -> Path:
        return resolve_memory_db_path(self._explicit_path)

    def _connect(self) -> sqlite3.Connection:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS agent_memories (
                    memory_key TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    carrier TEXT,
                    country TEXT,
                    entity TEXT,
                    content TEXT NOT NULL,
                    confirmations_count INTEGER NOT NULL DEFAULT 1,
                    last_confirmed_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_memory_proposals (
                    thread_id TEXT PRIMARY KEY,
                    proposal_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    memory_key TEXT NOT NULL,
                    carrier TEXT,
                    country TEXT,
                    entity TEXT,
                    proposed_content TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    originating_message TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memory_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    proposal_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    originating_message TEXT NOT NULL,
                    proposed_content TEXT NOT NULL,
                    final_content TEXT,
                    memory_key TEXT NOT NULL,
                    category TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    user_reply TEXT,
                    rationale TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def _record_audit(
        self,
        conn: sqlite3.Connection,
        *,
        proposal_id: str,
        thread_id: str,
        actor: str,
        originating_message: str,
        proposed_content: str,
        final_content: str | None,
        memory_key: str,
        category: str,
        decision: str,
        user_reply: str | None = None,
        rationale: str | None = None,
        timestamp: datetime | None = None,
    ) -> int:
        ts = _iso(timestamp or _now_utc())
        cursor = conn.execute(
            """
            INSERT INTO memory_audit_log (
                proposal_id, thread_id, actor, originating_message, proposed_content,
                final_content, memory_key, category, decision, user_reply, rationale, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                proposal_id,
                thread_id,
                actor,
                originating_message,
                proposed_content,
                final_content,
                memory_key,
                category,
                decision,
                user_reply,
                rationale,
                ts,
            ),
        )
        return int(cursor.lastrowid)

    def consolidate_and_cleanup(
        self,
        *,
        now: datetime | None = None,
        max_entries: int | None = None,
    ) -> dict[str, int]:
        """Elimina memorias y propuestas expiradas y acota el tamaño máximo por relevancia."""
        ref_now = now or _now_utc()
        now_iso = _iso(ref_now)
        cap = max_entries if max_entries is not None else self.max_active_memories

        with self._connect() as conn:
            # 1. Expirar propuestas pendientes vencidas dejando rastro auditable
            expired_props = conn.execute(
                "SELECT * FROM pending_memory_proposals WHERE expires_at <= ?",
                (now_iso,),
            ).fetchall()
            for row in expired_props:
                self._record_audit(
                    conn,
                    proposal_id=row["proposal_id"],
                    thread_id=row["thread_id"],
                    actor="system:ttl_cleanup",
                    originating_message=row["originating_message"],
                    proposed_content=row["proposed_content"],
                    final_content=None,
                    memory_key=row["memory_key"],
                    category=row["category"],
                    decision="discarded_expired",
                    user_reply=None,
                    rationale="Propuesta pendiente expirada sin confirmación explícita del usuario.",
                    timestamp=ref_now,
                )
            conn.execute(
                "DELETE FROM pending_memory_proposals WHERE expires_at <= ?",
                (now_iso,),
            )

            # 2. Expirar memorias consolidadas vencidas
            cur_exp = conn.execute(
                "DELETE FROM agent_memories WHERE expires_at <= ?",
                (now_iso,),
            )
            expired_memories_removed = cur_exp.rowcount or 0

            # 3. Aplicar tope máximo de entradas eliminando las menos confirmadas/antiguas
            total = conn.execute("SELECT COUNT(*) FROM agent_memories").fetchone()[0]
            evicted_for_cap = 0
            if total > cap:
                excess = total - cap
                conn.execute(
                    """
                    DELETE FROM agent_memories
                    WHERE memory_key IN (
                        SELECT memory_key FROM agent_memories
                        ORDER BY confirmations_count ASC, updated_at ASC
                        LIMIT ?
                    )
                    """,
                    (excess,),
                )
                evicted_for_cap = excess

            conn.commit()

        return {
            "expired_proposals_discarded": len(expired_props),
            "expired_memories_removed": expired_memories_removed,
            "evicted_for_capacity": evicted_for_cap,
        }

    def get_pending_proposal(
        self,
        thread_id: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Devuelve la única propuesta pendiente activa para `thread_id`, si existe y no expiró."""
        self.consolidate_and_cleanup(now=now)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_memory_proposals WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def create_pending_proposal(
        self,
        *,
        thread_id: str,
        category: str,
        memory_key: str,
        proposed_content: str,
        rationale: str,
        originating_message: str,
        carrier: str | None = None,
        country: str | None = None,
        entity: str | None = None,
        actor: str = "agent:trackflow-cx",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Registra una única propuesta pendiente por `thread_id` (sin escribir aún en memoria persistente)."""
        ref_now = now or _now_utc()
        self.consolidate_and_cleanup(now=ref_now)
        proposal_id = f"prop-{uuid.uuid4().hex[:12]}"
        expires_at = _iso(ref_now + timedelta(hours=PENDING_PROPOSAL_TTL_HOURS))

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT proposal_id FROM pending_memory_proposals WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            if existing is not None:
                raise RuntimeError(
                    f"Ya existe una propuesta pendiente sin resolver para thread_id='{thread_id}'."
                )

            conn.execute(
                """
                INSERT INTO pending_memory_proposals (
                    thread_id, proposal_id, category, memory_key, carrier, country, entity,
                    proposed_content, rationale, originating_message, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    proposal_id,
                    category,
                    memory_key,
                    carrier,
                    country,
                    entity,
                    proposed_content,
                    rationale,
                    originating_message,
                    _iso(ref_now),
                    expires_at,
                ),
            )
            self._record_audit(
                conn,
                proposal_id=proposal_id,
                thread_id=thread_id,
                actor=actor,
                originating_message=originating_message,
                proposed_content=proposed_content,
                final_content=None,
                memory_key=memory_key,
                category=category,
                decision="proposed",
                rationale=rationale,
                timestamp=ref_now,
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM pending_memory_proposals WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            return dict(row)

    def resolve_pending_proposal(
        self,
        *,
        thread_id: str,
        decision: str,
        user_reply: str,
        final_content: str | None = None,
        actor: str = "user:cx-operator",
        rationale: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Resuelve la propuesta pendiente, registra auditoría y consolida solo si fue aprobada."""
        ref_now = now or _now_utc()
        now_iso = _iso(ref_now)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_memory_proposals WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"No hay propuesta pendiente para thread_id='{thread_id}'.")

            proposal = dict(row)
            conn.execute(
                "DELETE FROM pending_memory_proposals WHERE thread_id = ?",
                (thread_id,),
            )

            persisted = False
            resolved_text: str | None = None
            if decision in ("approved", "edited_and_approved"):
                resolved_text = (final_content or proposal["proposed_content"]).strip()
                ttl_days = CATEGORY_TTL_DAYS.get(proposal["category"], 90)
                expires_at = _iso(ref_now + timedelta(days=ttl_days))

                existing_mem = conn.execute(
                    "SELECT * FROM agent_memories WHERE memory_key = ?",
                    (proposal["memory_key"],),
                ).fetchone()
                if existing_mem is not None:
                    # Consolidación: actualiza hecho sobre la misma clave (carrier+país / cliente / incidente)
                    conn.execute(
                        """
                        UPDATE agent_memories
                        SET content = ?,
                            confirmations_count = confirmations_count + 1,
                            last_confirmed_by = ?,
                            updated_at = ?,
                            expires_at = ?
                        WHERE memory_key = ?
                        """,
                        (
                            resolved_text,
                            actor,
                            now_iso,
                            expires_at,
                            proposal["memory_key"],
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO agent_memories (
                            memory_key, category, carrier, country, entity, content,
                            confirmations_count, last_confirmed_by, created_at, updated_at, expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                        """,
                        (
                            proposal["memory_key"],
                            proposal["category"],
                            proposal["carrier"],
                            proposal["country"],
                            proposal["entity"],
                            resolved_text,
                            actor,
                            now_iso,
                            now_iso,
                            expires_at,
                        ),
                    )
                persisted = True

            audit_id = self._record_audit(
                conn,
                proposal_id=proposal["proposal_id"],
                thread_id=thread_id,
                actor=actor,
                originating_message=proposal["originating_message"],
                proposed_content=proposal["proposed_content"],
                final_content=resolved_text,
                memory_key=proposal["memory_key"],
                category=proposal["category"],
                decision=decision,
                user_reply=user_reply,
                rationale=rationale,
                timestamp=ref_now,
            )
            conn.commit()

        if persisted:
            self.consolidate_and_cleanup(now=ref_now)

        return {
            "proposal_id": proposal["proposal_id"],
            "thread_id": thread_id,
            "memory_key": proposal["memory_key"],
            "category": proposal["category"],
            "decision": decision,
            "persisted": persisted,
            "final_content": resolved_text,
            "audit_id": audit_id,
        }

    def record_blocked_candidate(
        self,
        *,
        thread_id: str,
        originating_message: str,
        attempted_content: str,
        reason: str,
        actor: str = "guardrail:trackflow-policy",
    ) -> int:
        """Deja rastro auditable de un intento rechazado por política/anti-envenenamiento."""
        with self._connect() as conn:
            audit_id = self._record_audit(
                conn,
                proposal_id=f"blk-{uuid.uuid4().hex[:10]}",
                thread_id=thread_id,
                actor=actor,
                originating_message=originating_message,
                proposed_content=attempted_content,
                final_content=None,
                memory_key="blocked:policy_violation",
                category="blocked",
                decision="blocked_guardrail",
                user_reply=originating_message,
                rationale=reason,
            )
            conn.commit()
            return audit_id

    def read_relevant_memories(
        self,
        query: str,
        *,
        limit: int = 5,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Lee memorias vigentes ordenadas por relevancia léxica/entidad sobre `query`."""
        self.consolidate_and_cleanup(now=now)
        with self._connect() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM agent_memories ORDER BY updated_at DESC"
                ).fetchall()
            ]
        if not rows:
            return []

        q_lower = query.lower()
        q_tokens = {
            tok.strip("¿?.,:;¡!\"'()")
            for tok in q_lower.split()
            if len(tok.strip("¿?.,:;¡!\"'()")) >= 3
        }
        # Alias geográficos TrackFlow
        if "zaragoza" in q_lower or "españa" in q_lower or "aragón" in q_lower or "aragon" in q_lower:
            q_tokens.update({"es", "zaragoza", "aragon"})
        if "los angeles" in q_lower or "los ángeles" in q_lower or "california" in q_lower or "portuaria" in q_lower:
            q_tokens.update({"us", "los_angeles", "angeles"})
        if "cosméticos" in q_lower or "cosmeticos" in q_lower:
            q_tokens.update({"cosmetics", "cosmeticos"})

        scored: list[tuple[int, dict[str, Any]]] = []
        for row in rows:
            haystack = " ".join(
                str(row.get(k) or "")
                for k in ("memory_key", "category", "carrier", "country", "entity", "content")
            ).lower()
            score = 0
            for tok in q_tokens:
                if tok in haystack:
                    score += 2
            if row.get("carrier") and str(row["carrier"]).lower() in q_lower:
                score += 4
            if row.get("entity") and str(row["entity"]).lower() in q_lower:
                score += 3
            if score > 0:
                scored.append((score, row))

        scored.sort(key=lambda pair: (pair[0], pair[1]["confirmations_count"], pair[1]["updated_at"]), reverse=True)
        return [pair[1] for pair in scored[:limit]]

    def list_memories(self) -> list[dict[str, Any]]:
        self.consolidate_and_cleanup()
        with self._connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM agent_memories ORDER BY updated_at DESC"
                ).fetchall()
            ]

    def list_audit_events(self, *, thread_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if thread_id:
                rows = conn.execute(
                    "SELECT * FROM memory_audit_log WHERE thread_id = ? ORDER BY id ASC LIMIT ?",
                    (thread_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memory_audit_log ORDER BY id ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
