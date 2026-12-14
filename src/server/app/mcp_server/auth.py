"""Bearer-token authentication of the MCP endpoint (specs/mcp_server.md).

The agent sends the OIDC provider's access token (a JWT) as
`Authorization: Bearer <token>`. It is validated locally: signature against the
provider's JWKS, `iss`, `exp`/`nbf` and the audience (`audience_matches`). The
identity comes from the token claims, completed from the provider's userinfo
endpoint when the token has no e-mail, and goes through `profile_from_claims`
and `upsert_user` like a browser login. The token is never logged or echoed.
"""

import base64
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx
from authlib.jose import JsonWebKey, JsonWebToken
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings, get_settings
from app.mcp_server import deps
from app.services.auth import ERROR_DOMAIN_NOT_ALLOWED, AuthError, profile_from_claims, upsert_user

# Asymmetric algorithms only: `none` and HS* are never accepted, so a token
# cannot be "signed" with a public key used as an HMAC secret.
ALLOWED_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512")
CACHE_SECONDS = 3600
JWKS_REFRESH_MIN_SECONDS = 30
USERINFO_CACHE_SECONDS = 60
CLOCK_LEEWAY_SECONDS = 30
HTTP_TIMEOUT_SECONDS = 10.0

FetchJson = Callable[[str, str | None], Awaitable[dict[str, Any]]]


class McpAuthError(Exception):
    """A rejected request: `status` 401 (`invalid_token` for a presented but
    bad token, else None) or 403. `message` is the generic text sent to the
    client."""

    def __init__(self, status: int, message: str, error: str | None = "invalid_token") -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.error = error


async def _http_get_json(url: str, bearer: str | None) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        body = response.json()
    if not isinstance(body, dict):
        raise ValueError("Expected a JSON object.")
    return body


MCP_RESOURCE_PATH = "/api/mcp"
METADATA_PATH = "/.well-known/oauth-protected-resource"


def resource_url(settings: Settings) -> str:
    """The MCP resource identifier (RFC 8707/9728): `PUBLIC_BASE_URL` + `/api/mcp`."""
    return f"{settings.public_base_url}{MCP_RESOURCE_PATH}"


def resource_metadata_url(settings: Settings) -> str:
    """The RFC 9728 metadata URL of the MCP resource (root form), advertised in
    the 401 challenge. Built from `PUBLIC_BASE_URL`, never from request headers."""
    return f"{settings.public_base_url}{METADATA_PATH}"


def audience_matches(claims: Mapping[str, Any], settings: Settings) -> bool:
    """The audience rule. With `MCP_OIDC_AUDIENCE` set, `aud` (a string or a
    list) must contain it. Otherwise `aud` must contain the MCP resource URL
    (`resource_url`, the RFC 8707 audience of MCP clients) or the client id, or
    `azp` or `client_id` must equal the client id. The client id is
    `MCP_OIDC_CLIENT_ID` when set, else `OIDC_CLIENT_ID`."""
    aud = claims.get("aud")
    audiences = [aud] if isinstance(aud, str) else [a for a in aud if isinstance(a, str)] if isinstance(aud, list) else []
    if settings.mcp_oidc_audience:
        return settings.mcp_oidc_audience in audiences
    if settings.public_base_url and resource_url(settings) in audiences:
        return True
    client_id = settings.mcp_oidc_client_id or settings.oidc_client_id
    return bool(client_id) and (
        client_id in audiences or claims.get("azp") == client_id or claims.get("client_id") == client_id
    )


def _unverified_header(token: str) -> dict[str, Any]:
    try:
        segment = token.split(".")[0]
        header = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    except Exception:
        raise McpAuthError(401, "Malformed token.") from None
    if not isinstance(header, dict):
        raise McpAuthError(401, "Malformed token.")
    return header


class TokenVerifier:
    """Validates access tokens against the provider named by `OIDC_METADATA_URL`.
    The discovery document and the JWKS are cached for an hour; the JWKS is
    refetched when a token names an unknown `kid` (at most every 30 s)."""

    def __init__(
        self, settings: Settings, fetch_json: FetchJson = _http_get_json, clock: Callable[[], float] = time.time
    ) -> None:
        self._settings = settings
        self._fetch = fetch_json
        self._clock = clock
        self._metadata: tuple[float, dict[str, Any]] | None = None
        self._jwks: tuple[float, list[dict[str, Any]]] | None = None
        self._userinfo: dict[str, tuple[float, dict[str, Any]]] = {}
        self._jwt = JsonWebToken(list(ALLOWED_ALGORITHMS))

    async def _metadata_doc(self) -> dict[str, Any]:
        now = self._clock()
        if self._metadata is None or now - self._metadata[0] > CACHE_SECONDS:
            self._metadata = (now, await self._fetch(self._settings.oidc_metadata_url, None))
        return self._metadata[1]

    async def issuer(self) -> str:
        """The `issuer` exactly as the provider publishes it. A failed fetch is
        not cached.

        Raises:
            ValueError: the provider publishes no issuer.
            Exception: whatever the metadata fetch raised.
        """
        issuer = (await self._metadata_doc()).get("issuer")
        if not isinstance(issuer, str) or not issuer:
            raise ValueError("The provider publishes no issuer.")
        return issuer

    async def _keys(self, *, force: bool = False) -> list[dict[str, Any]]:
        now = self._clock()
        cached = self._jwks
        if cached is not None and not force and now - cached[0] <= CACHE_SECONDS:
            return cached[1]
        if cached is not None and force and now - cached[0] < JWKS_REFRESH_MIN_SECONDS:
            return cached[1]
        uri = (await self._metadata_doc()).get("jwks_uri")
        if not isinstance(uri, str) or not uri:
            raise ValueError("The provider publishes no jwks_uri.")
        keys = (await self._fetch(uri, None)).get("keys")
        if not isinstance(keys, list):
            raise ValueError("Invalid JWKS.")
        self._jwks = (now, [k for k in keys if isinstance(k, dict)])
        return self._jwks[1]

    @staticmethod
    def _find_key(keys: list[dict[str, Any]], kid: Any) -> dict[str, Any] | None:
        if isinstance(kid, str):
            return next((k for k in keys if k.get("kid") == kid), None)
        return keys[0] if len(keys) == 1 else None

    async def verify(self, token: str) -> dict[str, Any]:
        """The validated claims of `token`. The token `iss` must equal
        `MCP_OIDC_ISSUER` when set, else the discovery document's `issuer`.

        Raises:
            McpAuthError: 401 for any invalid token (the reason is generic on
                purpose); also when the provider cannot be reached.
        """
        header = _unverified_header(token)
        if header.get("alg") not in ALLOWED_ALGORITHMS:
            raise McpAuthError(401, "Unsupported token algorithm.")
        try:
            keys = await self._keys()
            jwk = self._find_key(keys, header.get("kid"))
            if jwk is None:
                jwk = self._find_key(await self._keys(force=True), header.get("kid"))
            if jwk is None:
                raise McpAuthError(401, "Unknown signing key.")
            expected = self._settings.mcp_oidc_issuer or await self.issuer()
            claims = self._jwt.decode(
                token,
                JsonWebKey.import_key(jwk),
                claims_options={"iss": {"essential": True, "value": expected}, "exp": {"essential": True}},
            )
            claims.validate(now=int(self._clock()), leeway=CLOCK_LEEWAY_SECONDS)
        except McpAuthError:
            raise
        except Exception as exc:
            raise McpAuthError(401, "Invalid token.") from None
        result = dict(claims)
        if not audience_matches(result, self._settings):
            raise McpAuthError(401, "Invalid token audience.")
        return result

    async def userinfo(self, token: str) -> dict[str, Any]:
        """The provider's userinfo for `token`, cached for a minute (keyed by
        a hash of the token)."""
        key = hashlib.sha256(token.encode()).hexdigest()
        now = self._clock()
        cached = self._userinfo.get(key)
        if cached is not None and now - cached[0] <= USERINFO_CACHE_SECONDS:
            return cached[1]
        try:
            endpoint = (await self._metadata_doc()).get("userinfo_endpoint")
            if not isinstance(endpoint, str) or not endpoint:
                raise ValueError("The provider publishes no userinfo_endpoint.")
            info = await self._fetch(endpoint, token)
        except Exception as exc:
            raise McpAuthError(401, "Could not read the user profile.") from None
        self._userinfo = {k: v for k, v in self._userinfo.items() if now - v[0] <= USERINFO_CACHE_SECONDS}
        self._userinfo[key] = (now, info)
        return info


_verifiers: dict[Settings, TokenVerifier] = {}


def default_verifier(settings: Settings) -> TokenVerifier:
    """The process-wide verifier for `settings` (keeps the JWKS cache)."""
    if settings not in _verifiers:
        _verifiers[settings] = TokenVerifier(settings)
    return _verifiers[settings]


def bearer_token(headers: Mapping[str, str]) -> str | None:
    """The token of an `Authorization: Bearer` header, or None when the header
    is absent.

    Raises:
        McpAuthError: 401 when the header is present but not a usable bearer token.
    """
    value = headers.get("authorization")
    if value is None:
        return None
    scheme, _, token = value.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or " " in token:
        raise McpAuthError(401, "Malformed Authorization header.")
    return token


async def authenticate(token: str, settings: Settings, verifier: TokenVerifier) -> int:
    """The id of the (created or refreshed) user the access token belongs to.

    Raises:
        McpAuthError: 401 invalid token or claims; 403 e-mail domain not allowed.
    """
    claims = await verifier.verify(token)
    email = claims.get("email")
    if not isinstance(email, str) or "@" not in email:
        info = await verifier.userinfo(token)
        if info.get("sub") != claims.get("sub"):
            raise McpAuthError(401, "Invalid token.")
        claims = {**claims, **{k: v for k, v in info.items() if k in ("email", "name", "preferred_username", "picture")}}
    try:
        profile = profile_from_claims(claims, settings.auth_allowed_email_domains)
    except AuthError as exc:
        if exc.code == ERROR_DOMAIN_NOT_ALLOWED:
            raise McpAuthError(403, "This account's e-mail domain is not allowed.", None) from None
        raise McpAuthError(401, "The token carries no usable identity.") from None
    async with deps.db_session() as session:
        user = await upsert_user(session, profile)
    return user.id


class McpAuthMiddleware:
    """ASGI middleware requiring a valid bearer token on every HTTP request to
    the wrapped MCP app and binding the user for the tools (`deps.bind_user`).
    With `AUTH_ENABLED` false the endpoint stays open and the user is None.
    No CSRF header is required here: there is no cookie to ride on."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        settings = get_settings()
        if not settings.auth_enabled:
            await self.app(scope, receive, send)
            return
        try:
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            token = bearer_token(headers)
            if token is None:
                raise McpAuthError(401, "Authentication required.", None)
            verifier = deps.token_verifier(settings) or default_verifier(settings)
            user_id = await authenticate(token, settings, verifier)
        except McpAuthError as exc:
            params = []
            if settings.public_base_url:
                params.append(f'resource_metadata="{resource_metadata_url(settings)}"')
            if exc.error is not None:
                params.insert(0, f'error="{exc.error}"')
            challenge = "Bearer" + (" " + ", ".join(params) if params else "")
            response = JSONResponse(
                status_code=exc.status,
                content={"errors": [exc.message]},
                headers={"WWW-Authenticate": challenge} if exc.status == 401 else None,
            )
            await response(scope, receive, send)
            return
        with deps.bind_user(user_id):
            await self.app(scope, receive, send)


CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "*",
    "Access-Control-Max-Age": "3600",
}


async def protected_resource_metadata(request: Request) -> Response:
    """RFC 9728 protected resource metadata of `/api/mcp` (specs/mcp_server.md).

    Public (no session, no CSRF), CORS-open and cacheable for 5 minutes. 404
    when `AUTH_ENABLED` is false; 503 `{errors: [str]}` when the provider's
    metadata cannot be fetched (not cached, so it recovers on its own).
    `scopes_supported` is added only when `MCP_OIDC_SCOPES` is set.
    """
    if request.method == "OPTIONS":
        return Response(status_code=204, headers=CORS_HEADERS)
    settings = get_settings()
    if not settings.auth_enabled:
        return JSONResponse(status_code=404, content={"errors": ["Not found."]}, headers=CORS_HEADERS)
    verifier = deps.token_verifier(settings) or default_verifier(settings)
    try:
        issuer = await verifier.issuer()
    except Exception:
        return JSONResponse(
            status_code=503,
            content={"errors": ["The identity provider's metadata is not available."]},
            headers={**CORS_HEADERS, "Cache-Control": "no-store"},
        )
    document: dict[str, Any] = {
        "resource": resource_url(settings),
        "authorization_servers": [issuer],
        "bearer_methods_supported": ["header"],
        "resource_name": "Planning Hub Release Plan",
    }
    if settings.mcp_oidc_scopes:
        document["scopes_supported"] = settings.mcp_oidc_scopes.split()
    return JSONResponse(
        content=document,
        headers={**CORS_HEADERS, "Cache-Control": "public, max-age=300"},
    )
