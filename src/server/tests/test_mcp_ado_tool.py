"""Unit tests for the `ado_fetch_backlog` MCP tool: same result as
`POST /api/ado/backlog` for the same fake Azure DevOps, ToolError messages and
a PAT that never leaves the server."""

import base64
import json
import logging
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from ado_fakes import PROJECT_NAME, FakeAdo, mock_http_client, synthetic_backlog, work_item
from app.api.ado_routes import get_ado_http_client
from app.config import Settings, get_settings
from app.main import app
from app.mcp_server import ado_tools, deps, projects
from app.mcp_server.errors import UNEXPECTED_ERROR
from app.services import ado_backlog
from app.services.ado_backlog import SCOPE_REQUIRED
from app.services.ado_client import PAT_REJECTED, UNEXPECTED_RESPONSE
from mcp_credentials import saved_projects
from mcp_helpers import call, failure, ok, wire

PAT = "SeCrEt-pat-ZZ9-0123456789abcdef"
CLOUD_URL = "https://dev.azure.com/contoso/Fabrikam%20Plant"
SETTINGS = Settings(
    ado_allowed_hosts=("dev.azure.com",), ado_timeout_seconds=5.0, ado_description_max_chars=10
)
ARGS = {"projectName": PROJECT_NAME, "scopeType": "area", "scopePath": f"{PROJECT_NAME}\\Team A"}
REST_ARGS = {"source": "cloud", "projectUrl": CLOUD_URL, "pat": PAT, "scopeType": "area", "scopePath": ARGS["scopePath"]}
SAVED = [(PROJECT_NAME, CLOUD_URL, PAT)]
SECRETS = (PAT, base64.b64encode(f":{PAT}".encode()).decode())


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(ado_tools, "get_settings", lambda: SETTINGS)
    monkeypatch.setattr(ado_backlog, "_utc_now", lambda: datetime(2026, 10, 23, 10, 0, 0, tzinfo=timezone.utc))


def use(handler, *, user: int | None = 1, saved: list[tuple[str, str, str]] | None = None):
    """Serve fake ADO to the tool through the `deps` seam, as `user` (None =
    authentication disabled) with `saved` projects (default: the Fabrikam one)."""

    @asynccontextmanager
    async def provider():
        async with mock_http_client(handler) as http:
            yield http

    stack = ExitStack()
    stack.enter_context(saved_projects(SETTINGS, SAVED if saved is None else saved, user=user))
    stack.enter_context(deps.override_providers(ado_client=provider))
    return stack


def assert_no_pat(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text


def test_same_json_as_the_rest_route_including_a_truncated_description():
    fake = FakeAdo(work_items=[*synthetic_backlog(), work_item(107, "Feature", "Long", "Team A", description="<p>" + "x" * 50 + "</p>")])
    with use(fake):
        tool = ok("ado_fetch_backlog", ARGS)

    async def http_client():
        async with mock_http_client(fake) as http:
            yield http

    app.dependency_overrides[get_ado_http_client] = http_client
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    try:
        rest = TestClient(app).post("/api/ado/backlog", json=REST_ARGS)
    finally:
        app.dependency_overrides.clear()
    assert rest.status_code == 200
    assert tool == rest.json()
    long_item = next(i for i in tool["workItems"] if i["id"] == 107)
    assert long_item["description"].endswith("…") and len(long_item["description"]) <= 11
    assert set(tool) == {"project", "projectUrl", "scope", "fetchedAt", "workItems", "iterations", "warnings"}


def test_success_result_and_logs_have_no_pat(caplog):
    caplog.set_level(logging.DEBUG)
    with use(FakeAdo()):
        result = call("ado_fetch_backlog", ARGS)
    assert not result.is_error
    assert_no_pat(wire(result))
    assert_no_pat(caplog.text)


def test_field_errors_use_the_existing_messages():
    fake = FakeAdo()
    with use(fake):
        text = failure("ado_fetch_backlog", {"projectName": " ", "scopeType": "x", "scopePath": ""})
        assert "projectName: is required" in text and SCOPE_REQUIRED in text
        assert "projectName: is required" in failure("ado_fetch_backlog", {"scopeType": "area", "scopePath": "a"})
        assert "scopePath: must be a string" in failure(
            "ado_fetch_backlog", {"projectName": "x", "scopeType": "area", "scopePath": 5}
        )
    assert fake.requests == []


def test_the_project_name_is_matched_case_insensitively():
    with use(FakeAdo()):
        result = ok("ado_fetch_backlog", {**ARGS, "projectName": f" {PROJECT_NAME.lower()} "})
    assert result["project"]["name"] == PROJECT_NAME


def test_an_unknown_project_lists_the_saved_names_and_calls_nothing():
    fake = FakeAdo()
    with use(fake, saved=[("Zeta", "https://dev.azure.com/o/Zeta", "p"), (PROJECT_NAME, CLOUD_URL, PAT)]):
        text = failure("ado_fetch_backlog", {**ARGS, "projectName": "Nope"})
    assert "'Nope' is not saved" in text and "'Fabrikam Plant', 'Zeta'" in text
    assert fake.requests == []
    assert_no_pat(text)


def test_no_saved_projects_says_so_and_points_to_settings():
    with use(FakeAdo(), saved=[]):
        text = failure("ado_fetch_backlog", ARGS)
    assert "No Azure DevOps projects are saved" in text and "Settings" in text


def test_authentication_disabled_is_a_clear_error():
    fake = FakeAdo()
    with use(fake, user=None):
        assert projects.AUTH_REQUIRED in failure("ado_fetch_backlog", ARGS)
    assert fake.requests == []


def test_the_saved_pat_is_sent_to_ado_and_a_stray_pat_argument_is_ignored():
    fake = FakeAdo()
    with use(fake):
        ok("ado_fetch_backlog", {**ARGS, "pat": "other-pat"})
    expected = "Basic " + base64.b64encode(f":{PAT}".encode()).decode()
    assert fake.requests and all(r.headers["authorization"] == expected for r in fake.requests)


def test_disallowed_host_is_refused_before_any_request():
    fake = FakeAdo()
    with use(fake, saved=[(PROJECT_NAME, "https://evil.example.com/org/Proj", PAT)]):
        text = failure("ado_fetch_backlog", ARGS)
    assert "evil.example.com" in text or "allowed" in text.lower()
    assert fake.requests == []


@pytest.mark.parametrize("kind", ["401", "403", "203", "302", "404", "500", "502", "non_json", "timeout", "connect"])
def test_ado_failures_become_tool_errors_without_the_pat(kind, caplog):
    caplog.set_level(logging.DEBUG)
    with use(FakeAdo(failures={"any": kind})):
        result = call("ado_fetch_backlog", ARGS)
    assert result.is_error
    assert UNEXPECTED_ERROR not in wire(result)
    assert_no_pat(wire(result))
    assert_no_pat(caplog.text)


def test_rejected_pat_message_is_the_existing_one():
    with use(FakeAdo(failures={"any": "401"})):
        assert PAT_REJECTED in failure("ado_fetch_backlog", ARGS)


@pytest.mark.parametrize("pat", ["bad\x01pat"])
def test_a_saved_pat_that_can_never_be_valid_is_rejected_without_a_request(pat):
    fake = FakeAdo()
    with use(fake, saved=[(PROJECT_NAME, CLOUD_URL, pat)]):
        result = call("ado_fetch_backlog", ARGS)
    assert result.is_error
    assert fake.requests == []
    assert pat not in wire(result)


@pytest.mark.parametrize("exc", [UnicodeError("boom"), RecursionError()])
def test_unicode_and_recursion_errors_map_to_unexpected_response(exc, monkeypatch, caplog):
    async def explode(*args, **kwargs):
        raise exc

    monkeypatch.setattr(ado_tools, "fetch_backlog", explode)
    with use(FakeAdo()):
        result = call("ado_fetch_backlog", ARGS)
    assert result.is_error and UNEXPECTED_RESPONSE in wire(result)
    assert_no_pat(wire(result))


def test_an_unexpected_error_is_generic_and_logs_no_secret(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    async def explode(*args, **kwargs):
        raise RuntimeError(f"leaked {PAT}")

    monkeypatch.setattr(ado_tools, "fetch_backlog", explode)
    with use(FakeAdo()):
        result = call("ado_fetch_backlog", ARGS)
    assert result.is_error and UNEXPECTED_ERROR in wire(result)
    assert_no_pat(wire(result))
    assert_no_pat(caplog.text)
    assert "RuntimeError" in caplog.text


def test_tool_schema_takes_a_project_name_and_no_pat():
    from mcp_helpers import run_client

    tool = next(t for t in run_client(lambda c: c.list_tools()).tools if t.name == "ado_fetch_backlog")
    assert set(tool.input_schema["required"]) == {"projectName", "scopeType", "scopePath"}
    assert set(tool.input_schema["properties"]) == {"projectName", "scopeType", "scopePath"}
    assert "PAT argument" in tool.description
