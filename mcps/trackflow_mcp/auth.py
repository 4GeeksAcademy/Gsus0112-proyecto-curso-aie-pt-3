"""Capa OAuth 2.1 / OIDC con `mcpauth` (MCP Auth SDK) y mínimo privilegio.

Importante:
- NO utiliza helpers integrados de auth de FastMCP; toda la configuración de Resource Server,
  validación de Bearer JWT, scopes mínimos y metadata discovery pasa por `mcpauth.MCPAuth`.
- Soporta proveedor OIDC/OAuth externo por variables de entorno (`MCP_OAUTH_ISSUER`,
  `MCP_OAUTH_WELL_KNOWN_URL`) o un par de claves RSA RS256 local/dev compatible con OIDC/JWKS
  para pruebas e invocación interna del agente LangGraph.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
from jwt import PyJWK
from mcpauth import MCPAuth
from mcpauth.config import (
    AuthServerConfig,
    AuthServerType,
    AuthorizationServerMetadata,
)
from mcpauth.types import AuthInfo
from mcpauth.utils import create_verify_jwt, fetch_server_config
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .errors import MCPErrorCode, TrackFlowMCPError

SCOPE_INCIDENTS_READ = "incidents:read"
SCOPE_INCIDENTS_WRITE = "incidents:write"
SCOPE_INVENTORY_READ = "inventory:read"

ALL_SUPPORTED_SCOPES: tuple[str, ...] = (
    SCOPE_INCIDENTS_READ,
    SCOPE_INCIDENTS_WRITE,
    SCOPE_INVENTORY_READ,
)

DEFAULT_LOCAL_ISSUER = "https://auth.trackflow.local/oidc"
DEFAULT_RESOURCE_AUDIENCE = "https://mcp.trackflow.local/mcp"

_DEFAULT_DEV_KEY_DIR = Path(tempfile.gettempdir()) / "trackflow_mcp_keys"


@dataclass
class LocalOAuthKeyMaterial:
    """Par RSA RS256 + JWK público para firma de tokens en entorno dev/test o agente interno."""

    issuer: str
    audience: str
    kid: str
    private_pem: bytes
    public_jwk_dict: dict[str, Any]
    public_pyjwk: PyJWK


def _load_or_generate_rsa_material(
    issuer: str,
    audience: str,
    *,
    ephemeral: bool = False,
) -> LocalOAuthKeyMaterial:
    private_pem_env = (os.getenv("MCP_OAUTH_PRIVATE_KEY_PEM") or "").strip()
    kid = (os.getenv("MCP_OAUTH_KEY_ID") or "trackflow-mcp-rs256-1").strip()

    if private_pem_env:
        private_key = serialization.load_pem_private_key(
            private_pem_env.encode("utf-8"),
            password=None,
        )
        private_pem = private_pem_env.encode("utf-8")
    else:
        key_file = _DEFAULT_DEV_KEY_DIR / "dev_oauth_rsa.pem"
        if not ephemeral and key_file.exists():
            private_pem = key_file.read_bytes()
            private_key = serialization.load_pem_private_key(private_pem, password=None)
        else:
            private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            private_pem = private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            if not ephemeral:
                key_file.parent.mkdir(parents=True, exist_ok=True)
                key_file.write_bytes(private_pem)

    public_jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk_dict["kid"] = kid
    public_jwk_dict["use"] = "sig"
    public_jwk_dict["alg"] = "RS256"
    public_pyjwk = PyJWK.from_dict(public_jwk_dict)

    return LocalOAuthKeyMaterial(
        issuer=issuer,
        audience=audience,
        kid=kid,
        private_pem=private_pem,
        public_jwk_dict=public_jwk_dict,
        public_pyjwk=public_pyjwk,
    )


@dataclass
class TrackFlowOAuthContext:
    """Contenedor completo de configuración `MCPAuth` y verificación JWT/scopes."""

    mcp_auth: MCPAuth
    audience: str
    issuer: str
    scopes_supported: list[str]
    jwks_payload: dict[str, Any]
    local_keys: LocalOAuthKeyMaterial | None = None
    jwks_uri: str | None = None

    def build_bearer_middleware(
        self,
        *,
        required_scopes: list[str] | None = None,
        show_error_details: bool = True,
    ) -> type[BaseHTTPMiddleware]:
        """Construye el middleware oficial de `mcpauth` en modo JWT RS256/OIDC."""
        if self.local_keys is not None and not self.jwks_uri:
            verify_fn = create_verify_jwt(self.local_keys.public_pyjwk)
            return self.mcp_auth.bearer_auth_middleware(
                verify_fn,
                audience=self.audience,
                required_scopes=required_scopes,
                show_error_details=show_error_details,
            )
        return self.mcp_auth.bearer_auth_middleware(
            "jwt",
            audience=self.audience,
            required_scopes=required_scopes,
            show_error_details=show_error_details,
        )


def build_oauth_context(
    *,
    external_issuer: str | None = None,
    audience: str | None = None,
    ephemeral_keys: bool = False,
) -> TrackFlowOAuthContext:
    """Inicializa `MCPAuth` con proveedor OIDC externo o configuración RS256 local."""
    resolved_audience = (
        audience
        or os.getenv("MCP_OAUTH_AUDIENCE")
        or DEFAULT_RESOURCE_AUDIENCE
    ).strip()
    env_issuer = (external_issuer or os.getenv("MCP_OAUTH_ISSUER") or "").strip()

    if env_issuer:
        auth_type_raw = (os.getenv("MCP_OAUTH_SERVER_TYPE") or "oidc").strip().lower()
        auth_type = AuthServerType.OAUTH if auth_type_raw == "oauth" else AuthServerType.OIDC
        server_config = fetch_server_config(env_issuer, type=auth_type)
        mcp_auth = MCPAuth(server=server_config)
        return TrackFlowOAuthContext(
            mcp_auth=mcp_auth,
            audience=resolved_audience,
            issuer=server_config.metadata.issuer,
            scopes_supported=list(ALL_SUPPORTED_SCOPES),
            jwks_payload={"keys": []},
            local_keys=None,
            jwks_uri=server_config.metadata.jwks_uri,
        )

    local_issuer = (os.getenv("MCP_LOCAL_OAUTH_ISSUER") or DEFAULT_LOCAL_ISSUER).strip()
    key_material = _load_or_generate_rsa_material(
        local_issuer,
        resolved_audience,
        ephemeral=ephemeral_keys,
    )
    server_config = AuthServerConfig(
        type=AuthServerType.OIDC,
        metadata=AuthorizationServerMetadata(
            issuer=local_issuer,
            authorization_endpoint=f"{local_issuer}/authorize",
            token_endpoint=f"{local_issuer}/token",
            jwks_uri=f"{local_issuer}/.well-known/jwks.json",
            scope_supported=list(ALL_SUPPORTED_SCOPES),
            response_types_supported=["code"],
            grant_types_supported=["authorization_code", "client_credentials"],
            code_challenge_methods_supported=["S256"],
        ),
    )
    mcp_auth = MCPAuth(server=server_config)
    return TrackFlowOAuthContext(
        mcp_auth=mcp_auth,
        audience=resolved_audience,
        issuer=local_issuer,
        scopes_supported=list(ALL_SUPPORTED_SCOPES),
        jwks_payload={"keys": [key_material.public_jwk_dict]},
        local_keys=key_material,
        jwks_uri=None,
    )


def issue_oauth_access_token(
    oauth_ctx: TrackFlowOAuthContext,
    *,
    subject: str,
    client_id: str,
    scopes: list[str],
    expires_in_seconds: int = 3600,
    audience_override: str | None = None,
    issuer_override: str | None = None,
) -> str:
    """Emite un JWT RS256 OAuth 2.1 firmado para pruebas o cliente agente interno."""
    if oauth_ctx.local_keys is None:
        raise RuntimeError(
            "No hay clave RSA local configurada; obtén el token desde tu proveedor OIDC externo."
        )
    now = datetime.now(timezone.utc)
    payload = {
        "iss": issuer_override or oauth_ctx.issuer,
        "sub": subject,
        "client_id": client_id,
        "aud": audience_override or oauth_ctx.audience,
        "scope": " ".join(scopes),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=expires_in_seconds)).timestamp()),
    }
    return jwt.encode(
        payload,
        oauth_ctx.local_keys.private_pem,
        algorithm="RS256",
        headers={"kid": oauth_ctx.local_keys.kid},
    )


def build_protected_resource_metadata(
    oauth_ctx: TrackFlowOAuthContext,
    *,
    resource_url: str | None = None,
) -> dict[str, Any]:
    """Metadata RFC 9728 (`/.well-known/oauth-protected-resource`) para clientes MCP."""
    return {
        "resource": resource_url or oauth_ctx.audience,
        "authorization_servers": [oauth_ctx.issuer],
        "scopes_supported": oauth_ctx.scopes_supported,
        "bearer_methods_supported": ["header"],
        "resource_documentation": "https://trackflow.local/docs/mcp-oauth",
    }


def require_tool_scopes(
    oauth_ctx: TrackFlowOAuthContext,
    *,
    required_scopes: list[str],
    tool_name: str,
) -> AuthInfo:
    """Aplica mínimo privilegio por tool verificando `mcp_auth.auth_info`."""
    auth_info = oauth_ctx.mcp_auth.auth_info
    if auth_info is None:
        raise TrackFlowMCPError(
            MCPErrorCode.AUTH_REQUIRED,
            "Se requiere un access token OAuth válido en el header Authorization: Bearer <token>.",
            http_status=401,
            details={"tool": tool_name},
        )

    missing = [scope for scope in required_scopes if scope not in auth_info.scopes]
    if missing:
        raise TrackFlowMCPError(
            MCPErrorCode.INSUFFICIENT_SCOPE,
            (
                f"Permisos insuficientes para ejecutar '{tool_name}'. "
                f"Scopes requeridos: {required_scopes}; scopes faltantes: {missing}."
            ),
            http_status=403,
            details={
                "tool": tool_name,
                "required_scopes": required_scopes,
                "missing_scopes": missing,
                "granted_scopes": auth_info.scopes,
            },
        )

    return auth_info


class WWWAuthenticateEnricherMiddleware(BaseHTTPMiddleware):
    """Añade el header RFC 9728 `WWW-Authenticate` ante 401 sin alterar respuestas válidas."""

    def __init__(self, app: Any, *, protected_resource_metadata_url: str) -> None:
        super().__init__(app)
        self.prm_url = protected_resource_metadata_url

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)
        if response.status_code == 401 and "www-authenticate" not in response.headers:
            response.headers["WWW-Authenticate"] = (
                f'Bearer resource_metadata="{self.prm_url}"'
            )
        return response
