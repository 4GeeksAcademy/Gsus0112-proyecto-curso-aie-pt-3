"""Cliente HTTP hacia los servicios reales de TrackFlow (`mcps/trackflow_mcp/backend_client.py`).

Reglas estrictas:
- Consume únicamente los endpoints reales del monorepo:
  - Incidents Manager: `GET /api/incidents`, `GET /api/incidents/{id}`, `POST /api/incidents`,
    y exclusivamente `PATCH /api/incidents/{id}/status` para cambios de estado de ciclo de vida.
  - Inventario (solo lectura): `GET /inventory/products` (nunca rutas de escritura POST/PUT/DELETE).
- Aplica timeout numérico explícito (`BACKEND_TIMEOUT_SECONDS = 4.0`) y mapea errores HTTP/red a
  códigos diferenciados (`TrackFlowMCPError`).
"""

from __future__ import annotations

from contextvars import ContextVar
import os
from typing import Any, Callable

import httpx

from .errors import MCPErrorCode, TrackFlowMCPError

BACKEND_TIMEOUT_SECONDS: float = 4.0
DEFAULT_BACKEND_BASE_URL = "http://127.0.0.1:8000"

AsyncClientFactory = Callable[[], httpx.AsyncClient]

_BACKEND_CLIENT_FACTORY_VAR: ContextVar[AsyncClientFactory | None] = ContextVar(
    "trackflow_mcp_backend_client_factory",
    default=None,
)


def set_backend_client_factory(factory: AsyncClientFactory | None) -> Any:
    """Inyecta una fábrica de `httpx.AsyncClient` en contexto (útil para ASGI en pruebas)."""
    return _BACKEND_CLIENT_FACTORY_VAR.set(factory)


def reset_backend_client_factory(token: Any) -> None:
    """Restaura el `ContextVar` de fábrica de cliente HTTP."""
    _BACKEND_CLIENT_FACTORY_VAR.reset(token)


def resolve_backend_base_url() -> str:
    return (
        os.getenv("TRACKFLOW_INTERNAL_API_URL")
        or os.getenv("INTERNAL_API_BASE_URL")
        or DEFAULT_BACKEND_BASE_URL
    ).strip().rstrip("/")


def _ensure_local_no_proxy() -> None:
    for env_key in ("NO_PROXY", "no_proxy"):
        existing = [h.strip() for h in os.getenv(env_key, "").split(",") if h.strip()]
        for host in ("localhost", "127.0.0.1", "api"):
            if host not in existing:
                existing.append(host)
        os.environ[env_key] = ",".join(existing)


async def _request_backend(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout_seconds: float = BACKEND_TIMEOUT_SECONDS,
) -> httpx.Response:
    _ensure_local_no_proxy()
    headers: dict[str, str] = {}
    service_token = (os.getenv("TRACKFLOW_SERVICE_TOKEN") or "").strip()
    if service_token:
        headers["Authorization"] = f"Bearer {service_token}"

    factory = _BACKEND_CLIENT_FACTORY_VAR.get()
    try:
        if factory is not None:
            async with factory() as client:
                response = await client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=timeout_seconds,
                )
        else:
            async with httpx.AsyncClient(
                base_url=resolve_backend_base_url(),
                timeout=timeout_seconds,
            ) as client:
                response = await client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=timeout_seconds,
                )
    except httpx.TimeoutException as exc:
        raise TrackFlowMCPError(
            MCPErrorCode.UPSTREAM_TIMEOUT,
            f"El servicio backend TrackFlow agotó el timeout ({timeout_seconds:.1f}s) en {method} {path}.",
            http_status=504,
            details={"method": method, "path": path, "timeout_seconds": timeout_seconds},
        ) from exc
    except httpx.HTTPError as exc:
        raise TrackFlowMCPError(
            MCPErrorCode.UPSTREAM_UNAVAILABLE,
            f"No fue posible comunicarse con el backend TrackFlow ({method} {path}): {exc}",
            http_status=503,
            details={"method": method, "path": path},
        ) from exc

    if response.status_code == 404:
        detail_msg = _extract_error_detail(response) or f"Recurso no encontrado en {path}."
        raise TrackFlowMCPError(
            MCPErrorCode.RESOURCE_NOT_FOUND,
            detail_msg,
            http_status=404,
            details={"method": method, "path": path},
        )

    if response.status_code in (400, 422):
        detail_msg = _extract_error_detail(response) or f"Error de validación en {method} {path}."
        raise TrackFlowMCPError(
            MCPErrorCode.VALIDATION_ERROR,
            detail_msg,
            http_status=422,
            details={"method": method, "path": path, "status_code": response.status_code},
        )

    if response.status_code >= 500:
        detail_msg = _extract_error_detail(response) or f"Error interno del backend ({response.status_code})."
        raise TrackFlowMCPError(
            MCPErrorCode.UPSTREAM_UNAVAILABLE,
            detail_msg,
            http_status=503,
            details={"method": method, "path": path, "status_code": response.status_code},
        )

    return response


def _extract_error_detail(response: httpx.Response) -> str | None:
    try:
        data = response.json()
        if isinstance(data, dict):
            return str(data.get("message") or data.get("detail") or data.get("error") or "") or None
    except ValueError:
        pass
    text = response.text.strip()
    return text or None


async def fetch_incidents(
    *,
    ticket_id: int | None = None,
    status: str | None = None,
    origin: str | None = None,
    branch: str | None = None,
    category: str | None = None,
) -> list[dict[str, Any]]:
    """Consulta `GET /api/incidents/{id}` o `GET /api/incidents` con filtros reales."""
    if ticket_id is not None:
        resp = await _request_backend("GET", f"/api/incidents/{ticket_id}")
        return [resp.json()]

    params: dict[str, str] = {}
    if status:
        params["status"] = status
    if origin:
        params["origin"] = origin
    if branch:
        params["branch"] = branch
    if category:
        params["category"] = category

    resp = await _request_backend("GET", "/api/incidents", params=params or None)
    data = resp.json()
    return list(data) if isinstance(data, list) else []


async def create_incident_record(
    *,
    title: str,
    description: str,
    category: str,
    origin: str,
    branch: str,
) -> dict[str, Any]:
    """Crea una nueva incidencia vía `POST /api/incidents`."""
    resp = await _request_backend(
        "POST",
        "/api/incidents",
        json_body={
            "title": title,
            "description": description,
            "category": category,
            "origin": origin,
            "branch": branch,
        },
    )
    return dict(resp.json())


async def transition_incident_status(
    *,
    ticket_id: int,
    status: str,
) -> dict[str, Any]:
    """Actualiza el estado exclusivamente vía el endpoint de ciclo de vida `PATCH /api/incidents/{id}/status`."""
    resp = await _request_backend(
        "PATCH",
        f"/api/incidents/{ticket_id}/status",
        json_body={"status": status},
    )
    return dict(resp.json())


async def fetch_inventory_products(
    *,
    warehouse: str | None = None,
    product_query: str | None = None,
) -> list[dict[str, Any]]:
    """Consulta únicamente por `GET /inventory/products` el catálogo y stock real."""
    params: dict[str, str] = {}
    if warehouse:
        params["warehouse"] = warehouse

    resp = await _request_backend("GET", "/inventory/products", params=params or None)
    rows = resp.json()
    products: list[dict[str, Any]] = list(rows) if isinstance(rows, list) else []

    if product_query and product_query.strip():
        needle = product_query.strip().lower()
        products = [
            item
            for item in products
            if needle in str(item.get("name", "")).lower()
            or needle in str(item.get("sku", "")).lower()
            or needle in str(item.get("client_name", "")).lower()
            or needle in str(item.get("category", "")).lower()
        ]
    return products
