"""Contratos tipados de entrada/salida para herramientas del agente (`services/agent/tools.py`).

AVISO DE DEPRECACIÓN (Migración a MCP Server con OAuth):
Las llamadas HTTP directas hacia `/api/incidents` y `/inventory/products` desde el agente han
sido **deprecadas y deshabilitadas**. Toda interacción operativa del agente LangGraph pasa
exclusivamente como cliente por el servidor MCP OAuth (`mcps/trackflow_mcp/server.py`) vía
`services/agent/mcp_client.py` (`langchain-mcp-adapters`).
"""

from __future__ import annotations

from typing import Literal
import warnings

from pydantic import BaseModel, ConfigDict, Field

TOOL_TIMEOUT_SECONDS: float = 4.0


class IncidentLookupInput(BaseModel):
    """Parámetros tipados de consulta o transición al Incidents Manager vía MCP."""

    model_config = ConfigDict(extra="forbid")

    ticket_id: int | None = Field(default=None, ge=1)
    status: Literal["open", "in_progress", "resolved", "discarded"] | None = None
    origin: Literal["customer", "branch", "internal"] | None = None
    branch: Literal[
        "central",
        "la_warehouse",
        "la_office",
        "zaragoza_warehouse",
        "zaragoza_office",
    ] | None = None
    category: str | None = None


class InventoryLookupInput(BaseModel):
    """Parámetros tipados de consulta solo lectura de inventario vía MCP."""

    model_config = ConfigDict(extra="forbid")

    product_query: str | None = None
    warehouse: Literal["LA", "ZGZ"] | None = None
    operation: Literal["read", "create", "update", "delete", "write"] = "read"


def lookup_incident_tickets(*_args: object, **_kwargs: object) -> object:
    """DEPRECADA: ya no existe acceso HTTP directo al Incidents Manager desde el agente."""
    warnings.warn(
        "lookup_incident_tickets está deprecada y deshabilitada; usa services.agent.mcp_client.",
        DeprecationWarning,
        stacklevel=2,
    )
    raise RuntimeError(
        "El acceso HTTP directo al Incidents Manager fue eliminado. "
        "Usa `services.agent.mcp_client.invoke_mcp_incident_tool` contra el servidor MCP OAuth."
    )


def lookup_inventory_stock(*_args: object, **_kwargs: object) -> object:
    """DEPRECADA: usa `services.agent.mcp_client.invoke_mcp_inventory_tool` contra el servidor MCP."""
    warnings.warn(
        "lookup_inventory_stock está deprecada y deshabilitada; usa services.agent.mcp_client.",
        DeprecationWarning,
        stacklevel=2,
    )
    raise RuntimeError(
        "El acceso HTTP directo a Inventario fue eliminado. "
        "Usa `services.agent.mcp_client.invoke_mcp_inventory_tool` contra el servidor MCP OAuth."
    )
