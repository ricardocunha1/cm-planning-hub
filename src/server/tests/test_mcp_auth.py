"""Unit tests of the MCP bearer-token authentication (app.mcp_server.auth):
signed test JWTs and a fake provider (metadata, JWKS, userinfo), no network, no DB."""

import asyncio
import base64
import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from authlib.jose import JsonWebKey, jwt

from app.config import Settings
from app.mcp_server import auth, deps
from app.mcp_server.auth import McpAuthError, McpAuthMiddleware, TokenVerifier, audience_matches, bearer_token

ISSUER = "https://idp.example.com"
CLIENT_ID = "planning-hub"
META_URL = f"{ISSUER}/.well-known/openid-configuration"
JWKS_URI = f"{ISSUER}/jwks"
USERINFO_URI = f"{ISSUER}/userinfo"
NOW = 1_800_000_000
BASE = "https://hub.example.com"
RESOURCE = f"{BASE}/api/mcp"
METADATA = f"{BASE}/.well-known/oauth-protected-resource"


def make_key(kid: str) -> Any:
    return JsonWebKey.generate_key("RSA", 2048, is_private=True, options={"kid": kid})


KEY = make_key("k1")
OTHER_KEY = make_key("k2")


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = dict(
        ado_allowed_hosts=(), ado_timeout_seconds=1.0, oidc_metadata_url=META_URL, oidc_client_id=CLIENT_ID
    )
    return Settings(**{**values, **overrides})


def sign(claims: dict[str, Any] | None = None, key: Any = KEY, alg: str = "RS256", kid: str | None = "k1") -> str:
    payload = {
        "iss": ISSUER, "sub": "u1", "aud": CLIENT_ID, "exp": NOW + 600, "iat": NOW,
        "email": "ann@example.com", "name": "Ann", **(claims or {}),
    }
    header: dict[str, Any] = {"alg": alg}
    if kid:
        header["kid"] = kid
    return jwt.encode(header, payload, key).decode()


class Provider:
    """Fake `fetch_json`: counts calls per URL."""

    def __init__(self, keys: list[Any] | None = None, userinfo: dict[str, Any] | None = None) -> None:
        self.keys = keys if keys is not None else [KEY]
        self.userinfo = userinfo or {}
        self.calls: list[str] = []
        self.clock = NOW

    async def __call__(self, url: str, bearer: str | None) -> dict[str, Any]:
        self.calls.append(url)
        if url == META_URL:
            return {"issuer": ISSUER, "jwks_uri": JWKS_URI, "userinfo_endpoint": USERINFO_URI}
        if url == JWKS_URI:
            return {"keys": [k.as_dict(is_private=False) for k in self.keys]}
        if url == USERINFO_URI:
            assert bearer
            return self.userinfo
        raise AssertionError(url)


def verifier(provider: Provider | None = None, **overrides: Any) -> tuple[TokenVerifier, Provider]:
    provider = provider or Provider()
    return TokenVerifier(settings(**overrides), provider, lambda: provider.clock), provider


def verify(token: str, **kwargs: Any) -> dict[str, Any]:
    v, _ = verifier(**kwargs)
    return asyncio.run(v.verify(token))


def rejected(token: str, **kwargs: Any) -> McpAuthError:
    with pytest.raises(McpAuthError) as info:
        verify(token, **kwargs)
    return info.value


def test_valid_token_returns_claims():
    assert verify(sign())["sub"] == "u1"


def test_expired_token_is_rejected():
    assert rejected(sign({"exp": NOW - 3600})).status == 401


def test_not_yet_valid_token_is_rejected():
    assert rejected(sign({"nbf": NOW + 3600})).status == 401


def test_wrong_issuer_is_rejected():
    assert rejected(sign({"iss": "https://evil.example.com"})).status == 401


def test_custom_issuer_is_accepted_when_configured():
    assert verify(sign({"iss": "AuthPortal"}), mcp_oidc_issuer="AuthPortal")["iss"] == "AuthPortal"


def test_custom_issuer_replaces_the_discovery_issuer():
    assert rejected(sign({"iss": "other"}), mcp_oidc_issuer="AuthPortal").status == 401
    assert rejected(sign(), mcp_oidc_issuer="AuthPortal").status == 401


def test_custom_issuer_is_rejected_by_default():
    assert rejected(sign({"iss": "AuthPortal"})).status == 401


def test_missing_exp_is_rejected():
    token = jwt.encode({"alg": "RS256", "kid": "k1"}, {"iss": ISSUER, "sub": "u", "aud": CLIENT_ID}, KEY).decode()
    assert rejected(token).status == 401


def test_wrong_audience_is_rejected():
    assert rejected(sign({"aud": "someone-else"})).status == 401


def test_bad_signature_is_rejected():
    assert rejected(sign(key=OTHER_KEY, kid="k1")).status == 401


def test_alg_none_is_rejected():
    segments = [
        auth.base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=").decode()
        for part in ({"alg": "none", "kid": "k1"}, {"iss": ISSUER, "sub": "u", "aud": CLIENT_ID, "exp": NOW + 60})
    ]
    assert rejected(".".join(segments) + ".").status == 401


def test_hs256_with_the_public_key_as_secret_is_rejected():
    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    signing_input = ".".join(
        b64(json.dumps(part).encode())
        for part in ({"alg": "HS256", "kid": "k1"}, {"iss": ISSUER, "sub": "u", "aud": CLIENT_ID, "exp": NOW + 60})
    )
    mac = hmac.new(KEY.as_pem(is_private=False), signing_input.encode(), hashlib.sha256).digest()
    assert rejected(f"{signing_input}.{b64(mac)}").status == 401


def test_unknown_kid_refetches_the_jwks_once_and_then_rejects():
    v, provider = verifier()
    with pytest.raises(McpAuthError):
        asyncio.run(v.verify(sign(key=OTHER_KEY, kid="k2")))
    assert provider.calls.count(JWKS_URI) == 1  # cooldown: the forced refetch is skipped right after


def test_unknown_kid_picks_up_a_rotated_key_after_the_cooldown():
    v, provider = verifier()
    asyncio.run(v.verify(sign()))
    provider.keys = [KEY, OTHER_KEY]
    provider.clock += 60
    claims = asyncio.run(v.verify(sign(key=OTHER_KEY, kid="k2")))
    assert claims["sub"] == "u1" and provider.calls.count(JWKS_URI) == 2


def test_metadata_and_jwks_are_cached():
    v, provider = verifier()
    asyncio.run(v.verify(sign()))
    asyncio.run(v.verify(sign()))
    assert provider.calls.count(META_URL) == 1 and provider.calls.count(JWKS_URI) == 1


@pytest.mark.parametrize("token", ["", "abc", "a.b.c", "!!.x.y"])
def test_malformed_token_is_rejected(token):
    assert rejected(token).status == 401


def test_unreachable_provider_is_a_401():
    async def boom(url, bearer):
        raise OSError("down")

    v = TokenVerifier(settings(), boom, lambda: NOW)
    with pytest.raises(McpAuthError) as info:
        asyncio.run(v.verify(sign()))
    assert info.value.status == 401


@pytest.mark.parametrize(
    ("claims", "configured", "expected"),
    [
        ({"aud": CLIENT_ID}, "", True),
        ({"aud": ["x", CLIENT_ID]}, "", True),
        ({"aud": "x", "azp": CLIENT_ID}, "", True),
        ({"aud": "x", "client_id": CLIENT_ID}, "", True),
        ({"aud": "x"}, "", False),
        ({}, "", False),
        ({"aud": "api://mcp"}, "api://mcp", True),
        ({"aud": ["api://mcp", "y"]}, "api://mcp", True),
        ({"aud": CLIENT_ID, "azp": CLIENT_ID}, "api://mcp", False),
        ({"aud": RESOURCE}, "", True),
        ({"aud": ["x", RESOURCE]}, "", True),
        ({"aud": RESOURCE}, "api://mcp", False),
        ({"aud": "https://hub.example.com/api/other"}, "", False),
    ],
)
def test_audience_rule(claims, configured, expected):
    assert audience_matches(claims, settings(mcp_oidc_audience=configured, public_base_url=BASE)) is expected


def test_the_audience_rule_uses_the_oidc_client_id():
    s = settings(oidc_client_id="web-client")
    assert audience_matches({"aud": "web-client"}, s) is True
    assert audience_matches({"aud": "x", "azp": "web-client"}, s) is True
    assert audience_matches({"aud": "x", "client_id": "web-client"}, s) is True
    assert audience_matches({"aud": "other", "azp": "other"}, s) is False


def test_the_oidc_client_id_does_not_override_the_configured_audience():
    s = settings(oidc_client_id="web-client", mcp_oidc_audience="api://mcp")
    assert audience_matches({"aud": "web-client"}, s) is False
    assert audience_matches({"aud": "api://mcp"}, s) is True


def test_resource_audience_needs_a_public_base_url():
    assert audience_matches({"aud": "/api/mcp"}, settings()) is False


def test_configured_audience_is_enforced_by_verify():
    assert rejected(sign(), mcp_oidc_audience="api://mcp").status == 401
    assert verify(sign({"aud": "api://mcp"}), mcp_oidc_audience="api://mcp")["aud"] == "api://mcp"


@pytest.mark.parametrize(
    ("value", "token"),
    [(None, None), ("Bearer abc", "abc"), ("bearer abc", "abc")],
)
def test_bearer_token_parsing(value, token):
    assert bearer_token({} if value is None else {"authorization": value}) == token


@pytest.mark.parametrize("value", ["Basic abc", "Bearer", "Bearer ", "Bearer a b", "abc"])
def test_bearer_token_malformed(value):
    with pytest.raises(McpAuthError) as info:
        bearer_token({"authorization": value})
    assert info.value.status == 401


def test_userinfo_is_cached_and_fetched_with_the_token():
    v, provider = verifier(Provider(userinfo={"sub": "u1", "email": "a@b.c"}))
    first = asyncio.run(v.userinfo("tok"))
    asyncio.run(v.userinfo("tok"))
    assert first["email"] == "a@b.c" and provider.calls.count(USERINFO_URI) == 1


def fake_db(monkeypatch):
    """`upsert_user` replacement recording the profile; user id 11."""
    seen: list[Any] = []

    async def upsert(session, profile):
        seen.append(profile)
        return SimpleNamespace(id=11)

    @asynccontextmanager
    async def session():
        yield object()

    monkeypatch.setattr(auth, "upsert_user", upsert)
    monkeypatch.setattr(deps, "_session_provider", session)
    return seen


def authenticate(token: str, v: TokenVerifier, **overrides: Any) -> int:
    return asyncio.run(auth.authenticate(token, settings(**overrides), v))


def test_authenticate_upserts_the_user_from_the_token(monkeypatch):
    seen = fake_db(monkeypatch)
    v, _ = verifier()
    assert authenticate(sign(), v) == 11
    assert seen[0].sub == "u1" and seen[0].email == "ann@example.com" and seen[0].name == "Ann"


def test_missing_email_falls_back_to_userinfo(monkeypatch):
    seen = fake_db(monkeypatch)
    v, provider = verifier(Provider(userinfo={"sub": "u1", "email": "bob@example.com", "name": "Bob"}))
    token = sign({"email": None, "name": None})
    assert authenticate(token, v) == 11
    assert seen[0].email == "bob@example.com" and USERINFO_URI in provider.calls


def test_userinfo_for_another_subject_is_rejected(monkeypatch):
    fake_db(monkeypatch)
    v, _ = verifier(Provider(userinfo={"sub": "other", "email": "x@y.z"}))
    with pytest.raises(McpAuthError) as info:
        authenticate(sign({"email": None}), v)
    assert info.value.status == 401


def test_no_email_anywhere_is_a_401(monkeypatch):
    fake_db(monkeypatch)
    v, _ = verifier(Provider(userinfo={"sub": "u1"}))
    with pytest.raises(McpAuthError) as info:
        authenticate(sign({"email": None}), v)
    assert info.value.status == 401


def test_domain_not_allowed_is_a_403(monkeypatch):
    fake_db(monkeypatch)
    v, _ = verifier()
    with pytest.raises(McpAuthError) as info:
        authenticate(sign(), v, auth_allowed_email_domains=("corp.com",))
    assert info.value.status == 403


def run_middleware(headers: list[tuple[bytes, bytes]], monkeypatch, **overrides: Any):
    """Drive the middleware; returns (status, response headers, body, user seen by the app or 'not called')."""
    monkeypatch.setattr(auth, "get_settings", lambda: settings(**{"auth_enabled": True, **overrides}))
    seen: list[Any] = []

    async def app(scope, receive, send):
        seen.append(deps.current_user_id())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    sent: list[dict[str, Any]] = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {"type": "http", "method": "POST", "path": "/api/mcp", "headers": headers}
    asyncio.run(McpAuthMiddleware(app)(scope, receive, send))
    start = sent[0]
    response_headers = {k.decode(): v.decode() for k, v in start["headers"]}
    body = b"".join(m.get("body", b"") for m in sent[1:])
    return start["status"], response_headers, body, (seen[0] if seen else "not called")


@pytest.fixture()
def fake_verifier(monkeypatch):
    seen = fake_db(monkeypatch)
    v, _ = verifier()
    with deps.override_providers(verifier=lambda s: v):
        yield seen


def test_middleware_without_token_is_a_plain_bearer_401(monkeypatch, fake_verifier):
    status, headers, body, user = run_middleware([], monkeypatch)
    assert (status, headers["www-authenticate"], user) == (401, "Bearer", "not called")
    assert json.loads(body) == {"errors": ["Authentication required."]}


def test_middleware_invalid_token_is_invalid_token_401_and_never_echoes_it(monkeypatch, fake_verifier):
    token = sign({"exp": NOW - 3600})
    status, headers, body, user = run_middleware(
        [(b"authorization", f"Bearer {token}".encode())], monkeypatch
    )
    assert status == 401 and headers["www-authenticate"] == 'Bearer error="invalid_token"' and user == "not called"
    assert token.encode() not in body


def test_middleware_malformed_header_is_401(monkeypatch, fake_verifier):
    status, headers, _, _ = run_middleware([(b"authorization", b"Basic xyz")], monkeypatch)
    assert status == 401 and "invalid_token" in headers["www-authenticate"]


def test_middleware_domain_not_allowed_is_403(monkeypatch, fake_verifier):
    status, headers, _, user = run_middleware(
        [(b"authorization", f"Bearer {sign()}".encode())], monkeypatch, auth_allowed_email_domains=("corp.com",)
    )
    assert status == 403 and "www-authenticate" not in headers and user == "not called"


def test_middleware_binds_the_user_for_the_app(monkeypatch, fake_verifier):
    time_patch = monkeypatch.setattr(time, "time", lambda: NOW)  # noqa: F841 (the default clock is not used; fake verifier)
    status, _, body, user = run_middleware([(b"authorization", f"Bearer {sign()}".encode())], monkeypatch)
    assert (status, body, user) == (200, b"ok", 11)
    assert deps.current_user_id() is None  # reset after the request


def test_middleware_is_open_when_auth_is_disabled(monkeypatch):
    status, _, _, user = run_middleware([], monkeypatch, auth_enabled=False)
    assert (status, user) == (200, None)


def test_middleware_passes_non_http_scopes_through():
    called: list[str] = []

    async def app(scope, receive, send):
        called.append(scope["type"])

    asyncio.run(McpAuthMiddleware(app)({"type": "lifespan"}, None, None))
    assert called == ["lifespan"]


def test_settings_read_the_audience_from_the_environment():
    base = {"ADO_ALLOWED_HOSTS": "dev.azure.com"}
    assert Settings.from_env({**base, "MCP_OIDC_AUDIENCE": " api://mcp "}).mcp_oidc_audience == "api://mcp"
    assert Settings.from_env(base).mcp_oidc_audience == ""


def test_challenge_points_to_the_resource_metadata(monkeypatch, fake_verifier):
    status, headers, _, _ = run_middleware([], monkeypatch, public_base_url=BASE)
    assert status == 401 and headers["www-authenticate"] == f'Bearer resource_metadata="{METADATA}"'


def test_invalid_token_challenge_has_error_and_resource_metadata(monkeypatch, fake_verifier):
    token = sign({"exp": NOW - 3600})
    _, headers, _, _ = run_middleware([(b"authorization", f"Bearer {token}".encode())], monkeypatch, public_base_url=BASE)
    assert headers["www-authenticate"] == f'Bearer error="invalid_token", resource_metadata="{METADATA}"'


def test_forbidden_has_no_challenge_even_with_a_base_url(monkeypatch, fake_verifier):
    status, headers, _, _ = run_middleware(
        [(b"authorization", f"Bearer {sign()}".encode())],
        monkeypatch,
        public_base_url=BASE,
        auth_allowed_email_domains=("corp.com",),
    )
    assert status == 403 and "www-authenticate" not in headers


def test_resource_urls():
    s = settings(public_base_url=BASE)
    assert auth.resource_url(s) == RESOURCE and auth.resource_metadata_url(s) == METADATA


def test_issuer_is_published_as_is_and_failures_are_not_cached():
    provider = Provider()
    failing = {"on": True}

    async def fetch(url, bearer):
        if failing["on"]:
            raise OSError("down")
        return await provider(url, bearer)

    v = TokenVerifier(settings(), fetch, lambda: NOW)
    with pytest.raises(OSError):
        asyncio.run(v.issuer())
    failing["on"] = False
    assert asyncio.run(v.issuer()) == ISSUER
    assert provider.calls == [META_URL]


def test_issuer_missing_is_an_error():
    async def fetch(url, bearer):
        return {}

    with pytest.raises(ValueError):
        asyncio.run(TokenVerifier(settings(), fetch, lambda: NOW).issuer())


def call_metadata(monkeypatch, method="GET", fetch=None, **overrides: Any):
    monkeypatch.setattr(auth, "get_settings", lambda: settings(**{"auth_enabled": True, "public_base_url": BASE, **overrides}))
    v = TokenVerifier(settings(), fetch or Provider(), lambda: NOW)
    request = Request({"type": "http", "method": method, "path": "/x", "headers": [], "query_string": b""})
    with deps.override_providers(verifier=lambda s: v):
        return asyncio.run(auth.protected_resource_metadata(request))


def test_metadata_document(monkeypatch):
    response = call_metadata(monkeypatch)
    assert response.status_code == 200
    assert json.loads(response.body) == {
        "resource": RESOURCE,
        "authorization_servers": [ISSUER],
        "bearer_methods_supported": ["header"],
        "resource_name": "Planning Hub Release Plan",
        "scopes_supported": ["openid", "email", "profile"],
    }
    assert response.headers["access-control-allow-origin"] == "*"
    assert "max-age" in response.headers["cache-control"]


def test_metadata_advertises_the_oidc_scopes(monkeypatch):
    response = call_metadata(monkeypatch, oidc_scopes="api://mcp/access offline_access")
    assert json.loads(response.body)["scopes_supported"] == ["api://mcp/access", "offline_access"]


def test_metadata_scopes_default_to_the_oidc_default(monkeypatch):
    assert json.loads(call_metadata(monkeypatch).body)["scopes_supported"] == ["openid", "email", "profile"]


def test_metadata_options_is_a_cors_preflight(monkeypatch):
    response = call_metadata(monkeypatch, method="OPTIONS")
    assert response.status_code == 204 and "GET" in response.headers["access-control-allow-methods"]


def test_metadata_is_not_served_when_auth_is_disabled(monkeypatch):
    assert call_metadata(monkeypatch, auth_enabled=False).status_code == 404


def test_metadata_is_503_when_the_provider_is_down(monkeypatch):
    async def boom(url, bearer):
        raise OSError("down")

    response = call_metadata(monkeypatch, fetch=boom)
    assert response.status_code == 503 and json.loads(response.body)["errors"]
    assert response.headers["cache-control"] == "no-store"


def test_app_registers_the_three_metadata_paths():
    from app.main import create_app

    routes = {r.path: r.methods for r in create_app(settings()).router.routes if hasattr(r, "methods") and r.methods}
    for path in (
        "/.well-known/oauth-protected-resource/api/mcp",
        "/.well-known/oauth-protected-resource",
        "/api/.well-known/oauth-protected-resource",
    ):
        assert {"GET", "OPTIONS"} <= routes[path]

