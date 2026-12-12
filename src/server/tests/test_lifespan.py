"""Startup/shutdown behaviour of the app. No database needed: the app is
started with `with TestClient(app)`, which (unlike the plain `TestClient(app)`
used elsewhere) runs the lifespan."""
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app


@pytest.fixture()
def env(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("AUTH_ENABLED", "false")  # no OIDC credentials in tests
    yield monkeypatch
    get_settings.cache_clear()


def test_lifespan_without_migration_starts_and_serves_health(env):
    env.setenv("DB_MIGRATE_ON_STARTUP", "false")
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200


def test_lifespan_fails_when_database_unreachable(env):
    env.setenv("DB_MIGRATE_ON_STARTUP", "true")
    env.setenv("DB_HOST", "127.0.0.1")
    env.setenv("DB_PORT", "1")
    env.setenv("DB_STARTUP_TIMEOUT_SECONDS", "0.2")
    env.setattr("app.db.RETRY_DELAY_SECONDS", 0.05)
    with pytest.raises(Exception):
        with TestClient(app):
            pass


MCP_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def test_lifespan_can_run_twice_on_the_same_app(env):
    env.setenv("DB_MIGRATE_ON_STARTUP", "false")
    for _ in range(2):
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200


def test_mcp_initialize_answers_200_without_redirect(env):
    env.setenv("DB_MIGRATE_ON_STARTUP", "false")
    with TestClient(app, base_url="http://localhost") as client:
        response = client.post("/api/mcp", json=MCP_INITIALIZE, headers=MCP_HEADERS, follow_redirects=False)
    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "Planning Hub Release Plan"
    assert "get_release_plan_schema" in response.json()["result"]["instructions"]


def test_mcp_refuses_a_host_that_is_not_allowed(env):
    env.setenv("DB_MIGRATE_ON_STARTUP", "false")
    with TestClient(app, base_url="http://evil.example") as client:
        response = client.post("/api/mcp", json=MCP_INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == 421


def test_mcp_without_lifespan_answers_503():
    assert TestClient(app).post("/api/mcp", json=MCP_INITIALIZE, headers=MCP_HEADERS).status_code == 503


def test_lifespan_refuses_to_start_when_auth_secrets_are_missing(env):
    env.setenv("DB_MIGRATE_ON_STARTUP", "false")
    env.setenv("AUTH_ENABLED", "true")
    for name in ("OIDC_CLIENT_ID", "OIDC_METADATA_URL", "OIDC_CLIENT_SECRET", "SESSION_SECRET", "PAT_ENCRYPTION_KEY", "PUBLIC_BASE_URL"):
        env.delenv(name, raising=False)
    with pytest.raises(RuntimeError, match="OIDC_CLIENT_ID is required"):
        with TestClient(app):
            pass


def test_lifespan_refuses_to_start_without_the_oidc_metadata_url(env):
    env.setenv("DB_MIGRATE_ON_STARTUP", "false")
    env.setenv("AUTH_ENABLED", "true")
    env.setenv("OIDC_CLIENT_ID", "env-auth")
    env.setenv("OIDC_METADATA_URL", "  ")
    env.setenv("SESSION_SECRET", "s" * 32)
    env.setenv("PAT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    env.setenv("PUBLIC_BASE_URL", "http://localhost:8080")
    with pytest.raises(RuntimeError, match="OIDC_METADATA_URL is required when AUTH_ENABLED is true"):
        with TestClient(app):
            pass


def test_lifespan_starts_with_auth_fully_configured(env):
    env.setenv("DB_MIGRATE_ON_STARTUP", "false")
    env.setenv("AUTH_ENABLED", "true")
    env.setenv("OIDC_CLIENT_ID", "env-auth")
    env.setenv("OIDC_METADATA_URL", "https://idp.example.com/.well-known/openid-configuration")
    env.setenv("SESSION_SECRET", "s" * 32)
    env.setenv("PAT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    env.setenv("PUBLIC_BASE_URL", "http://localhost:8080")
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200


def _enable_auth(env) -> None:
    env.setenv("DB_MIGRATE_ON_STARTUP", "false")
    env.setenv("AUTH_ENABLED", "true")
    env.setenv("OIDC_CLIENT_ID", "env-auth")
    env.setenv("OIDC_METADATA_URL", "https://idp.example.com/.well-known/openid-configuration")
    env.setenv("SESSION_SECRET", "s" * 32)
    env.setenv("PAT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    env.setenv("PUBLIC_BASE_URL", "http://localhost:8080")


def test_mcp_requires_a_bearer_token_when_auth_is_enabled(env):
    _enable_auth(env)
    with TestClient(app, base_url="http://localhost") as client:
        response = client.post("/api/mcp", json=MCP_INITIALIZE, headers=MCP_HEADERS, follow_redirects=False)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == (
        'Bearer resource_metadata="http://localhost:8080/.well-known/oauth-protected-resource"'
    )
    assert response.json() == {"errors": ["Authentication required."]}
    assert "set-cookie" not in response.headers


def test_mcp_accepts_a_verified_bearer_token_when_auth_is_enabled(env):
    from app.mcp_server import deps

    class AcceptAll:
        async def verify(self, token):
            return {"sub": "u1", "email": "a@b.c"}

    async def upsert(session, profile):
        return SimpleNamespace(id=5)

    _enable_auth(env)
    env.setattr("app.mcp_server.auth.upsert_user", upsert)
    env.setattr(deps, "_session_provider", lambda: _NullSession())
    headers = {**MCP_HEADERS, "Authorization": "Bearer t"}
    with deps.override_providers(verifier=lambda settings: AcceptAll()):
        with TestClient(app, base_url="http://localhost") as client:
            response = client.post("/api/mcp", json=MCP_INITIALIZE, headers=headers, follow_redirects=False)
    assert response.status_code == 200
    assert "set-cookie" not in response.headers


class _NullSession:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *exc):
        return False


def test_lifespan_refuses_to_start_with_an_invalid_pat_encryption_key(env):
    env.setenv("DB_MIGRATE_ON_STARTUP", "false")
    env.setenv("AUTH_ENABLED", "true")
    env.setenv("OIDC_CLIENT_ID", "env-auth")
    env.setenv("OIDC_METADATA_URL", "https://idp.example.com/.well-known/openid-configuration")
    env.setenv("SESSION_SECRET", "s" * 32)
    env.setenv("PUBLIC_BASE_URL", "http://localhost:8080")
    env.setenv("PAT_ENCRYPTION_KEY", "not-a-fernet-key")
    with pytest.raises(RuntimeError, match="PAT_ENCRYPTION_KEY must be a valid Fernet key"):
        with TestClient(app):
            pass
