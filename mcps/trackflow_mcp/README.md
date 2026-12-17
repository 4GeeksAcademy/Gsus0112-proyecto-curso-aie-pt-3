# TrackFlow Operations MCP Server (`mcps/trackflow_mcp/`)

Servidor **Model Context Protocol (MCP)** independiente y protegido con **OAuth 2.1 / OIDC mediante `mcpauth`**, construido sobre **FastMCP (`streamable-http`)** y conectado en tiempo real al backend de TrackFlow (`services/api/`).

---

## 1. Decisiones de Diseño

### Transporte elegido: Streamable HTTP (`stateless_http=True` en `/mcp`)
- **Por qué Streamable HTTP y no `stdio`**:
  - `stdio` ata el servidor MCP a un único subproceso local y no admite encabezados HTTP `Authorization: Bearer <JWT>`.
  - **Streamable HTTP** expone un servicio independiente por red accesible simultáneamente por el agente LangGraph, otros equipos, partners externos y herramientas como **MCP Playground** (mediante puerto reenviado público en GitHub Codespaces).
  - Permite servir en paralelo el descubrimiento OAuth RFC 8414 (`/.well-known/oauth-authorization-server`), Protected Resource Metadata RFC 9728 (`/.well-known/oauth-protected-resource`) y el endpoint `/mcp` protegido por Bearer JWT.

### Seguridad y Mínimo Privilegio con `mcpauth` (sin auth integrada de FastMCP)
1. Toda la autenticación usa `mcpauth.MCPAuth` + `bearer_auth_middleware` (validación de JWT RS256/OIDC, `iss`, `aud`, expiración y scopes).
2. Un cliente sin token válido o sin ningún scope TrackFlow recibe **`401 Unauthorized`** o **`403 Forbidden`** antes de llegar al servidor FastMCP: **no puede listar (`tools/list`) ni ejecutar (`tools/call`) herramientas**.
3. Scopes de mínimo privilegio por herramienta:
   - `incidents:read` → `query_incident_tickets` (`GET /api/incidents`, `GET /api/incidents/{id}`).
   - `incidents:write` → `create_incident_ticket` (`POST /api/incidents`) y `update_incident_ticket_status` (exclusivamente `PATCH /api/incidents/{id}/status`).
   - `inventory:read` → `query_inventory_products` (`GET /inventory/products`, **solo lectura**).

### Diseño Solo Lectura en Inventario (`READ_ONLY_POLICY_VIOLATION`)
No basta con omitir un endpoint de escritura: `query_inventory_products` valida explícitamente el parámetro `operation` (`"read" | "create" | "update" | "delete" | "write"`). Cualquier intento distinto de `"read"` es rechazado activamente con código **`READ_ONLY_POLICY_VIOLATION` (`403`)** y registrado en auditoría.

---

## 2. Catálogo de Tools (Discovery MCP)

| Tool | Scope requerido | Backend real | Política |
| :--- | :--- | :--- | :--- |
| `query_incident_tickets` | `incidents:read` | `GET /api/incidents`, `GET /api/incidents/{id}` | Solo lectura |
| `create_incident_ticket` | `incidents:write` | `POST /api/incidents` | Inicia en `open` |
| `update_incident_ticket_status` | `incidents:write` | `PATCH /api/incidents/{id}/status` | Respeta máquina de estados |
| `query_inventory_products` | `inventory:read` | `GET /inventory/products` | Rechaza escrituras (`READ_ONLY_POLICY_VIOLATION`) |

---

## 3. Códigos de Error y Salida Esperados

| Código | Equivalente HTTP | Cuándo ocurre |
| :--- | :---: | :--- |
| `AUTH_REQUIRED` / `missing_auth_header` | `401` | Falta header `Authorization: Bearer <token>` |
| `INVALID_TOKEN` / `invalid_issuer` / `invalid_audience` | `401` | JWT expirado, firma inválida, issuer o audience incorrectos |
| `INSUFFICIENT_SCOPE` / `missing_required_scopes` | `403` | Token válido sin el scope requerido por la tool |
| `READ_ONLY_POLICY_VIOLATION` | `403` | Intento de escritura (`create`/`update`/`delete`/`write`) sobre inventario |
| `VALIDATION_ERROR` | `422` | Enums inválidos, descripción < 15 caracteres o transición de estado ilegal |
| `RESOURCE_NOT_FOUND` | `404` | El `ticket_id` solicitado no existe |
| `UPSTREAM_TIMEOUT` | `504` | Timeout numérico (`4.0s`) llamando al backend TrackFlow |
| `UPSTREAM_UNAVAILABLE` | `503` | Error 5xx o caída de conectividad contra el backend TrackFlow |

---

## 4. Arranque y Validación en MCP Playground (Codespaces)

1. Levantar la API principal de TrackFlow (`puerto 8000`) y el servidor MCP (`puerto 8001`):
   ```bash
   .venv/bin/python -m uvicorn services.api.main:app --host 0.0.0.0 --port 8000
   .venv/bin/python -m mcps.trackflow_mcp.server
   ```
2. En **GitHub Codespaces**, abrir la pestaña **Ports**, configurar el puerto **`8001`** como **Public** y copiar la URL pública reenviada (ej. `https://<codespace>-8001.app.github.dev/mcp`).
3. En **MCP Playground**, conectar usando esa **URL pública reenviada** + token OAuth válido emitido por tu proveedor OIDC (o vía `issue_oauth_access_token` en entorno dev) en el header `Authorization: Bearer <token>` — `localhost` no funciona desde Playground remoto.
