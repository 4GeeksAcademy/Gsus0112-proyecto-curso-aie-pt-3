"""Servidor MCP oficial de TrackFlow (FastMCP + Streamable HTTP + OAuth 2.1 vía MCP Auth).

Decisiones de diseño implementadas:
- Transporte **Streamable HTTP** (`stateless_http=True` en `/mcp`): permite consumo remoto
  por múltiples clientes (agente LangGraph, MCP Playground desde Codespaces, otros equipos/partners)
  y soporta encabezados `Authorization: Bearer <JWT>` estándar, a diferencia de `stdio` que
  limita el servidor a un subproceso local de un único cliente.
- Autenticación **exclusivamente con `mcpauth`** (sin helpers de auth de FastMCP):
  expone metadata RFC 8414 (`/.well-known/oauth-authorization-server`) y RFC 9728
  (`/.well-known/oauth-protected-resource`), valida Bearer JWT (RS256/OIDC), aud, iss y
  enforza mínimo privilegio por scope (`incidents:read`, `incidents:write`, `inventory:read`).
- La tool de inventario (`query_inventory_products`) es **estrictamente de solo lectura por diseño**:
  rechaza explícitamente cualquier operación distinta de `"read"` con `READ_ONLY_POLICY_VIOLATION`
  y no expone ninguna ruta de mutación.
- Los cambios de estado de tickets pasan exclusivamente por `PATCH /api/incidents/{id}/status`.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from .audit import log_tool_invocation
from .auth import (
    ALL_SUPPORTED_SCOPES,
    SCOPE_INCIDENTS_READ,
    SCOPE_INCIDENTS_WRITE,
    SCOPE_INVENTORY_READ,
    TrackFlowOAuthContext,
    WWWAuthenticateEnricherMiddleware,
    build_oauth_context,
    build_protected_resource_metadata,
    require_tool_scopes,
)
from .backend_client import (
    create_incident_record,
    fetch_incidents,
    fetch_inventory_products,
    transition_incident_status,
)
from .errors import MCPErrorCode, TrackFlowMCPError

logger = logging.getLogger("trackflow.mcp.server")

VALID_INCIDENT_CATEGORIES = Literal[
    "lost_parcel",
    "carrier_issue",
    "delivery_failure",
    "returns_issue",
    "inventory_discrepancy",
]
VALID_INCIDENT_STATUSES = Literal["open", "in_progress", "resolved", "discarded"]
VALID_INCIDENT_ORIGINS = Literal["customer", "branch", "internal"]
VALID_INCIDENT_BRANCHES = Literal[
    "central",
    "la_warehouse",
    "la_office",
    "zaragoza_warehouse",
    "zaragoza_office",
]
VALID_WAREHOUSES = Literal["LA", "ZGZ"]


class IncidentTicketModel(BaseModel):
    """Representación tipada de un ticket del Incidents Manager real de TrackFlow."""

    id: int = Field(description="Identificador numérico único del ticket en TrackFlow.")
    title: str = Field(description="Título breve del incidente (máx. 120 caracteres).")
    description: str = Field(description="Descripción operativa detallada del incidente.")
    category: str = Field(
        description="Categoría TrackFlow: lost_parcel | carrier_issue | delivery_failure | returns_issue | inventory_discrepancy."
    )
    status: str = Field(
        description="Estado de ciclo de vida: open | in_progress | resolved | discarded."
    )
    origin: str = Field(description="Origen del reporte: customer | branch | internal.")
    branch: str = Field(
        description="Sede afectada: central | la_warehouse | la_office | zaragoza_warehouse | zaragoza_office."
    )
    created_at: str = Field(description="Timestamp ISO-8601 UTC de creación.")
    updated_at: str = Field(description="Timestamp ISO-8601 UTC de última actualización.")


class InventoryProductModel(BaseModel):
    """Representación tipada de un producto SKU devuelto por `GET /inventory/products`."""

    id: int = Field(description="ID único del SKU.")
    name: str = Field(description="Nombre comercial del producto.")
    sku: str = Field(description="Código SKU único.")
    client_name: str = Field(description="Marca cliente propietaria del inventario.")
    category: str = Field(description="Categoría logística: fashion | electronics | cosmetics.")
    warehouse: str = Field(description="Almacén de almacenamiento: LA | ZGZ.")
    current_stock: int = Field(description="Stock disponible calculado (entradas - salidas).")


class IncidentQueryResponse(BaseModel):
    """Respuesta de consulta del Incidents Manager."""

    ok: bool = True
    count: int = Field(description="Cantidad de tickets devueltos.")
    tickets: list[IncidentTicketModel]


class IncidentMutationResponse(BaseModel):
    """Respuesta de creación o transición de estado en el Incidents Manager."""

    ok: bool = True
    operation: Literal["created", "status_updated"]
    ticket: IncidentTicketModel


class InventoryQueryResponse(BaseModel):
    """Respuesta estrictamente de solo lectura del catálogo/stock de inventario."""

    ok: bool = True
    read_only: bool = True
    count: int = Field(description="Cantidad de productos coincidentes.")
    products: list[InventoryProductModel]


def build_trackflow_mcp_server(oauth_ctx: TrackFlowOAuthContext) -> FastMCP:
    """Construye la instancia `FastMCP` con tools autodocumentadas y mínimo privilegio."""
    mcp = FastMCP(
        name="TrackFlow Operations MCP Server",
        instructions=(
            "Servidor MCP oficial de TrackFlow protegido con OAuth 2.1 vía mcpauth.\n"
            "Scopes de mínimo privilegio:\n"
            "- `incidents:read`: consultar tickets del Incidents Manager (`query_incident_tickets`).\n"
            "- `incidents:write`: crear tickets (`create_incident_ticket`) o transicionar su estado "
            "exclusivamente vía `PATCH /api/incidents/{id}/status` (`update_incident_ticket_status`).\n"
            "- `inventory:read`: consultar inventario y stock en modo SOLO LECTURA (`query_inventory_products`). "
            "Cualquier intento de creación, actualización o eliminación en inventario es rechazado "
            "explícitamente con error `READ_ONLY_POLICY_VIOLATION`.\n"
            "Códigos de error diferenciados: `AUTH_REQUIRED`, `INVALID_TOKEN`, `INSUFFICIENT_SCOPE`, "
            "`READ_ONLY_POLICY_VIOLATION`, `VALIDATION_ERROR`, `RESOURCE_NOT_FOUND`, "
            "`UPSTREAM_TIMEOUT`, `UPSTREAM_UNAVAILABLE`."
        ),
    )

    @mcp.tool(
        name="query_incident_tickets",
        description=(
            "Consulta tickets y su estado actual en el Incidents Manager real de TrackFlow "
            "(GET /api/incidents o GET /api/incidents/{id}). "
            "Requiere scope OAuth `incidents:read`. Es de solo lectura y no modifica datos. "
            "Permite buscar un `ticket_id` exacto o filtrar por `status`, `origin`, `branch` y `category`. "
            "Errores posibles: INSUFFICIENT_SCOPE (403), RESOURCE_NOT_FOUND (404), "
            "VALIDATION_ERROR (422), UPSTREAM_TIMEOUT (504), UPSTREAM_UNAVAILABLE (503)."
        ),
        annotations=ToolAnnotations(
            title="Consultar tickets de incidencia (Solo lectura)",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    async def query_incident_tickets(
        ticket_id: Annotated[
            int | None,
            Field(
                default=None,
                ge=1,
                description="ID numérico exacto del ticket a consultar. Si se indica, ignora los demás filtros.",
            ),
        ] = None,
        status: Annotated[
            VALID_INCIDENT_STATUSES | None,
            Field(
                default=None,
                description="Filtro por estado: open | in_progress | resolved | discarded.",
            ),
        ] = None,
        origin: Annotated[
            VALID_INCIDENT_ORIGINS | None,
            Field(
                default=None,
                description="Filtro por origen del reporte: customer | branch | internal.",
            ),
        ] = None,
        branch: Annotated[
            VALID_INCIDENT_BRANCHES | None,
            Field(
                default=None,
                description="Filtro por sede: central | la_warehouse | la_office | zaragoza_warehouse | zaragoza_office.",
            ),
        ] = None,
        category: Annotated[
            VALID_INCIDENT_CATEGORIES | None,
            Field(
                default=None,
                description="Filtro por categoría: lost_parcel | carrier_issue | delivery_failure | returns_issue | inventory_discrepancy.",
            ),
        ] = None,
    ) -> IncidentQueryResponse:
        t0 = time.perf_counter()
        auth_info = oauth_ctx.mcp_auth.auth_info
        try:
            auth_info = require_tool_scopes(
                oauth_ctx,
                required_scopes=[SCOPE_INCIDENTS_READ],
                tool_name="query_incident_tickets",
            )
            rows = await fetch_incidents(
                ticket_id=ticket_id,
                status=status,
                origin=origin,
                branch=branch,
                category=category,
            )
            tickets = [IncidentTicketModel(**row) for row in rows]
            log_tool_invocation(
                tool="query_incident_tickets",
                operation="read",
                client_id=auth_info.client_id,
                subject=auth_info.subject,
                scopes=auth_info.scopes,
                outcome="success",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                details={"count": len(tickets), "ticket_id": ticket_id},
            )
            return IncidentQueryResponse(ok=True, count=len(tickets), tickets=tickets)
        except TrackFlowMCPError as err:
            log_tool_invocation(
                tool="query_incident_tickets",
                operation="read",
                client_id=auth_info.client_id if auth_info else None,
                subject=auth_info.subject if auth_info else None,
                scopes=auth_info.scopes if auth_info else [],
                outcome="rejected",
                error_code=err.code.value,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                details={"ticket_id": ticket_id},
            )
            raise ToolError(err.to_json()) from err

    @mcp.tool(
        name="create_incident_ticket",
        description=(
            "Crea un nuevo ticket operativo en el Incidents Manager real de TrackFlow "
            "(POST /api/incidents), iniciándolo automáticamente en estado `open`. "
            "Requiere scope OAuth `incidents:write`. "
            "La descripción debe tener al menos 15 caracteres; las categorías, orígenes y sedes deben "
            "ajustarse a los enums oficiales de TrackFlow. "
            "Errores posibles: INSUFFICIENT_SCOPE (403), VALIDATION_ERROR (422), "
            "UPSTREAM_TIMEOUT (504), UPSTREAM_UNAVAILABLE (503)."
        ),
        annotations=ToolAnnotations(
            title="Crear ticket de incidencia",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    async def create_incident_ticket(
        title: Annotated[
            str,
            Field(min_length=3, max_length=120, description="Título conciso del incidente."),
        ],
        description: Annotated[
            str,
            Field(
                min_length=15,
                description="Descripción detallada (mínimo 15 caracteres requeridos por TrackFlow).",
            ),
        ],
        category: Annotated[
            VALID_INCIDENT_CATEGORIES,
            Field(
                description="Categoría: lost_parcel | carrier_issue | delivery_failure | returns_issue | inventory_discrepancy."
            ),
        ],
        origin: Annotated[
            VALID_INCIDENT_ORIGINS,
            Field(description="Origen del reporte: customer | branch | internal."),
        ],
        branch: Annotated[
            VALID_INCIDENT_BRANCHES,
            Field(
                description="Sede afectada: central | la_warehouse | la_office | zaragoza_warehouse | zaragoza_office."
            ),
        ],
    ) -> IncidentMutationResponse:
        t0 = time.perf_counter()
        auth_info = oauth_ctx.mcp_auth.auth_info
        try:
            auth_info = require_tool_scopes(
                oauth_ctx,
                required_scopes=[SCOPE_INCIDENTS_WRITE],
                tool_name="create_incident_ticket",
            )
            created = await create_incident_record(
                title=title,
                description=description,
                category=category,
                origin=origin,
                branch=branch,
            )
            ticket = IncidentTicketModel(**created)
            log_tool_invocation(
                tool="create_incident_ticket",
                operation="create",
                client_id=auth_info.client_id,
                subject=auth_info.subject,
                scopes=auth_info.scopes,
                outcome="success",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                details={"created_ticket_id": ticket.id},
            )
            return IncidentMutationResponse(
                ok=True,
                operation="created",
                ticket=ticket,
            )
        except TrackFlowMCPError as err:
            log_tool_invocation(
                tool="create_incident_ticket",
                operation="create",
                client_id=auth_info.client_id if auth_info else None,
                subject=auth_info.subject if auth_info else None,
                scopes=auth_info.scopes if auth_info else [],
                outcome="rejected",
                error_code=err.code.value,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                details={"category": category, "branch": branch},
            )
            raise ToolError(err.to_json()) from err

    @mcp.tool(
        name="update_incident_ticket_status",
        description=(
            "Transiciona el estado de ciclo de vida de un ticket existente en el Incidents Manager "
            "exclusivamente mediante el endpoint `PATCH /api/incidents/{id}/status` (nunca PATCH genérico). "
            "Requiere scope OAuth `incidents:write`. Respeta la máquina de estados oficial: "
            "`open` -> `in_progress` | `resolved` | `discarded`; `in_progress` -> `resolved` | `discarded`. "
            "Errores posibles: INSUFFICIENT_SCOPE (403), RESOURCE_NOT_FOUND (404), "
            "VALIDATION_ERROR (422), UPSTREAM_TIMEOUT (504), UPSTREAM_UNAVAILABLE (503)."
        ),
        annotations=ToolAnnotations(
            title="Actualizar estado de ticket (PATCH /status)",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    async def update_incident_ticket_status(
        ticket_id: Annotated[
            int,
            Field(ge=1, description="ID del ticket existente a actualizar."),
        ],
        status: Annotated[
            VALID_INCIDENT_STATUSES,
            Field(description="Nuevo estado de ciclo de vida: open | in_progress | resolved | discarded."),
        ],
    ) -> IncidentMutationResponse:
        t0 = time.perf_counter()
        auth_info = oauth_ctx.mcp_auth.auth_info
        try:
            auth_info = require_tool_scopes(
                oauth_ctx,
                required_scopes=[SCOPE_INCIDENTS_WRITE],
                tool_name="update_incident_ticket_status",
            )
            updated = await transition_incident_status(ticket_id=ticket_id, status=status)
            ticket = IncidentTicketModel(**updated)
            log_tool_invocation(
                tool="update_incident_ticket_status",
                operation="status_update",
                client_id=auth_info.client_id,
                subject=auth_info.subject,
                scopes=auth_info.scopes,
                outcome="success",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                details={"ticket_id": ticket.id, "new_status": ticket.status},
            )
            return IncidentMutationResponse(
                ok=True,
                operation="status_updated",
                ticket=ticket,
            )
        except TrackFlowMCPError as err:
            log_tool_invocation(
                tool="update_incident_ticket_status",
                operation="status_update",
                client_id=auth_info.client_id if auth_info else None,
                subject=auth_info.subject if auth_info else None,
                scopes=auth_info.scopes if auth_info else [],
                outcome="rejected",
                error_code=err.code.value,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                details={"ticket_id": ticket_id, "requested_status": status},
            )
            raise ToolError(err.to_json()) from err

    @mcp.tool(
        name="query_inventory_products",
        description=(
            "Consulta en modo ESTRICTAMENTE DE SOLO LECTURA el catálogo y stock real de productos "
            "de TrackFlow (`GET /inventory/products`, almacenes `LA` y `ZGZ`). "
            "Requiere scope OAuth `inventory:read`. "
            "RESTRICCIÓN DE DISEÑO: únicamente se permite `operation='read'`. Cualquier intento de "
            "escritura (`create`, `update`, `delete`, `write`) sobre el inventario es rechazado "
            "explícitamente con error `READ_ONLY_POLICY_VIOLATION` (HTTP 403 equivalente), incluso si el token "
            "tuviera otros permisos. "
            "Errores posibles: INSUFFICIENT_SCOPE (403), READ_ONLY_POLICY_VIOLATION (403), "
            "UPSTREAM_TIMEOUT (504), UPSTREAM_UNAVAILABLE (503)."
        ),
        annotations=ToolAnnotations(
            title="Consultar stock e inventario (Estrictamente solo lectura)",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    async def query_inventory_products(
        warehouse: Annotated[
            VALID_WAREHOUSES | None,
            Field(default=None, description="Almacén opcional a consultar: LA | ZGZ."),
        ] = None,
        product_query: Annotated[
            str | None,
            Field(
                default=None,
                description="Texto opcional para filtrar por nombre, SKU, cliente o categoría.",
            ),
        ] = None,
        operation: Annotated[
            Literal["read", "create", "update", "delete", "write"],
            Field(
                default="read",
                description=(
                    "Operación solicitada. Únicamente `'read'` está permitida; cualquier operación de "
                    "escritura (`create`, `update`, `delete`, `write`) será rechazada explícitamente."
                ),
            ),
        ] = "read",
    ) -> InventoryQueryResponse:
        t0 = time.perf_counter()
        auth_info = oauth_ctx.mcp_auth.auth_info
        try:
            auth_info = require_tool_scopes(
                oauth_ctx,
                required_scopes=[SCOPE_INVENTORY_READ],
                tool_name="query_inventory_products",
            )
            if operation != "read":
                raise TrackFlowMCPError(
                    MCPErrorCode.READ_ONLY_POLICY_VIOLATION,
                    (
                        f"Operación '{operation}' rechazada: el recurso de inventario en el servidor MCP "
                        "es estrictamente de SOLO LECTURA (únicamente operation='read' con scope 'inventory:read')."
                    ),
                    http_status=403,
                    details={
                        "tool": "query_inventory_products",
                        "attempted_operation": operation,
                        "allowed_operations": ["read"],
                    },
                )

            rows = await fetch_inventory_products(
                warehouse=warehouse,
                product_query=product_query,
            )
            products = [InventoryProductModel(**row) for row in rows]
            log_tool_invocation(
                tool="query_inventory_products",
                operation="read",
                client_id=auth_info.client_id,
                subject=auth_info.subject,
                scopes=auth_info.scopes,
                outcome="success",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                details={"warehouse": warehouse, "product_query": product_query, "count": len(products)},
            )
            return InventoryQueryResponse(
                ok=True,
                read_only=True,
                count=len(products),
                products=products,
            )
        except TrackFlowMCPError as err:
            log_tool_invocation(
                tool="query_inventory_products",
                operation=operation,
                client_id=auth_info.client_id if auth_info else None,
                subject=auth_info.subject if auth_info else None,
                scopes=auth_info.scopes if auth_info else [],
                outcome="rejected",
                error_code=err.code.value,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                details={"attempted_operation": operation, "warehouse": warehouse},
            )
            raise ToolError(err.to_json()) from err

    return mcp


class MinimumScopeGateMiddleware(BaseHTTPMiddleware):
    """Garantiza que ningún token sin al menos un scope TrackFlow acceda a `tools/list` ni `tools/call`."""

    def __init__(self, app: Any, *, oauth_ctx: TrackFlowOAuthContext) -> None:
        super().__init__(app)
        self.oauth_ctx = oauth_ctx

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        auth_info = self.oauth_ctx.mcp_auth.auth_info
        if auth_info is None:
            return JSONResponse(
                status_code=401,
                content={
                    "error": MCPErrorCode.AUTH_REQUIRED.value,
                    "error_description": "Token OAuth ausente o no verificado.",
                },
            )
        if not any(scope in auth_info.scopes for scope in ALL_SUPPORTED_SCOPES):
            return JSONResponse(
                status_code=403,
                content={
                    "error": MCPErrorCode.INSUFFICIENT_SCOPE.value,
                    "error_description": (
                        "El token no contiene ningún scope válido de TrackFlow MCP "
                        f"({list(ALL_SUPPORTED_SCOPES)})."
                    ),
                    "required_any_of": list(ALL_SUPPORTED_SCOPES),
                    "granted_scopes": auth_info.scopes,
                },
            )
        return await call_next(request)


def create_mcp_asgi_app(
    *,
    oauth_ctx: TrackFlowOAuthContext | None = None,
    resource_url: str | None = None,
) -> tuple[Starlette, TrackFlowOAuthContext]:
    """Crea la app ASGI completa con OAuth `mcpauth`, metadata discovery y Streamable HTTP `/mcp`."""
    ctx = oauth_ctx or build_oauth_context()
    mcp_server = build_trackflow_mcp_server(ctx)
    mcp_streamable_app = mcp_server.http_app(
        path="/mcp",
        transport="streamable-http",
        stateless_http=True,
    )

    resolved_resource = (resource_url or ctx.audience).rstrip("/")
    prm_url = f"{resolved_resource}/.well-known/oauth-protected-resource"

    # Cadena de seguridad exclusivamente sobre el mount Streamable HTTP usando mcpauth
    bearer_middleware_cls = ctx.build_bearer_middleware(
        required_scopes=None,
        show_error_details=True,
    )
    protected_mcp_app: Any = MinimumScopeGateMiddleware(mcp_streamable_app, oauth_ctx=ctx)
    protected_mcp_app = bearer_middleware_cls(protected_mcp_app)
    protected_mcp_app = WWWAuthenticateEnricherMiddleware(
        protected_mcp_app,
        protected_resource_metadata_url=prm_url,
    )

    async def protected_resource_metadata_endpoint(request: Request) -> Response:
        if request.method == "OPTIONS":
            resp = Response(status_code=204)
        else:
            req_base = str(request.base_url).rstrip("/")
            target_resource = resource_url or f"{req_base}/mcp"
            resp = JSONResponse(
                build_protected_resource_metadata(ctx, resource_url=target_resource),
                status_code=200,
            )
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "*"
        return resp

    async def jwks_endpoint(request: Request) -> Response:
        return JSONResponse(ctx.jwks_payload, status_code=200)

    async def health_endpoint(request: Request) -> Response:
        return JSONResponse(
            {
                "status": "ok",
                "service": "trackflow-mcp-server",
                "transport": "streamable-http",
                "mcp_endpoint": "/mcp",
                "oauth_provider": "mcpauth",
                "issuer": ctx.issuer,
                "scopes_supported": ctx.scopes_supported,
            },
            status_code=200,
        )

    routes = [
        ctx.mcp_auth.metadata_route(),
        Route(
            "/.well-known/oauth-protected-resource",
            protected_resource_metadata_endpoint,
            methods=["GET", "OPTIONS"],
        ),
        Route(
            "/.well-known/oauth-protected-resource/mcp",
            protected_resource_metadata_endpoint,
            methods=["GET", "OPTIONS"],
        ),
        Route("/.well-known/jwks.json", jwks_endpoint, methods=["GET"]),
        Route("/health", health_endpoint, methods=["GET"]),
        Mount("/", app=protected_mcp_app),
    ]

    app = Starlette(routes=routes, lifespan=mcp_streamable_app.lifespan)
    return app, ctx


def _default_app() -> Starlette:
    app, _ = create_mcp_asgi_app()
    return app


app = _default_app()


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("MCP_HOST", "0.0.0.0")
    port = int(os.getenv("MCP_PORT", "8001"))
    uvicorn.run("mcps.trackflow_mcp.server:app", host=host, port=port, reload=False)
