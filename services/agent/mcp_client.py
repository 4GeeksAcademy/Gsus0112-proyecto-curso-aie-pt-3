"""Cliente MCP del agente LangGraph usando `langchain-mcp-adapters` (`services/agent/mcp_client.py`).

Reemplaza por completo las llamadas HTTP directas hacia `/api/incidents` y `/inventory/products`
por invocaciones autenticadas con OAuth 2.1 (JWT Bearer) contra el servidor MCP TrackFlow
(`mcps/trackflow_mcp/server.py`) utilizando `MultiServerMCPClient`.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
from typing import Any, Callable

import httpx
from langchain_core.tools import ToolException
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.sessions import McpHttpClientFactory, StreamableHttpConnection

from mcps.trackflow_mcp.auth import (
    ALL_SUPPORTED_SCOPES,
    build_oauth_context,
    issue_oauth_access_token,
)

MCP_CLIENT_TIMEOUT_SECONDS: float = 4.0
DEFAULT_MCP_SERVER_URL = "http://127.0.0.1:8001/mcp"


def resolve_mcp_server_url(explicit_url: str | None = None) -> str:
    return (
        explicit_url
        or os.getenv("TRACKFLOW_MCP_URL")
        or os.getenv("MCP_SERVER_URL")
        or DEFAULT_MCP_SERVER_URL
    ).strip()


def resolve_mcp_bearer_token(
    explicit_token: str | None = None,
    *,
    scopes: list[str] | None = None,
) -> str | None:
    """Obtiene el token OAuth Bearer desde parámetro, entorno o firma RS256 local dev."""
    candidate = (explicit_token or os.getenv("MCP_OAUTH_ACCESS_TOKEN") or "").strip()
    if candidate:
        return candidate

    # En desarrollo local/interno sin proveedor externo configurado, emite un JWT RS256 válido
    oauth_ctx = build_oauth_context()
    if oauth_ctx.local_keys is not None:
        return issue_oauth_access_token(
            oauth_ctx,
            subject="agent:trackflow-support",
            client_id="trackflow-langgraph-agent",
            scopes=scopes or list(ALL_SUPPORTED_SCOPES),
        )
    return None


def _ensure_local_no_proxy() -> None:
    for env_key in ("NO_PROXY", "no_proxy"):
        existing = [h.strip() for h in os.getenv(env_key, "").split(",") if h.strip()]
        for host in ("localhost", "127.0.0.1"):
            if host not in existing:
                existing.append(host)
        os.environ[env_key] = ",".join(existing)


def _extract_json_from_tool_result(raw_result: Any) -> dict[str, Any]:
    """Normaliza la respuesta devuelta por `StructuredTool.ainvoke` de `langchain-mcp-adapters`."""
    if isinstance(raw_result, dict):
        return raw_result

    text_chunks: list[str] = []
    if isinstance(raw_result, str):
        text_chunks.append(raw_result)
    elif isinstance(raw_result, list):
        for item in raw_result:
            if isinstance(item, dict) and item.get("type") == "text":
                text_chunks.append(str(item.get("text", "")))
            elif isinstance(item, str):
                text_chunks.append(item)

    joined = "\n".join(c for c in text_chunks if c).strip()
    if not joined:
        return {"ok": False, "error": "Respuesta vacía del servidor MCP."}
    try:
        parsed = json.loads(joined)
        if isinstance(parsed, dict):
            return parsed
        return {"ok": True, "data": parsed}
    except json.JSONDecodeError:
        return {"ok": False, "error": joined}


def _classify_exception(exc: BaseException) -> tuple[str, str]:
    """Desempaqueta `ExceptionGroup` (AnyIO/MCP) y clasifica el fallo."""
    queue: list[BaseException] = [exc]
    flat: list[BaseException] = []
    while queue:
        cur = queue.pop(0)
        sub = getattr(cur, "exceptions", None)
        if sub:
            queue.extend(sub)
        else:
            flat.append(cur)

    for item in flat:
        if isinstance(item, ToolException):
            parsed = _extract_json_from_tool_result(str(item))
            code = str(parsed.get("error_code", "")).upper()
            msg = str(parsed.get("message") or parsed.get("error") or str(item))
            mapping = {
                "RESOURCE_NOT_FOUND": "not_found",
                "UPSTREAM_TIMEOUT": "timeout",
                "INSUFFICIENT_SCOPE": "insufficient_scope",
                "AUTH_REQUIRED": "auth_required",
                "INVALID_TOKEN": "auth_required",
                "READ_ONLY_POLICY_VIOLATION": "read_only_violation",
                "VALIDATION_ERROR": "validation_error",
            }
            return mapping.get(code, "service_unavailable"), msg

        if isinstance(item, httpx.HTTPStatusError):
            status_code = item.response.status_code
            if status_code == 401:
                return "auth_required", f"MCP Server rechazó autenticación OAuth (401): {item}"
            if status_code == 403:
                return "insufficient_scope", f"MCP Server rechazó autorización OAuth (403): {item}"
            return "service_unavailable", f"MCP Server respondió HTTP {status_code}: {item}"

        if isinstance(item, httpx.TimeoutException):
            return (
                "timeout",
                f"Tiempo de espera agotado ({MCP_CLIENT_TIMEOUT_SECONDS:.1f}s) conectando con el servidor MCP.",
            )

    summary = "; ".join(str(x) for x in flat) or str(exc)
    lowered = summary.lower()
    if "401" in lowered or "unauthorized" in lowered or "missing_auth_header" in lowered:
        return "auth_required", f"Error de autenticación OAuth contra servidor MCP: {summary}"
    if "403" in lowered or "forbidden" in lowered or "missing_required_scopes" in lowered:
        return "insufficient_scope", f"Permisos OAuth insuficientes en servidor MCP: {summary}"
    if "timed out" in lowered or "timeout" in lowered:
        return (
            "timeout",
            f"Tiempo de espera agotado ({MCP_CLIENT_TIMEOUT_SECONDS:.1f}s) en servidor MCP.",
        )
    return "service_unavailable", f"El servidor MCP no respondió correctamente: {summary}"


async def _call_mcp_tool_async(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    mcp_url: str | None = None,
    access_token: str | None = None,
    httpx_client_factory: McpHttpClientFactory | None = None,
    timeout_seconds: float = MCP_CLIENT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    _ensure_local_no_proxy()
    target_url = resolve_mcp_server_url(mcp_url)
    token = resolve_mcp_bearer_token(access_token)
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    conn: StreamableHttpConnection = {
        "transport": "streamable_http",
        "url": target_url,
        "headers": headers,
        "timeout": timedelta(seconds=timeout_seconds),
        "sse_read_timeout": timedelta(seconds=max(timeout_seconds, 10.0)),
    }
    if httpx_client_factory is not None:
        conn["httpx_client_factory"] = httpx_client_factory

    client = MultiServerMCPClient(
        connections={"trackflow": conn},
        tool_name_prefix=False,
    )

    try:
        tools = await client.get_tools(server_name="trackflow")
        tool_map = {t.name: t for t in tools}
        if tool_name not in tool_map:
            return {
                "found": False,
                "mcp_tool": tool_name,
                "error_kind": "service_unavailable",
                "error": f"La tool '{tool_name}' no fue expuesta en el discovery del servidor MCP.",
                "payload": {},
            }

        raw = await tool_map[tool_name].ainvoke(arguments)
        parsed = _extract_json_from_tool_result(raw)
        if parsed.get("ok") is False or parsed.get("error_code"):
            err_code = str(parsed.get("error_code", "")).upper()
            mapping = {
                "RESOURCE_NOT_FOUND": "not_found",
                "UPSTREAM_TIMEOUT": "timeout",
                "INSUFFICIENT_SCOPE": "insufficient_scope",
                "AUTH_REQUIRED": "auth_required",
                "INVALID_TOKEN": "auth_required",
                "READ_ONLY_POLICY_VIOLATION": "read_only_violation",
                "VALIDATION_ERROR": "validation_error",
            }
            return {
                "found": False,
                "mcp_tool": tool_name,
                "error_kind": mapping.get(err_code, "service_unavailable"),
                "error": str(parsed.get("message") or parsed.get("error") or "Error MCP"),
                "payload": parsed,
            }

        return {
            "found": True,
            "mcp_tool": tool_name,
            "error_kind": "none",
            "error": None,
            "payload": parsed,
        }
    except BaseException as exc:
        err_kind, err_msg = _classify_exception(exc)
        return {
            "found": False,
            "mcp_tool": tool_name,
            "error_kind": err_kind,
            "error": err_msg,
            "payload": {},
        }


def _run_async(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def invoke_mcp_incident_tool(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    mcp_url: str | None = None,
    access_token: str | None = None,
    httpx_client_factory: McpHttpClientFactory | None = None,
    timeout_seconds: float = MCP_CLIENT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Ejecuta una tool de incidencias contra el servidor MCP OAuth vía `langchain-mcp-adapters`."""
    res = _run_async(
        _call_mcp_tool_async(
            tool_name=tool_name,
            arguments=arguments,
            mcp_url=mcp_url,
            access_token=access_token,
            httpx_client_factory=httpx_client_factory,
            timeout_seconds=timeout_seconds,
        )
    )
    payload = res.get("payload") or {}
    if res["found"]:
        if tool_name == "query_incident_tickets":
            tickets = payload.get("tickets") or []
            if not tickets:
                return {
                    "found": False,
                    "source": "mcp_incidents",
                    "mcp_tool": tool_name,
                    "tickets": [],
                    "error": "No se encontraron tickets que coincidan con los filtros solicitados.",
                    "error_kind": "not_found",
                }
            return {
                "found": True,
                "source": "mcp_incidents",
                "mcp_tool": tool_name,
                "tickets": tickets,
                "error": None,
                "error_kind": "none",
            }
        ticket = payload.get("ticket")
        return {
            "found": bool(ticket),
            "source": "mcp_incidents",
            "mcp_tool": tool_name,
            "tickets": [ticket] if ticket else [],
            "error": None,
            "error_kind": "none",
        }

    return {
        "found": False,
        "source": "mcp_incidents",
        "mcp_tool": tool_name,
        "tickets": [],
        "error": res["error"],
        "error_kind": res["error_kind"],
    }


def invoke_mcp_inventory_tool(
    *,
    arguments: dict[str, Any],
    mcp_url: str | None = None,
    access_token: str | None = None,
    httpx_client_factory: McpHttpClientFactory | None = None,
    timeout_seconds: float = MCP_CLIENT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Ejecuta `query_inventory_products` contra el servidor MCP OAuth vía `langchain-mcp-adapters`."""
    res = _run_async(
        _call_mcp_tool_async(
            tool_name="query_inventory_products",
            arguments=arguments,
            mcp_url=mcp_url,
            access_token=access_token,
            httpx_client_factory=httpx_client_factory,
            timeout_seconds=timeout_seconds,
        )
    )
    payload = res.get("payload") or {}
    if res["found"]:
        products = payload.get("products") or []
        if not products:
            return {
                "found": False,
                "source": "mcp_inventory",
                "mcp_tool": "query_inventory_products",
                "products": [],
                "error": "No se encontraron productos en inventario con ese criterio.",
                "error_kind": "not_found",
            }
        return {
            "found": True,
            "source": "mcp_inventory",
            "mcp_tool": "query_inventory_products",
            "products": products,
            "error": None,
            "error_kind": "none",
        }

    return {
        "found": False,
        "source": "mcp_inventory",
        "mcp_tool": "query_inventory_products",
        "products": [],
        "error": res["error"],
        "error_kind": res["error_kind"],
    }
