"""End to end: the REAL `build_oidc_client` (public client, no secret) against a
fake OIDC provider (discovery, JWKS, token endpoint) served in-process by patching
httpx. Asserts PKCE S256 on /authorize and that the token request carries
client_id + code_verifier and no client_secret / Authorization header."""
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import RSAKey

import app.services.auth as auth_service
from app.api.auth_routes import get_oidc_client
from app.config import get_settings
from app.db import get_session
from app.main import create_app

from test_auth_routes import FakeDb, make_settings

ISSUER = "https://kc.example.com/realms/R"
KEY = RSAKey.generate_key(2048, parameters={"kid": "k1"})


def _settings(**over):
    return make_settings(
        oidc_metadata_url=f"{ISSUER}/.well-known/openid-configuration",
        oidc_client_id="env-auth", oidc_client_secret="", **over,
    )


def _setup(monkeypatch, settings, email="ana@example.com", **claim_over):
    auth_service._oauth_client.cache_clear()
    state = {"token_requests": []}

    async def send(self, request, *a, **kwargs):
        url = str(request.url)
        if url.endswith("/.well-known/openid-configuration"):
            body = {"issuer": ISSUER, "authorization_endpoint": f"{ISSUER}/auth", "token_endpoint": f"{ISSUER}/token",
                    "jwks_uri": f"{ISSUER}/certs", "id_token_signing_alg_values_supported": ["RS256"],
                    "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"]}
        elif url.endswith("/certs"):
            body = {"keys": [KEY.as_dict(private=False)]}
        elif url.endswith("/token"):
            state["token_requests"].append(request)
            now = int(time.time())
            claims = {"iss": ISSUER, "aud": "env-auth", "sub": "kc-1", "email": email, "iat": now,
                      "exp": now + 600, "nonce": state["nonce"], "preferred_username": "ana.k", **claim_over}
            body = {"access_token": "at", "token_type": "Bearer",
                    "id_token": jwt.encode({"alg": "RS256", "kid": "k1"}, claims, KEY)}
        else:
            return httpx.Response(404, request=request)  # type: ignore
        return httpx.Response(200, json=body, request=request)

    # authlib uses whichever httpx flavour is installed (httpx or httpx2).
    for name in ("httpx", "httpx2"):
        try:
            mod = __import__(name)
        except ImportError:
            continue
        monkeypatch.setattr(mod.AsyncClient, "_send_single_request", send)
    app = create_app(settings)
    db = FakeDb()

    async def session_override():
        yield db

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_oidc_client] = lambda: auth_service.build_oidc_client(settings)
    return TestClient(app, base_url="http://localhost:8080"), state, db


def _login(client, state):
    r = client.get("/api/auth/login", follow_redirects=False)
    q = parse_qs(urlparse(r.headers["location"]).query)
    state["nonce"] = q["nonce"][0]
    return r, q, client.get(f"/api/auth/callback?state={q['state'][0]}&code=abc", follow_redirects=False)


def test_public_client_login_uses_pkce_and_no_client_authentication(monkeypatch):
    client, state, db = _setup(monkeypatch, _settings())
    r, q, cb = _login(client, state)
    assert r.headers["location"].startswith(f"{ISSUER}/auth?")
    assert q["client_id"] == ["env-auth"]
    assert q["code_challenge_method"] == ["S256"] and q["code_challenge"]
    assert q["scope"] == ["openid email profile"]
    assert cb.headers["location"] == "/"
    (req,) = state["token_requests"]
    form = parse_qs(req.content.decode())
    assert form["client_id"] == ["env-auth"]
    assert form["code_verifier"] and form["code"] == ["abc"]
    assert "client_secret" not in form
    assert "authorization" not in req.headers
    me = client.get("/api/auth/me").json()
    assert me["email"] == "ana@example.com"


def test_unverified_email_claim_is_ignored_and_domain_still_enforced(monkeypatch):
    client, state, db = _setup(monkeypatch, _settings(), email_verified=False)
    assert _login(client, state)[2].headers["location"] == "/"
    client, state, db = _setup(monkeypatch, _settings(auth_allowed_email_domains=("other.com",)))
    assert _login(client, state)[2].headers["location"] == "/login?error=domain_not_allowed"
    assert db.users == {}


def test_confidential_client_with_secret_sends_client_authentication(monkeypatch):
    s = make_settings(oidc_metadata_url=f"{ISSUER}/.well-known/openid-configuration",
                      oidc_client_id="env-auth", oidc_client_secret="shh")
    client, state, db = _setup(monkeypatch, s)
    assert _login(client, state)[2].headers["location"] == "/"
    req = state["token_requests"][0]
    assert "authorization" in req.headers or "client_secret" in req.content.decode()
