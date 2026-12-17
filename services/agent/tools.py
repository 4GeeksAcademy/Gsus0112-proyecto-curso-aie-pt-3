"""Tools de solo lectura con contrato tipado y timeout explícito (`services/agent/tools.py`).

Parte 2 de 2 — Herramientas fuera del RAG (TrackFlow):
1. `lookup_incident_tickets`: consulta en vivo `GET /api/incidents` o `GET /api/incidents/{id}`
   (gestor de incidencias). Nunca crea, modifica ni elimina tickets.
2. `lookup_inventory_stock`: consulta en vivo `GET /inventory/products` (gestor de inventario por
   almacén LA / ZGZ). Totalmente separada de la tool de tickets (responsabilidad única).

Ambas tools aplican timeout numérico explícito (`TOOL_TIMEOUT_SECONDS = 4.0`) y capturan errores
de red/timeout/404 devolviendo un resultado tipado con `found=False` y `error=...` para que el
grafo LangGraph enrute hacia `tool_fallback` sin inventar estados ni colgarse.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
import httpx
from pydantic import BaseModel, ConfigDict, Field

REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env", override=False)

TOOL_TIMEOUT_SECONDS: float = 4.0
DEFAULT_INTERNAL_API_URL = "http://127.0.0.1:8000"


# ---------------------------------------------------------------------------
# Contratos tipados de entrada/salida — Tool de Tickets / Incidencias
# ---------------------------------------------------------------------------


class IncidentLookupInput(BaseModel):
    """Parámetros de consulta de solo lectura al gestor de incidencias."""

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


class IncidentTicketRecord(BaseModel):
    """Mismos campos públicos que expone `/api/incidents` y `/api/incidents/{id}`."""

    id: int
    title: str
    description: str
    category: str
    status: str
    origin: str
    branch: str
    created_at: str
    updated_at: str | None = None


class IncidentLookupOutput(BaseModel):
    """Salida tipada de `lookup_incident_tickets` (incluye motivo explícito en fallos)."""

    found: bool
    source: Literal["incident_api"] = "incident_api"
    tickets: list[IncidentTicketRecord] = Field(default_factory=list)
    error: str | None = None
    error_kind: Literal["none", "not_found", "timeout", "service_unavailable"] = "none"


# ---------------------------------------------------------------------------
# Contratos tipados de entrada/salida — Tool de Inventario
# ---------------------------------------------------------------------------


class InventoryLookupInput(BaseModel):
    """Parámetros de consulta de solo lectura al gestor de inventario."""

    model_config = ConfigDict(extra="forbid")

    product_query: str | None = None
    warehouse: Literal["LA", "ZGZ"] | None = None


class InventoryProductRecord(BaseModel):
    """Mismos campos públicos que expone `GET /inventory/products` (`SKUListItem`)."""

    id: int
    name: str
    sku: str
    client_name: str
    category: str
    warehouse: str
    current_stock: int


class InventoryLookupOutput(BaseModel):
    """Salida tipada de `lookup_inventory_stock`."""

    found: bool
    source: Literal["inventory_api"] = "inventory_api"
    products: list[InventoryProductRecord] = Field(default_factory=list)
    error: str | None = None
    error_kind: Literal["none", "not_found", "timeout", "service_unavailable"] = "none"


# ---------------------------------------------------------------------------
# Helpers de transporte HTTP (timeout numérico y credenciales desde env)
# ---------------------------------------------------------------------------


def resolve_internal_api_base_url() -> str:
    return (
        os.getenv("TRACKFLOW_INTERNAL_API_URL")
        or os.getenv("INTERNAL_API_BASE_URL")
        or DEFAULT_INTERNAL_API_URL
    ).strip().rstrip("/")


def _build_optional_auth_headers() -> dict[str, str]:
    """Lee token opcional desde variables de entorno (nunca hardcodeado)."""
    token = (os.getenv("TRACKFLOW_SERVICE_TOKEN") or "").strip()
    if token:
        return {"Authorization": f"Bearer {token}"}
    return {}


def _ensure_local_no_proxy() -> None:
    for env_key in ("NO_PROXY", "no_proxy"):
        existing = [h.strip() for h in os.getenv(env_key, "").split(",") if h.strip()]
        for host in ("localhost", "127.0.0.1", "api"):
            if host not in existing:
                existing.append(host)
        os.environ[env_key] = ",".join(existing)


def _execute_get(
    path: str,
    *,
    params: dict[str, Any] | None = None,
    timeout_seconds: float = TOOL_TIMEOUT_SECONDS,
    http_client: httpx.Client | None = None,
    base_url: str | None = None,
) -> httpx.Response:
    _ensure_local_no_proxy()
    headers = _build_optional_auth_headers()
    if http_client is not None:
        return http_client.get(
            path,
            params=params,
            headers=headers,
            timeout=timeout_seconds,
        )
    target_base = (base_url or resolve_internal_api_base_url()).rstrip("/")
    with httpx.Client(base_url=target_base, timeout=timeout_seconds) as client:
        return client.get(path, params=params, headers=headers, timeout=timeout_seconds)


# ---------------------------------------------------------------------------
# Tool 1 (obligatoria): Consulta de solo lectura de tickets / incidencias
# ---------------------------------------------------------------------------


def lookup_incident_tickets(
    payload: IncidentLookupInput,
    *,
    timeout_seconds: float = TOOL_TIMEOUT_SECONDS,
    http_client: httpx.Client | None = None,
    base_url: str | None = None,
) -> IncidentLookupOutput:
    """Consulta únicamente por `GET` el gestor real de incidencias (`/api/incidents`)."""
    try:
        if payload.ticket_id is not None:
            response = _execute_get(
                f"/api/incidents/{payload.ticket_id}",
                timeout_seconds=timeout_seconds,
                http_client=http_client,
                base_url=base_url,
            )
            if response.status_code == 404:
                return IncidentLookupOutput(
                    found=False,
                    tickets=[],
                    error=f"El ticket #{payload.ticket_id} no existe en el gestor de incidencias.",
                    error_kind="not_found",
                )
            response.raise_for_status()
            item = IncidentTicketRecord(**response.json())
            return IncidentLookupOutput(found=True, tickets=[item])

        query_params: dict[str, str] = {}
        if payload.status:
            query_params["status"] = payload.status
        if payload.origin:
            query_params["origin"] = payload.origin
        if payload.branch:
            query_params["branch"] = payload.branch
        if payload.category:
            query_params["category"] = payload.category

        response = _execute_get(
            "/api/incidents",
            params=query_params or None,
            timeout_seconds=timeout_seconds,
            http_client=http_client,
            base_url=base_url,
        )
        response.raise_for_status()
        records = [IncidentTicketRecord(**row) for row in response.json()]
        if not records:
            return IncidentLookupOutput(
                found=False,
                tickets=[],
                error="No se encontraron tickets que coincidan con los filtros solicitados.",
                error_kind="not_found",
            )
        return IncidentLookupOutput(found=True, tickets=records)

    except httpx.TimeoutException:
        return IncidentLookupOutput(
            found=False,
            tickets=[],
            error=f"Tiempo de espera agotado ({timeout_seconds:.1f}s) consultando el gestor de incidencias.",
            error_kind="timeout",
        )
    except (httpx.HTTPError, OSError, ValueError) as exc:
        return IncidentLookupOutput(
            found=False,
            tickets=[],
            error=f"El gestor de incidencias no respondió correctamente: {exc}",
            error_kind="service_unavailable",
        )


# ---------------------------------------------------------------------------
# Tool 2 (extra): Consulta de solo lectura de inventario por producto/almacén
# ---------------------------------------------------------------------------


def lookup_inventory_stock(
    payload: InventoryLookupInput,
    *,
    timeout_seconds: float = TOOL_TIMEOUT_SECONDS,
    http_client: httpx.Client | None = None,
    base_url: str | None = None,
) -> InventoryLookupOutput:
    """Consulta únicamente por `GET /inventory/products` el stock real de TrackFlow."""
    try:
        query_params: dict[str, str] = {}
        if payload.warehouse:
            query_params["warehouse"] = payload.warehouse

        response = _execute_get(
            "/inventory/products",
            params=query_params or None,
            timeout_seconds=timeout_seconds,
            http_client=http_client,
            base_url=base_url,
        )
        response.raise_for_status()
        all_products = [InventoryProductRecord(**row) for row in response.json()]

        filtered = all_products
        if payload.product_query and payload.product_query.strip():
            needle = payload.product_query.strip().lower()
            filtered = [
                p
                for p in all_products
                if needle in p.name.lower()
                or needle in p.sku.lower()
                or needle in p.client_name.lower()
                or needle in p.category.lower()
            ]

        if not filtered:
            return InventoryLookupOutput(
                found=False,
                products=[],
                error="No se encontraron productos en inventario con ese criterio.",
                error_kind="not_found",
            )
        return InventoryLookupOutput(found=True, products=filtered)

    except httpx.TimeoutException:
        return InventoryLookupOutput(
            found=False,
            products=[],
            error=f"Tiempo de espera agotado ({timeout_seconds:.1f}s) consultando el gestor de inventario.",
            error_kind="timeout",
        )
    except (httpx.HTTPError, OSError, ValueError) as exc:
        return InventoryLookupOutput(
            found=False,
            products=[],
            error=f"El gestor de inventario no respondió correctamente: {exc}",
            error_kind="service_unavailable",
        )
