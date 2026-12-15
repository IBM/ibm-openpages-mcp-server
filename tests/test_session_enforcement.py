"""
Tests for session enforcement on the remote HTTP transport.

In user-auth mode every request other than `initialize` must carry a session that
`initialize` created after the connect-time access check passed. An old
SSE-transport `connection_id` counts only once `initialize` has linked it to a session.
"""

import asyncio
import os

import httpx
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

# The settings singleton is built on first import and needs OpenPages config.
# Placeholders fill missing values for these imports only; os.environ is restored after.
_PLACEHOLDER_ENV = {
    "OPENPAGES_BASE_URL": "https://op.example.com",
    "OPENPAGES_AUTHENTICATION_TYPE": "basic",
    "OPENPAGES_USERNAME": "svc",
    "OPENPAGES_PASSWORD": "pw",  # pragma: allowlist secret
    "OPENPAGES_INSTANCE_NAME": "inst",
}
with patch.dict(os.environ, {k: v for k, v in _PLACEHOLDER_ENV.items() if k not in os.environ}):
    import src.app.mcp.remote.server_instance as server_instance
    from src.app.auth.providers import PassthroughTokenProvider
    from src.app.auth.service import AuthResult
    from src.app.mcp.remote import http_router

AUTH = {"Authorization": "Bearer any-value"}


def _clear_state():
    http_router._active_sessions.clear()
    http_router._sse_connection_queues.clear()
    http_router._session_to_connection.clear()


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://op.example.com/opgrc/api/v2/types")
    response = httpx.Response(status_code=status, request=request)
    return httpx.HTTPStatusError(f"{status}", request=request, response=response)


def _init_payload():
    return {"jsonrpc": "2.0", "id": "1", "method": "initialize", "params": {}}


def _read_schema_payload():
    return {
        "jsonrpc": "2.0",
        "id": "2",
        "method": "resources/read",
        "params": {"uri": "openpages://schema/SOXIssue"},
    }


def _notification_payload():
    return {"jsonrpc": "2.0", "method": "notifications/initialized"}


def _open_sse_connection(conn_id: str = "conn-1") -> str:
    # What GET /mcp registers before it starts streaming.
    http_router._sse_connection_queues[conn_id] = asyncio.Queue()
    return conn_id


def _make_idle(session_id: str):
    # Last used long before MCP_SESSION_TTL.
    created_at, _ = http_router._active_sessions[session_id]
    http_router._active_sessions[session_id] = (created_at, 0.0)


def _run_cleanup_pass(monkeypatch):
    """Let the real TTL cleanup task run a few loop turns, then stop it."""
    monkeypatch.setattr(http_router._app_settings, "MCP_SESSION_CLEANUP_INTERVAL", 0, raising=False)

    async def _run():
        task = asyncio.create_task(http_router.cleanup_expired_sessions())
        for _ in range(10):
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(_run())


@pytest.fixture
def mcp_client(monkeypatch):
    """/mcp router in user-auth mode with the connect-time check on and a faked server.

    MCP_SESSION_ENFORCEMENT stays false: the connect-time check alone must enforce sessions.
    """
    monkeypatch.setattr(http_router._app_settings, "OPENPAGES_AUTH_MODE", "user", raising=False)
    monkeypatch.setattr(http_router._app_settings, "MCP_VERIFY_ACCESS_ON_CONNECT", True, raising=False)
    monkeypatch.setattr(http_router._app_settings, "MCP_SESSION_ENFORCEMENT", False, raising=False)
    _clear_state()

    server = MagicMock()
    result = AuthResult("Bearer resolved", PassthroughTokenProvider("Bearer resolved"))
    server.auth_service.resolve_for_request = AsyncMock(return_value=result)
    server.client.verify_access = AsyncMock(return_value=True)
    server.run_streamable_http = AsyncMock(return_value={"jsonrpc": "2.0", "id": "1", "result": {}})
    monkeypatch.setattr(server_instance, "get_server", lambda: server)

    app = FastAPI()
    app.include_router(http_router.router)
    yield TestClient(app, raise_server_exceptions=False), server
    _clear_state()


class TestSessionHeader:
    def test_missing_session_rejected_before_any_session_exists(self, mcp_client):
        client, server = mcp_client
        resp = client.post("/mcp", headers=AUTH, json=_read_schema_payload())
        assert resp.status_code == 400
        server.run_streamable_http.assert_not_called()

    def test_missing_session_rejected_after_sessions_exist(self, mcp_client):
        client, server = mcp_client
        assert client.post("/mcp", headers=AUTH, json=_init_payload()).status_code == 200
        server.run_streamable_http.reset_mock()
        resp = client.post("/mcp", headers=AUTH, json=_read_schema_payload())
        assert resp.status_code == 400
        server.run_streamable_http.assert_not_called()

    def test_valid_session_is_served(self, mcp_client):
        client, server = mcp_client
        session_id = client.post("/mcp", headers=AUTH, json=_init_payload()).headers["Mcp-Session-Id"]
        resp = client.post(
            "/mcp", headers={**AUTH, "Mcp-Session-Id": session_id}, json=_read_schema_payload()
        )
        assert resp.status_code == 200
        assert server.run_streamable_http.await_count == 2

    def test_not_required_with_server_credentials(self, mcp_client, monkeypatch):
        client, server = mcp_client
        monkeypatch.setattr(http_router._app_settings, "OPENPAGES_AUTH_MODE", "server", raising=False)
        resp = client.post("/mcp", json=_read_schema_payload())
        assert resp.status_code == 200
        server.run_streamable_http.assert_awaited_once()

    def test_not_required_when_connect_check_is_off(self, mcp_client, monkeypatch):
        client, server = mcp_client
        monkeypatch.setattr(http_router._app_settings, "MCP_VERIFY_ACCESS_ON_CONNECT", False, raising=False)
        resp = client.post("/mcp", headers=AUTH, json=_read_schema_payload())
        assert resp.status_code == 200
        server.run_streamable_http.assert_awaited_once()

    def test_unknown_session_returns_404(self, mcp_client):
        client, server = mcp_client
        resp = client.post(
            "/mcp", headers={**AUTH, "Mcp-Session-Id": "no-such-session"}, json=_read_schema_payload()
        )
        assert resp.status_code == 404
        server.run_streamable_http.assert_not_called()

    def test_expired_session_returns_404(self, mcp_client, monkeypatch):
        client, server = mcp_client
        session_id = client.post("/mcp", headers=AUTH, json=_init_payload()).headers["Mcp-Session-Id"]
        _make_idle(session_id)
        _run_cleanup_pass(monkeypatch)
        server.run_streamable_http.reset_mock()
        resp = client.post(
            "/mcp", headers={**AUTH, "Mcp-Session-Id": session_id}, json=_read_schema_payload()
        )
        assert resp.status_code == 404
        server.run_streamable_http.assert_not_called()

    def test_initialized_notification_without_session_rejected(self, mcp_client):
        client, server = mcp_client
        resp = client.post("/mcp", headers=AUTH, json=_notification_payload())
        assert resp.status_code == 400
        server.run_streamable_http.assert_not_called()

    def test_initialized_notification_with_session_accepted(self, mcp_client):
        client, server = mcp_client
        session_id = client.post("/mcp", headers=AUTH, json=_init_payload()).headers["Mcp-Session-Id"]
        resp = client.post(
            "/mcp", headers={**AUTH, "Mcp-Session-Id": session_id}, json=_notification_payload()
        )
        assert resp.status_code == 202
        assert server.run_streamable_http.await_count == 2


class TestSseConnectionId:
    def test_unlinked_connection_id_rejected(self, mcp_client):
        client, server = mcp_client
        conn_id = _open_sse_connection()
        resp = client.post(f"/mcp?connection_id={conn_id}", headers=AUTH, json=_read_schema_payload())
        assert resp.status_code == 400
        server.run_streamable_http.assert_not_called()

    def test_failed_initialize_does_not_link_connection(self, mcp_client):
        client, server = mcp_client
        server.client.verify_access = AsyncMock(side_effect=_http_status_error(401))
        conn_id = _open_sse_connection()
        init = client.post(f"/mcp?connection_id={conn_id}", headers=AUTH, json=_init_payload())
        assert init.status_code == 401
        resp = client.post(f"/mcp?connection_id={conn_id}", headers=AUTH, json=_read_schema_payload())
        assert resp.status_code == 400
        server.run_streamable_http.assert_not_called()

    def test_linked_connection_id_is_served_over_sse(self, mcp_client):
        client, server = mcp_client
        conn_id = _open_sse_connection()
        init = client.post(f"/mcp?connection_id={conn_id}", headers=AUTH, json=_init_payload())
        assert init.status_code == 200
        resp = client.post(f"/mcp?connection_id={conn_id}", headers=AUTH, json=_read_schema_payload())
        assert resp.status_code == 202
        assert http_router._sse_connection_queues[conn_id].qsize() == 1

    def test_connection_id_rejected_after_session_deleted(self, mcp_client):
        client, server = mcp_client
        conn_id = _open_sse_connection()
        init = client.post(f"/mcp?connection_id={conn_id}", headers=AUTH, json=_init_payload())
        session_id = init.headers["Mcp-Session-Id"]
        assert client.delete("/mcp", headers={**AUTH, "Mcp-Session-Id": session_id}).status_code == 200
        resp = client.post(f"/mcp?connection_id={conn_id}", headers=AUTH, json=_read_schema_payload())
        assert resp.status_code == 400

    def test_connection_id_rejected_after_session_expired(self, mcp_client, monkeypatch):
        client, server = mcp_client
        conn_id = _open_sse_connection()
        init = client.post(f"/mcp?connection_id={conn_id}", headers=AUTH, json=_init_payload())
        _make_idle(init.headers["Mcp-Session-Id"])
        _run_cleanup_pass(monkeypatch)
        server.run_streamable_http.reset_mock()
        resp = client.post(f"/mcp?connection_id={conn_id}", headers=AUTH, json=_read_schema_payload())
        assert resp.status_code == 400
        server.run_streamable_http.assert_not_called()

    def test_connection_id_requests_keep_session_alive(self, mcp_client, monkeypatch):
        client, server = mcp_client
        conn_id = _open_sse_connection()
        init = client.post(f"/mcp?connection_id={conn_id}", headers=AUTH, json=_init_payload())
        session_id = init.headers["Mcp-Session-Id"]
        _make_idle(session_id)
        resp = client.post(f"/mcp?connection_id={conn_id}", headers=AUTH, json=_read_schema_payload())
        assert resp.status_code == 202
        _run_cleanup_pass(monkeypatch)
        assert session_id in http_router._active_sessions
        assert conn_id in http_router._sse_connection_queues
