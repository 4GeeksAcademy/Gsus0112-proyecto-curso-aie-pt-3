"""Pruebas integrales del servidor MCP TrackFlow protegido con OAuth vía `mcpauth`.

Verifica cada criterio de evaluación contra el backend real de TrackFlow (`/api/incidents`,
`PATCH /api/incidents/{id}/status`, `/inventory/products`) sobre SQLite temporal en `tmp_path`:
1. Metadata discovery OAuth (`/.well-known/oauth-authorization-server` y
   `/.well-known/oauth-protected-resource`) y JWKS público.
2. Bloqueo estricto de clientes sin token (401), token inválido (401) o sin scopes (403) tanto
   para `tools/list` como para `tools/call`.
3. Discovery MCP estándar (`tools/list`) con nombres, descripciones (`--help`-equivalente) y
   esquemas tipados autoexplicativos.
4. Mínimo privilegio por scope (`incidents:read`, `incidents:write`, `inventory:read`).
5. Ciclo de vida completo de incidencias vía `POST /api/incidents`, `GET /api/incidents` y
   exclusivamente `PATCH /api/incidents/{id}/status` (con rechazo controlado de transición ilegal).
6. Inventario estrictamente de solo lectura: consultas funcionan con `inventory:read` y cualquier
   intento de escritura falla explícitamente con `READ_ONLY_POLICY_VIOLATION`.
7. Trazabilidad en logs de auditoría por invocación (cliente, tool y resultado).
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Iterator

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
import pytest
from sqlmodel import Session, SQLModel, create_engine

from mcps.trackflow_mcp.audit import clear_audit_events, get_recent_audit_events
from mcps.trackflow_mcp.auth import (
    SCOPE_INCIDENTS_READ,
    SCOPE_INCIDENTS_WRITE,
    SCOPE_INVENTORY_READ,
    build_oauth_context,
    issue_oauth_access_token,
)
from mcps.trackflow_mcp.backend_client import (
    reset_backend_client_factory,
    set_backend_client_factory,
)
from mcps.trackflow_mcp.server import create_mcp_asgi_app
from services.api.database import create_incident, get_db, init_db
from services.api.main import app as api_app
from services.api.models import SKU, StockEntry, StockExit


class _RecordingBackendAsyncClient(httpx.AsyncClient):
    """Cliente ASGI asíncrono hacia `services/api/main.py` que registra método y ruta reales."""

    def __init__(self, asgi_app: Any, method_log: list[tuple[str, str]], **kwargs: Any) -> None:
        super().__init__(transport=httpx.ASGITransport(app=asgi_app), **kwargs)
        self._method_log = method_log

    async def request(self, method: str, url: Any, **kwargs: Any) -> httpx.Response:
        self._method_log.append((method.upper(), str(url)))
        return await super().request(method, url, **kwargs)


class _LifespanASGITransportClient(httpx.AsyncClient):
    """`httpx.AsyncClient` ASGI que inicia/cierra el lifespan de Starlette+FastMCP en tests."""

    def __init__(self, asgi_app: Any, **kwargs: Any) -> None:
        super().__init__(transport=httpx.ASGITransport(app=asgi_app), **kwargs)
        self._asgi_app = asgi_app
        self._lifespan_cm: Any = None

    async def __aenter__(self) -> "_LifespanASGITransportClient":
        self._lifespan_cm = self._asgi_app.router.lifespan_context(self._asgi_app)
        await self._lifespan_cm.__aenter__()
        await super().__aenter__()
        return self

    async def __aexit__(self, *args: Any) -> None:
        try:
            await super().__aexit__(*args)
        finally:
            if self._lifespan_cm is not None:
                await self._lifespan_cm.__aexit__(*args)


@pytest.fixture()
def mcp_test_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, Any]]:
    """Prepara backend real aislado + OAuth `mcpauth` con claves efímeras."""
    clear_audit_events()
    monkeypatch.setitem(os.environ, "INCIDENTS_DB_PATH", str(tmp_path / "incidents.db"))
    init_db()
    t1 = create_incident(
        {
            "title": "Paquete retenido en aduana Zaragoza",
            "description": "Expedición retenida por revisión documental en Zaragoza.",
            "category": "carrier_issue",
            "origin": "branch",
            "branch": "zaragoza_warehouse",
        }
    )

    inv_engine = create_engine(
        f"sqlite:///{tmp_path / 'inventory.db'}",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(inv_engine)
    with Session(inv_engine) as session:
        sku_box = SKU(
            name="Caja Reforzada 60x40",
            sku="TF-BOX-01",
            client_name="Acme Iberia",
            category="cosmetics",
            warehouse="ZGZ",
        )
        session.add(sku_box)
        session.commit()
        session.refresh(sku_box)
        session.add(
            StockEntry(
                sku_id=sku_box.id,
                quantity=120,
                reference="REC-ZGZ-100",
                warehouse="ZGZ",
                user_uuid="op-zgz-1",
            )
        )
        session.add(
            StockExit(
                sku_id=sku_box.id,
                quantity=35,
                exit_type="dispatch",
                tracking_number="TRK-9901",
                warehouse="ZGZ",
                user_uuid="op-zgz-1",
            )
        )
        session.commit()

    def _override_get_db():
        with Session(inv_engine) as session:
            yield session

    api_app.dependency_overrides[get_db] = _override_get_db
    method_log: list[tuple[str, str]] = []
    token_ctx = set_backend_client_factory(
        lambda: _RecordingBackendAsyncClient(
            api_app,
            method_log,
            base_url="http://api.testserver",
        )
    )
    oauth_ctx = build_oauth_context(ephemeral_keys=True)

    try:
        yield {
            "oauth_ctx": oauth_ctx,
            "method_log": method_log,
            "ticket_1_id": t1.id,
        }
    finally:
        reset_backend_client_factory(token_ctx)
        api_app.dependency_overrides.pop(get_db, None)


def _make_mcp_factory(oauth_ctx: Any):
    def _factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        mcp_app, _ = create_mcp_asgi_app(oauth_ctx=oauth_ctx)
        return _LifespanASGITransportClient(
            mcp_app,
            headers=headers,
            timeout=timeout or httpx.Timeout(10.0),
            auth=auth,
        )

    return _factory


def test_oauth_metadata_and_strict_rejection_without_valid_token(
    mcp_test_env: dict[str, Any],
) -> None:
    """Sin token válido o sin scopes TrackFlow, no es posible listar ni invocar tools."""
    oauth_ctx = mcp_test_env["oauth_ctx"]
    mcp_app, _ = create_mcp_asgi_app(oauth_ctx=oauth_ctx)

    async def _run() -> None:
        async with _LifespanASGITransportClient(mcp_app, base_url="http://mcp.testserver") as client:
            # 1. Metadata OAuth RFC 8414 (mcpauth) y RFC 9728 (Protected Resource) públicas
            as_meta = await client.get("/.well-known/oauth-authorization-server")
            assert as_meta.status_code == 200
            assert as_meta.json()["issuer"] == oauth_ctx.issuer

            prm = await client.get("/.well-known/oauth-protected-resource")
            assert prm.status_code == 200
            prm_body = prm.json()
            assert oauth_ctx.issuer in prm_body["authorization_servers"]
            assert set(prm_body["scopes_supported"]) == {
                SCOPE_INCIDENTS_READ,
                SCOPE_INCIDENTS_WRITE,
                SCOPE_INVENTORY_READ,
            }

            # 2. tools/list SIN Authorization header -> 401 + WWW-Authenticate
            no_auth = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert no_auth.status_code == 401
            assert no_auth.json()["error"] == "missing_auth_header"
            assert "resource_metadata=" in (no_auth.headers.get("www-authenticate") or "")

            # 3. Token manipulado o inválido -> 401 invalid_token
            bad_tok = await client.post(
                "/mcp",
                headers={"Authorization": "Bearer not.a.valid.jwt"},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "query_inventory_products"}},
            )
            assert bad_tok.status_code == 401
            assert bad_tok.json()["error"] == "invalid_token"

            # 4. Token JWT válido con audience incorrecta -> 401 invalid_audience
            wrong_aud = issue_oauth_access_token(
                oauth_ctx,
                subject="ext-user",
                client_id="ext-client",
                scopes=[SCOPE_INCIDENTS_READ],
                audience_override="https://other.service/mcp",
            )
            bad_aud_res = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {wrong_aud}"},
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            )
            assert bad_aud_res.status_code == 401
            assert bad_aud_res.json()["error"] == "invalid_audience"

            # 5. Token válido pero sin ningún scope de TrackFlow -> 403 INSUFFICIENT_SCOPE
            no_scope_tok = issue_oauth_access_token(
                oauth_ctx,
                subject="guest-user",
                client_id="guest-client",
                scopes=["openid", "email"],
            )
            no_scope_res = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {no_scope_tok}"},
                json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
            )
            assert no_scope_res.status_code == 403
            assert no_scope_res.json()["error"] == "INSUFFICIENT_SCOPE"

    asyncio.run(_run())


def test_authenticated_discovery_and_least_privilege_scopes(
    mcp_test_env: dict[str, Any],
) -> None:
    """Verifica discovery estándar (`tools/list`) y mínimo privilegio entre scopes."""
    oauth_ctx = mcp_test_env["oauth_ctx"]
    factory = _make_mcp_factory(oauth_ctx)

    async def _run() -> None:
        # Cliente con SOLO scope `inventory:read`
        inv_only_token = issue_oauth_access_token(
            oauth_ctx,
            subject="svc:warehouse-reader",
            client_id="warehouse-bot",
            scopes=[SCOPE_INVENTORY_READ],
        )
        async with streamablehttp_client(
            "http://mcp.testserver/mcp",
            headers={"Authorization": f"Bearer {inv_only_token}"},
            httpx_client_factory=factory,
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools_resp = await session.list_tools()
                by_name = {t.name: t for t in tools_resp.tools}
                assert set(by_name.keys()) == {
                    "query_incident_tickets",
                    "create_incident_ticket",
                    "update_incident_ticket_status",
                    "query_inventory_products",
                }
                # Verificar que el discovery documenta scopes, enums y restricciones sin leer código
                assert "incidents:read" in (by_name["query_incident_tickets"].description or "")
                assert "PATCH /api/incidents/{id}/status" in (
                    by_name["update_incident_ticket_status"].description or ""
                )
                assert "READ_ONLY_POLICY_VIOLATION" in (
                    by_name["query_inventory_products"].description or ""
                )
                assert "operation" in by_name["query_inventory_products"].inputSchema["properties"]

                # Permitido: leer inventario
                inv_ok = await session.call_tool(
                    "query_inventory_products",
                    {"warehouse": "ZGZ", "product_query": "TF-BOX-01", "operation": "read"},
                )
                assert not inv_ok.isError
                inv_json = json.loads(inv_ok.content[0].text)
                assert inv_json["read_only"] is True
                assert inv_json["products"][0]["current_stock"] == 85

                # Prohibido por mínimo privilegio: consultar o crear tickets con solo `inventory:read`
                inc_denied = await session.call_tool(
                    "query_incident_tickets",
                    {"ticket_id": mcp_test_env["ticket_1_id"]},
                )
                assert inc_denied.isError
                inc_err = json.loads(inc_denied.content[0].text)
                assert inc_err["error_code"] == "INSUFFICIENT_SCOPE"
                assert inc_err["http_status"] == 403

                # Prohibido explícitamente por política solo lectura: intento de escritura en inventario
                inv_write_denied = await session.call_tool(
                    "query_inventory_products",
                    {"warehouse": "ZGZ", "operation": "update"},
                )
                assert inv_write_denied.isError
                write_err = json.loads(inv_write_denied.content[0].text)
                assert write_err["error_code"] == "READ_ONLY_POLICY_VIOLATION"
                assert write_err["http_status"] == 403

    asyncio.run(_run())


def test_incident_lifecycle_patch_status_validation_and_audit_logs(
    mcp_test_env: dict[str, Any],
) -> None:
    """Crea, consulta y transiciona ticket por `PATCH /api/incidents/{id}/status` y audita logs."""
    oauth_ctx = mcp_test_env["oauth_ctx"]
    factory = _make_mcp_factory(oauth_ctx)
    method_log: list[tuple[str, str]] = mcp_test_env["method_log"]

    async def _run() -> None:
        # 1. Cliente con `incidents:read` no puede mutar estado (`INSUFFICIENT_SCOPE`)
        read_only_inc_token = issue_oauth_access_token(
            oauth_ctx,
            subject="ops:viewer",
            client_id="viewer-ui",
            scopes=[SCOPE_INCIDENTS_READ],
        )
        async with streamablehttp_client(
            "http://mcp.testserver/mcp",
            headers={"Authorization": f"Bearer {read_only_inc_token}"},
            httpx_client_factory=factory,
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                create_denied = await session.call_tool(
                    "create_incident_ticket",
                    {
                        "title": "Intento sin scope write",
                        "description": "Este cliente solo tiene permiso de lectura.",
                        "category": "carrier_issue",
                        "origin": "internal",
                        "branch": "central",
                    },
                )
                assert create_denied.isError
                assert json.loads(create_denied.content[0].text)["error_code"] == "INSUFFICIENT_SCOPE"

        # 2. Cliente autorizado con `incidents:read` + `incidents:write` ejecuta ciclo completo
        full_inc_token = issue_oauth_access_token(
            oauth_ctx,
            subject="ops:supervisor",
            client_id="ops-console",
            scopes=[SCOPE_INCIDENTS_READ, SCOPE_INCIDENTS_WRITE],
        )
        async with streamablehttp_client(
            "http://mcp.testserver/mcp",
            headers={"Authorization": f"Bearer {full_inc_token}"},
            httpx_client_factory=factory,
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()

                # Crear ticket
                created_res = await session.call_tool(
                    "create_incident_ticket",
                    {
                        "title": "Rotura de cinta transportadora LA",
                        "description": "La línea principal de despacho en Los Ángeles está detenida.",
                        "category": "delivery_failure",
                        "origin": "branch",
                        "branch": "la_warehouse",
                    },
                )
                assert not created_res.isError
                created_payload = json.loads(created_res.content[0].text)
                new_id = created_payload["ticket"]["id"]
                assert created_payload["ticket"]["status"] == "open"

                # Transicionar estado: open -> in_progress -> resolved vía PATCH /api/incidents/{id}/status
                step1 = await session.call_tool(
                    "update_incident_ticket_status",
                    {"ticket_id": new_id, "status": "in_progress"},
                )
                assert not step1.isError
                assert json.loads(step1.content[0].text)["ticket"]["status"] == "in_progress"

                step2 = await session.call_tool(
                    "update_incident_ticket_status",
                    {"ticket_id": new_id, "status": "resolved"},
                )
                assert not step2.isError
                assert json.loads(step2.content[0].text)["ticket"]["status"] == "resolved"

                # Consultar estado final
                fetched = await session.call_tool(
                    "query_incident_tickets",
                    {"ticket_id": new_id},
                )
                assert not fetched.isError
                assert json.loads(fetched.content[0].text)["tickets"][0]["status"] == "resolved"

                # Transición inválida: resolved -> open debe devolver VALIDATION_ERROR diferenciado
                invalid_trans = await session.call_tool(
                    "update_incident_ticket_status",
                    {"ticket_id": new_id, "status": "open"},
                )
                assert invalid_trans.isError
                trans_err = json.loads(invalid_trans.content[0].text)
                assert trans_err["error_code"] == "VALIDATION_ERROR"
                assert trans_err["http_status"] == 422

                # Ticket inexistente -> RESOURCE_NOT_FOUND diferenciado
                missing_res = await session.call_tool(
                    "query_incident_tickets",
                    {"ticket_id": 99999},
                )
                assert missing_res.isError
                assert json.loads(missing_res.content[0].text)["error_code"] == "RESOURCE_NOT_FOUND"

    asyncio.run(_run())

    # Verificar que TODOS los cambios de estado pasaron estrictamente por PATCH /api/incidents/{id}/status
    patch_calls = [(m, p) for m, p in method_log if m == "PATCH"]
    assert len(patch_calls) >= 3
    assert all(p.startswith("/api/incidents/") and p.endswith("/status") for _, p in patch_calls)

    # Verificar auditoría estructurada (cliente, tool y resultado)
    audit_entries = get_recent_audit_events()
    assert any(
        e["client_id"] == "ops-console"
        and e["tool"] == "update_incident_ticket_status"
        and e["outcome"] == "success"
        for e in audit_entries
    )
    assert any(
        e["client_id"] == "viewer-ui"
        and e["tool"] == "create_incident_ticket"
        and e["error_code"] == "INSUFFICIENT_SCOPE"
        for e in audit_entries
    )
