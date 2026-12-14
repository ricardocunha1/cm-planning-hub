"""QA integration: bearer auth on the mounted `/api/mcp` through the real app
and lifespan, with a stub token verifier (no network). Ownership tests need
PostgreSQL (TEST_DATABASE_URL, like the other `db` tests)."""
import json

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import get_sessionmaker
from app.main import app
from app.mcp_server import auth, deps
from app.mcp_server.auth import McpAuthError
from app.services import plans
from db_helpers import run_sql
from mcp_helpers import db_provider

HEADERS = {"Accept": "application/json, text/event-stream"}
INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "qa", "version": "0"}},
}


def rpc(method, params=None, id_=2):
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}


class StubVerifier:
    """Maps a token to claims; anything else is invalid."""

    def __init__(self, users):
        self.users = users

    async def verify(self, token):
        if token not in self.users:
            raise McpAuthError(401, "Invalid token.")
        return self.users[token]

    async def userinfo(self, token):
        raise McpAuthError(401, "no userinfo")


def claims(sub, email):
    return {"sub": sub, "email": email, "name": sub}


def auth_env(monkeypatch):
    from cryptography.fernet import Fernet

    for key, value in {
        "AUTH_ENABLED": "true", "OIDC_CLIENT_ID": "planning-hub", "OIDC_METADATA_URL": "https://idp.example.com/m",
        "SESSION_SECRET": "s" * 40, "PAT_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "PUBLIC_BASE_URL": "http://localhost",
    }.items():
        monkeypatch.setenv(key, value)


@pytest.fixture()
def running(monkeypatch):
    monkeypatch.setenv("DB_MIGRATE_ON_STARTUP", "false")
    auth_env(monkeypatch)
    get_settings.cache_clear()
    with TestClient(app, base_url="http://localhost") as client:
        yield client
    get_settings.cache_clear()


@pytest.fixture()
def stub():
    users = {"tok-ann": claims("ann", "ann@example.com"), "tok-bob": claims("bob", "bob@example.com")}
    with deps.override_providers(verifier=lambda s: StubVerifier(users)):
        yield


def bearer(token):
    return {**HEADERS, "Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("method", ["post", "get", "delete"])
def test_every_method_without_a_token_is_401(running, stub, method):
    response = getattr(running, method)("/api/mcp", **({"json": INIT} if method == "post" else {}), headers=HEADERS)
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer resource_metadata=")
    assert response.json() == {"errors": ["Authentication required."]}


@pytest.mark.parametrize("header", ["Basic abc", "Bearer", "Bearer a b", "bearer"])
def test_malformed_authorization_is_401(running, stub, header):
    response = running.post("/api/mcp", json=INIT, headers={**HEADERS, "Authorization": header})
    assert response.status_code == 401


def test_invalid_token_is_401_invalid_token_and_not_echoed(running, stub):
    response = running.post("/api/mcp", json=INIT, headers=bearer("secret-garbage"))
    assert response.status_code == 401
    assert 'error="invalid_token"' in response.headers["www-authenticate"]
    assert "secret-garbage" not in response.text + str(response.headers)


def test_unauthenticated_requests_do_not_touch_rest_auth_or_health(running, stub):
    assert running.get("/api/health").status_code == 200


def test_valid_token_reaches_the_mcp_server(running, stub, monkeypatch):
    async def fake_upsert(session, profile):
        class U:
            id = 7
        return U()

    class Session:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    monkeypatch.setattr(auth, "upsert_user", fake_upsert)
    with deps.override_providers(session=lambda: Session()):
        init = running.post("/api/mcp", json=INIT, headers=bearer("tok-ann"))
        assert init.status_code == 200
        tools = running.post("/api/mcp", json=rpc("tools/list"), headers=bearer("tok-ann"))
        assert tools.status_code == 200 and tools.json()["result"]["tools"]


def test_domain_not_allowed_is_403(running, monkeypatch):
    monkeypatch.setenv("AUTH_ALLOWED_EMAIL_DOMAINS", "corp.example")
    get_settings.cache_clear()
    with deps.override_providers(verifier=lambda s: StubVerifier({"t": claims("x", "x@other.example")})):
        response = running.post("/api/mcp", json=INIT, headers=bearer("t"))
    assert response.status_code == 403
    assert "www-authenticate" not in response.headers


def test_auth_disabled_keeps_the_endpoint_open(monkeypatch):
    monkeypatch.setenv("DB_MIGRATE_ON_STARTUP", "false")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    get_settings.cache_clear()
    try:
        with TestClient(app, base_url="http://localhost") as client:
            assert client.post("/api/mcp", json=INIT, headers=HEADERS).status_code == 200
    finally:
        get_settings.cache_clear()


def test_user_contextvar_does_not_leak_after_a_request(running, stub, monkeypatch):
    assert deps.current_user_id() is None
    running.post("/api/mcp", json=INIT, headers=bearer("tok-nope"))
    assert deps.current_user_id() is None


# --- ownership (PostgreSQL) ---------------------------------------------------


def tool_call(client, token, name, arguments):
    response = client.post(
        "/api/mcp", json=rpc("tools/call", {"name": name, "arguments": arguments}), headers=bearer(token)
    )
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    text = "".join(c["text"] for c in result["content"])
    return result["isError"], result.get("structuredContent") or text


@pytest.fixture()
def db_running(clean_db, monkeypatch):
    monkeypatch.setenv("DB_MIGRATE_ON_STARTUP", "false")
    auth_env(monkeypatch)
    get_settings.cache_clear()
    users = {"tok-ann": claims("ann", "ann@example.com"), "tok-bob": claims("bob", "bob@example.com")}
    with deps.override_providers(session=db_provider(clean_db), verifier=lambda s: StubVerifier(users)):
        with TestClient(app, base_url="http://localhost") as client:
            yield client, clean_db
    get_settings.cache_clear()


def seed(url, name, owner):
    import asyncio

    async def go():
        async with db_provider(url)() as session:
            return (await plans.create_plan(session, name, "cloud", "Proj", {}, owner)).id

    return asyncio.run(go())


@pytest.mark.db
def test_users_see_own_and_unowned_plans_but_not_others(db_running):
    client, url = db_running
    # first call upserts ann (id 2) and bob (id 3); user 1 is the fixture's
    tool_call(client, "tok-ann", "list_release_plans", {})
    tool_call(client, "tok-bob", "list_release_plans", {})
    run_sql(url, "SELECT 1")
    ann_plan = seed(url, "Ann plan", 2)
    bob_plan = seed(url, "Bob plan", 3)
    shared = seed(url, "Shared", None)

    _, listing = tool_call(client, "tok-ann", "list_release_plans", {})
    names = {i["name"] for i in listing["items"]}
    assert names == {"Ann plan", "Shared"}

    err, text = tool_call(client, "tok-ann", "get_release_plan", {"planId": bob_plan})
    assert err and "not found" in json.dumps(text).lower()
    err, _ = tool_call(client, "tok-ann", "get_release_plan", {"planId": ann_plan})
    assert not err
    err, _ = tool_call(client, "tok-bob", "get_release_plan", {"planId": shared})
    assert not err
    err, text = tool_call(client, "tok-bob", "get_release_plan", {"planId": ann_plan})
    assert err


# --- RFC 9728 discovery through the real mounted app -------------------------

ISSUER = "https://idp.example.com/realms/Planning/"  # trailing slash: must be kept exactly
ROOT = "http://localhost/.well-known/oauth-protected-resource"
META_PATHS = (
    "/.well-known/oauth-protected-resource/api/mcp",
    "/.well-known/oauth-protected-resource",
    "/api/.well-known/oauth-protected-resource",
)


class IssuerStub(StubVerifier):
    def __init__(self, issuer=ISSUER, fail=False):
        super().__init__({})
        self._issuer, self.fail = issuer, fail

    async def issuer(self):
        if self.fail:
            raise RuntimeError("idp down")
        return self._issuer


@pytest.fixture()
def idp():
    stub_ = IssuerStub()
    with deps.override_providers(verifier=lambda s: stub_):
        yield stub_


@pytest.mark.parametrize("path", META_PATHS)
def test_metadata_is_public_and_correct_on_all_paths(running, idp, path):
    response = running.get(path)  # no cookie, no CSRF, no bearer
    assert response.status_code == 200
    assert response.json() == {
        "resource": "http://localhost/api/mcp",
        "authorization_servers": [ISSUER],
        "bearer_methods_supported": ["header"],
        "resource_name": "Planning Hub Release Plan",
        "scopes_supported": ["openid", "email", "profile"],
    }
    assert response.headers["access-control-allow-origin"] == "*"
    assert response.headers["cache-control"] == "public, max-age=300"
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("path", META_PATHS)
def test_metadata_options_preflight(running, idp, path):
    response = running.options(path, headers={"Origin": "https://x.example", "Access-Control-Request-Method": "GET"})
    assert response.status_code in (200, 204)
    assert response.headers["access-control-allow-origin"] == "*"


@pytest.mark.parametrize("path", META_PATHS)
def test_metadata_rejects_post(running, idp, path):
    assert running.post(path, json={}).status_code == 405


@pytest.mark.parametrize("path", META_PATHS)
def test_metadata_503_when_provider_is_down_and_recovers(running, idp, path):
    idp.fail = True
    down = running.get(path)
    assert down.status_code == 503
    assert down.json() == {"errors": ["The identity provider's metadata is not available."]}
    assert down.headers["cache-control"] == "no-store"
    assert "idp" not in down.text
    idp.fail = False
    assert running.get(path).status_code == 200


@pytest.mark.parametrize("path", META_PATHS)
def test_metadata_404_when_auth_is_disabled(monkeypatch, path):
    monkeypatch.setenv("DB_MIGRATE_ON_STARTUP", "false")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    get_settings.cache_clear()
    try:
        with TestClient(app, base_url="http://localhost") as client:
            response = client.get(path)
        assert response.status_code == 404 and response.json()["errors"]
    finally:
        get_settings.cache_clear()


def test_resource_is_not_derived_from_request_headers(running, idp):
    response = running.get(META_PATHS[0], headers={"Host": "evil.example", "X-Forwarded-Host": "evil.example"})
    assert response.json()["resource"] == "http://localhost/api/mcp"
    challenge = running.post("/api/mcp", json=INIT, headers={**HEADERS, "X-Forwarded-Host": "evil.example"})
    assert "evil" not in challenge.headers["www-authenticate"]


def test_unknown_well_known_path_is_not_served_by_the_api(running, idp):
    assert running.get("/.well-known/other").status_code == 404
    assert running.get("/.well-known/oauth-protected-resource/other").status_code == 404


def test_discovery_flow_401_challenge_to_metadata(running, idp):
    import re

    challenge = running.post("/api/mcp", json=INIT, headers=HEADERS)
    assert challenge.status_code == 401
    url = re.fullmatch(r'Bearer resource_metadata="([^"]+)"', challenge.headers["www-authenticate"]).group(1)
    assert url == ROOT
    document = running.get(url.removeprefix("http://localhost")).json()
    assert document["resource"] == "http://localhost/api/mcp"
    assert document["authorization_servers"] == [ISSUER]
    # invalid token challenge carries the same URL
    bad = running.post("/api/mcp", json=INIT, headers=bearer("nope"))
    assert bad.headers["www-authenticate"] == f'Bearer error="invalid_token", resource_metadata="{ROOT}"'


def test_token_with_resource_url_audience_is_accepted_but_other_audience_is_not():
    from app.config import Settings

    s = Settings.from_env({"PUBLIC_BASE_URL": "http://localhost", "OIDC_CLIENT_ID": "ph", "AUTH_ENABLED": "false"})
    assert auth.audience_matches({"aud": ["http://localhost/api/mcp"]}, s)
    assert not auth.audience_matches({"aud": "http://localhost/api"}, s)
    assert not auth.audience_matches({"aud": "http://localhost/api/mcp/"}, s)
    assert not auth.audience_matches({"aud": "http://evil/api/mcp"}, s)
