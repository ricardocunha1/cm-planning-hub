"""MCP saved-project lookup against a real PostgreSQL (integration): owner
scoping, case-insensitive match, source derivation, error listing, no PAT leak."""

import asyncio
import dataclasses

import pytest
from cryptography.fernet import Fernet
from mcp.server.mcpserver.exceptions import ToolError

from app.config import get_settings
from app.mcp_server import deps, projects
from app.services import credentials
from db_helpers import run_sql
from mcp_helpers import db_provider

pytestmark = pytest.mark.db

CLOUD = "https://dev.azure.com/contoso/Fabrikam"
PAT_ANA = "ana-secret-PAT-1234"
PAT_BEN = "ben-secret-PAT-5678"


@pytest.fixture()
def two_users(clean_db, monkeypatch):
    keyed = dataclasses.replace(get_settings(), pat_encryption_key=Fernet.generate_key().decode())
    monkeypatch.setattr(projects, "get_settings", lambda: keyed)
    run_sql(clean_db, "INSERT INTO users (sub, email, name) VALUES ('ben', 'ben@example.com', 'Ben')")

    async def seed():
        async with db_provider(clean_db)() as session:
            await credentials.create_credential(session, keyed, 1, "Fabrikam", CLOUD, PAT_ANA)
            await credentials.create_credential(session, keyed, 2, "Benland", CLOUD + "Ben", PAT_BEN)

    asyncio.run(seed())
    with deps.override_providers(session=db_provider(clean_db)):
        yield


def resolve(user, name):
    async def go():
        with deps.bind_user(user):
            return await projects.resolve_connection(name, "area", "Fabrikam")

    return asyncio.run(go())


def test_resolves_case_insensitively_for_the_owner(two_users):
    connection, pat = resolve(1, "  fABRIKAM ")
    assert connection["projectUrl"] == CLOUD and connection["source"] == "cloud"
    assert pat.get_secret_value() == PAT_ANA
    assert PAT_ANA not in repr(pat) and PAT_ANA not in str(connection)


def test_another_users_project_is_not_found_and_not_listed(two_users):
    with pytest.raises(ToolError) as exc:
        resolve(2, "Fabrikam")
    text = str(exc.value)
    assert "'Benland'" in text and "Fabrikam'" not in text.split("Your saved projects")[1]
    assert PAT_ANA not in text and PAT_BEN not in text


def test_pat_for_stored_connection_is_owner_scoped(two_users):
    async def go(user):
        with deps.bind_user(user):
            return await projects.pat_for_stored_connection({"projectUrl": CLOUD}, "Fabrikam")

    assert asyncio.run(go(1)).get_secret_value() == PAT_ANA
    with pytest.raises(ToolError) as exc:
        asyncio.run(go(2))
    assert "Benland" in str(exc.value) and PAT_ANA not in str(exc.value)
