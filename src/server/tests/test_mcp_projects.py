"""Unit tests for resolving a saved Azure DevOps project name to the
connection and PAT (`services/credentials`, `mcp_server/projects`), with
in-memory credentials (no database)."""

import asyncio
import base64

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from app.config import Settings, is_valid_fernet_key
from app.mcp_server import projects
from app.services import credentials
from app.services.credentials import ProjectNotSavedError, resolve_project, source_for_url
from mcp_credentials import KEY, saved_projects

PAT = "SeCrEt-pat-ZZ9-0123456789abcdef"
CLOUD = "https://dev.azure.com/contoso/Alpha"
ONPREM = "https://tfs.example.com/tfs/Coll/Beta"
SETTINGS = Settings(ado_allowed_hosts=("dev.azure.com", "tfs.example.com"), ado_timeout_seconds=5.0)
SAVED = [("Alpha", CLOUD, PAT), ("Beta", ONPREM, "other-pat")]


def run(coro):
    return asyncio.run(coro)


def test_source_is_cloud_for_cloud_urls_and_onprem_otherwise():
    hosts = SETTINGS.ado_allowed_hosts
    assert source_for_url(CLOUD, hosts) == "cloud"
    assert source_for_url(ONPREM, hosts) == "onprem"
    assert source_for_url("https://evil.example.com/o/P", hosts) == "onprem"  # not allowed: left to the URL check


def test_not_saved_message_lists_names_or_says_none():
    assert credentials.not_saved_message(["A", "B"], "X is not saved.") == "X is not saved. Your saved projects: 'A', 'B'."
    message = credentials.not_saved_message([], "X is not saved.")
    assert message.startswith("X is not saved.") and "Settings" in message


@pytest.mark.parametrize("name", ["Alpha", "ALPHA", "  alpha "])
def test_resolve_project_is_case_insensitive_and_derives_the_source(name):
    with saved_projects(SETTINGS, SAVED):
        resolved = run(resolve_project(None, projects.get_settings(), 1, name))
    assert (resolved.project_url, resolved.source) == (CLOUD, "cloud")
    assert resolved.pat.get_secret_value() == PAT
    assert PAT not in repr(resolved)


def test_resolve_project_onprem_source():
    with saved_projects(SETTINGS, SAVED):
        resolved = run(resolve_project(None, projects.get_settings(), 1, "beta"))
    assert resolved.source == "onprem" and resolved.pat.get_secret_value() == "other-pat"


def test_resolve_project_not_found_lists_saved_names():
    with saved_projects(SETTINGS, SAVED):
        with pytest.raises(ProjectNotSavedError) as error:
            run(resolve_project(None, projects.get_settings(), 1, "Gamma"))
    text = str(error.value)
    assert "'Gamma'" in text and "'Alpha', 'Beta'" in text and PAT not in text


def test_resolve_project_with_duplicate_names_takes_the_first_by_ordering():
    saved = [("Alpha", CLOUD, "first"), ("alpha", "https://dev.azure.com/contoso/Other", "second")]
    with saved_projects(SETTINGS, saved):
        resolved = run(resolve_project(None, projects.get_settings(), 1, "ALPHA"))
    assert resolved.pat.get_secret_value() == "first"


def test_resolve_project_with_an_unusable_key_raises_credentials_unavailable():
    with saved_projects(SETTINGS, SAVED):
        with pytest.raises(credentials.CredentialsUnavailableError):
            run(resolve_project(None, Settings(ado_allowed_hosts=("dev.azure.com",), ado_timeout_seconds=5.0), 1, "Alpha"))


def test_tool_helpers_need_a_signed_in_user():
    with saved_projects(SETTINGS, SAVED, user=None):
        with pytest.raises(ToolError, match="signed-in user"):
            run(projects.resolve_connection("Alpha", "area", "Alpha"))
        with pytest.raises(ToolError, match="signed-in user"):
            run(projects.pat_for_stored_connection({"projectUrl": CLOUD}, "Alpha"))


def test_resolve_connection_returns_the_connection_without_the_pat():
    with saved_projects(SETTINGS, SAVED):
        connection, pat = run(projects.resolve_connection("alpha", "iteration", "Alpha\\Sprint 1"))
    assert connection == {"source": "cloud", "projectUrl": CLOUD, "scopeType": "iteration", "scopePath": "Alpha\\Sprint 1"}
    assert pat.get_secret_value() == PAT and PAT not in repr(pat)


def test_resolve_connection_errors_have_no_pat():
    with saved_projects(SETTINGS, SAVED):
        with pytest.raises(ToolError) as error:
            run(projects.resolve_connection("Nope", "area", "x"))
    assert "'Alpha', 'Beta'" in str(error.value)
    assert PAT not in str(error.value) and base64.b64encode(f":{PAT}".encode()).decode() not in str(error.value)


def test_pat_for_stored_connection_matches_by_url_and_errors_name_the_plan_project():
    with saved_projects(SETTINGS, SAVED):
        assert run(projects.pat_for_stored_connection({"projectUrl": ONPREM}, "Beta")).get_secret_value() == "other-pat"
        with pytest.raises(ToolError) as error:
            run(projects.pat_for_stored_connection({"projectUrl": "https://dev.azure.com/x/Gone"}, "Gone"))
    assert "'Gone' is not saved" in str(error.value) and "'Alpha', 'Beta'" in str(error.value)


def test_unreadable_stored_pat_is_a_tool_error_without_secrets(monkeypatch):
    def broken(settings, token):
        raise credentials.StoredPatUnreadableError(credentials.STORED_PAT_UNREADABLE)

    with saved_projects(SETTINGS, SAVED):
        monkeypatch.setattr(credentials, "decrypt_pat", broken)
        with pytest.raises(ToolError, match="cannot be read"):
            run(projects.resolve_connection("Alpha", "area", "x"))
        with pytest.raises(ToolError, match="cannot be read"):
            run(projects.pat_for_stored_connection({"projectUrl": CLOUD}, "Alpha"))


def test_key_constant_is_a_valid_fernet_key():
    assert is_valid_fernet_key(KEY)
