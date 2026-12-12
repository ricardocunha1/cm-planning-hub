"""Test seam for the MCP tools. FastAPI dependencies and
`app.dependency_overrides` don't reach them, so tools get their database
session and Azure DevOps HTTP client from these providers, which tests replace
through `override_providers`."""

from collections.abc import AsyncIterator, Callable, Iterator
from contextvars import ContextVar
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_sessionmaker
from app.services.ado_http import ado_http_client

SessionProvider = Callable[[], AbstractAsyncContextManager[AsyncSession]]
AdoClientProvider = Callable[[], AbstractAsyncContextManager[httpx.AsyncClient]]
# Returns the verifier for the settings, or None for the default one.
VerifierProvider = Callable[[Settings], Any]


@asynccontextmanager
async def _default_session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        yield session


@asynccontextmanager
async def _default_ado_client() -> AsyncIterator[httpx.AsyncClient]:
    async with ado_http_client(get_settings()) as client:
        yield client


_current_user: ContextVar[int | None] = ContextVar("mcp_current_user", default=None)
_verifier_provider: VerifierProvider = lambda settings: None
_session_provider: SessionProvider = _default_session
_ado_client_provider: AdoClientProvider = _default_ado_client


def db_session() -> AbstractAsyncContextManager[AsyncSession]:
    """Use in tools: `async with db_session() as session: ...`."""
    return _session_provider()


def ado_http() -> AbstractAsyncContextManager[httpx.AsyncClient]:
    """Use in tools: `async with ado_http() as http: ...`."""
    return _ado_client_provider()


def token_verifier(settings: Settings) -> Any:
    """The test-supplied token verifier, or None to use the default."""
    return _verifier_provider(settings)


def current_user_id() -> int | None:
    """The authenticated user's id (set by `McpAuthMiddleware`), or None when
    authentication is off. Tools pass it as `owner_id` to `app.services.plans`."""
    return _current_user.get()


@contextmanager
def bind_user(user_id: int | None) -> Iterator[None]:
    """Make `user_id` the current user for the duration of the block."""
    token = _current_user.set(user_id)
    try:
        yield
    finally:
        _current_user.reset(token)


@contextmanager
def override_providers(
    session: SessionProvider | None = None,
    ado_client: AdoClientProvider | None = None,
    verifier: VerifierProvider | None = None,
) -> Iterator[None]:
    """Replace the providers for the duration of the block (tests only)."""
    global _session_provider, _ado_client_provider, _verifier_provider
    previous = (_session_provider, _ado_client_provider, _verifier_provider)
    _session_provider = session or _session_provider
    _ado_client_provider = ado_client or _ado_client_provider
    _verifier_provider = verifier or _verifier_provider
    try:
        yield
    finally:
        _session_provider, _ado_client_provider, _verifier_provider = previous
