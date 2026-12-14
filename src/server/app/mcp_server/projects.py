"""Saved Azure DevOps projects for the MCP tools (specs/mcp_server.md). The
tools take a project *name*; the connection (project URL, source) and the PAT
come from the signed-in user's saved credentials (`AdoCredential`). The PAT is
a `SecretStr` until the Azure DevOps client is built and is never logged,
stored or returned."""

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import SecretStr

from app.config import get_settings
from app.mcp_server import deps
from app.services.credentials import (
    CredentialsUnavailableError,
    ProjectNotSavedError,
    StoredPatUnreadableError,
    find_pat,
    list_credentials,
    not_saved_message,
    resolve_project,
)

AUTH_REQUIRED = (
    "Saved Azure DevOps projects need a signed-in user, but authentication is disabled on this server. "
    "Enable authentication and add the project in Settings."
)


def _user_id() -> int:
    user_id = deps.current_user_id()
    if user_id is None:
        raise ToolError(AUTH_REQUIRED)
    return user_id


async def resolve_connection(project_name: str, scope_type: str, scope_path: str) -> tuple[dict[str, str], SecretStr]:
    """The `{source, projectUrl, scopeType, scopePath}` connection of the saved
    project called `project_name` (case-insensitive) and its PAT.

    Raises:
        ToolError: no signed-in user, project not saved (listing the saved
            names) or the stored PAT unusable.
    """
    user_id = _user_id()
    try:
        async with deps.db_session() as session:
            resolved = await resolve_project(session, get_settings(), user_id, project_name)
    except (ProjectNotSavedError, CredentialsUnavailableError, StoredPatUnreadableError) as exc:
        raise ToolError(str(exc)) from None
    connection = {
        "source": resolved.source,
        "projectUrl": resolved.project_url,
        "scopeType": scope_type,
        "scopePath": scope_path,
    }
    return connection, resolved.pat


async def pat_for_stored_connection(connection: dict[str, str], stored_project_name: str) -> SecretStr:
    """The PAT the user saved for the stored plan's project URL.

    Raises:
        ToolError: no signed-in user, no saved credential for that URL (the
            message names the plan's project and lists the saved ones) or the
            stored PAT unusable.
    """
    user_id = _user_id()
    settings = get_settings()
    try:
        async with deps.db_session() as session:
            pat = await find_pat(session, settings, user_id, connection["projectUrl"])
            names = [] if pat is not None else [r.project_name for r in await list_credentials(session, user_id)]
    except (CredentialsUnavailableError, StoredPatUnreadableError) as exc:
        raise ToolError(str(exc)) from None
    if pat is None:
        raise ToolError(
            not_saved_message(names, f"The plan's Azure DevOps project '{stored_project_name}' is not saved for you.")
        )
    return SecretStr(pat)
