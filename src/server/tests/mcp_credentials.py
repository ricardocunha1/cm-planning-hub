"""Saved Azure DevOps projects for the MCP tool unit tests: replaces the
credential lookups with in-memory rows (PATs really Fernet-encrypted), so no
database is needed."""

import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager
from unittest import mock

from cryptography.fernet import Fernet

from app.config import Settings
from app.mcp_server import deps, projects
from app.models import AdoCredential
from app.services import credentials

KEY = Fernet.generate_key().decode()


@contextmanager
def saved_projects(
    settings: Settings, entries: list[tuple[str, str, str]], *, user: int | None = 1
) -> Iterator[None]:
    """Make `entries` ([(project name, project URL, PAT)]) the signed-in user's
    saved projects, bind `user` (None = authentication disabled) and use
    `settings` with a valid encryption key."""
    keyed = dataclasses.replace(settings, pat_encryption_key=KEY)
    rows = [
        AdoCredential(
            id=i, user_id=1, project_name=name, project_url=url, pat_encrypted=credentials.encrypt_pat(keyed, pat)
        )
        for i, (name, url, pat) in enumerate(entries, start=1)
    ]
    rows.sort(key=lambda r: (r.project_name.lower(), r.id))

    async def list_credentials(session, user_id):
        return list(rows)

    async def find_pat(session, settings_, user_id, project_url):
        row = next((r for r in rows if r.project_url.lower() == project_url.lower()), None)
        return None if row is None else credentials.decrypt_pat(settings_, row.pat_encrypted)

    with (
        mock.patch.object(credentials, "list_credentials", list_credentials),
        mock.patch.object(projects, "list_credentials", list_credentials),
        mock.patch.object(projects, "find_pat", find_pat),
        mock.patch.object(projects, "get_settings", lambda: keyed),
        deps.bind_user(user),
    ):
        yield


@contextmanager
def saved_projects_over_http(
    monkeypatch, settings: Settings, entries: list[tuple[str, str, str]]
) -> Iterator[None]:
    """Like `saved_projects` for tests that call the tools over HTTP with
    authentication disabled: the request context cannot be bound from the test,
    so the tools' user lookup for saved projects answers a fixed user. Plans
    are still stored with no owner."""
    monkeypatch.setattr(projects, "_user_id", lambda: 1)
    with saved_projects(settings, entries, user=None):
        yield
