"""Auditoría estructurada de invocaciones de tools MCP (`mcps/trackflow_mcp/audit.py`)."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger("trackflow.mcp.audit")

_RECENT_AUDIT_EVENTS: deque[dict[str, Any]] = deque(maxlen=500)


def log_tool_invocation(
    *,
    tool: str,
    operation: str,
    client_id: str | None,
    subject: str | None,
    scopes: list[str],
    outcome: str,
    duration_ms: float,
    error_code: str | None = None,
    details: dict[str, Any] | None = None,
    audit_file: Path | None = None,
) -> dict[str, Any]:
    """Registra cliente, tool, scopes y resultado en logging estructurado y buffer consultable."""
    entry: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "tool": tool,
        "operation": operation,
        "client_id": client_id or subject or "anonymous",
        "subject": subject or "anonymous",
        "scopes": list(scopes),
        "outcome": outcome,
        "error_code": error_code,
        "duration_ms": round(duration_ms, 2),
        "details": details or {},
    }
    _RECENT_AUDIT_EVENTS.append(entry)

    logger.info(
        "mcp_tool_audit client=%s subject=%s tool=%s operation=%s outcome=%s error_code=%s duration_ms=%.2f",
        entry["client_id"],
        entry["subject"],
        tool,
        operation,
        outcome,
        error_code or "none",
        entry["duration_ms"],
    )

    if audit_file is not None:
        audit_file.parent.mkdir(parents=True, exist_ok=True)
        with audit_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    return entry


def get_recent_audit_events(limit: int = 100) -> list[dict[str, Any]]:
    """Devuelve los últimos registros de auditoría de invocaciones MCP."""
    if limit <= 0:
        return []
    return list(_RECENT_AUDIT_EVENTS)[-limit:]


def clear_audit_events() -> None:
    """Limpia el buffer en memoria (útil en fixtures aisladas de pruebas)."""
    _RECENT_AUDIT_EVENTS.clear()
