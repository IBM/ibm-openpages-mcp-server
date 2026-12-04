# (C) Copyright IBM Corp. 2025.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""
HTTP Router for Remote MCP Mode

This module defines the HTTP API endpoints for the MCP server in remote mode, providing:
- JSON-RPC endpoint for MCP protocol communication
- Server-Sent Events (SSE) endpoint for mcp-proxy connections
- Request/response models for JSON-RPC

The router handles both POST requests for JSON-RPC calls and GET requests
for establishing SSE connections with the mcp-proxy client.

Session management follows the MCP Streamable HTTP transport spec (2025-03-26):
- initialize response includes Mcp-Session-Id header
- Subsequent requests must include Mcp-Session-Id header
- Unknown session IDs return 404

SSE transport compatibility (older MCP Inspector):
- GET /mcp immediately sends 'event: endpoint' with the POST URL
- POST responses are pushed back over the SSE stream as 'event: message' events
- This allows the MCP Inspector (which uses the pre-2025-03-26 SSE transport)
  to work alongside modern Streamable HTTP clients
"""

import json as _json_module
import asyncio
import uuid
import time
from typing import Any, Dict, List, Optional, Set, Tuple
import httpx
from fastapi import APIRouter, HTTPException, Depends, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from src.app.auth.channel_auth import require_channel_auth
from src.app.auth.context_vars import auth_authorization_var, auth_apikey_var
from src.app.auth.service import PassthroughAuthError, is_basic_auth_scheme
from src.app.config.settings import settings as _app_settings
from src.app.mcp.client_info import (
    clear_all_client_info,
    forget_client_info,
    get_client_info_for_session,
    remember_client_info,
    set_current_client_info,
)
from src.app.observability.logger import get_logger

logger = get_logger(__name__)

# Create router. The channel-auth gate runs on every request (incl. initialize)
# and is a no-op outside production remote mode.
router = APIRouter(prefix="/mcp", dependencies=[Depends(require_channel_auth)])

# In-memory session store with TTL tracking
# Key: session_id, Value: (creation_timestamp, last_access_timestamp)
_active_sessions: Dict[str, Tuple[float, float]] = {}

# Per-connection SSE response queues for old SSE transport compatibility.
# The SSE stream creates a connection_id and passes it in the endpoint URL.
# POST requests include the connection_id as a query param; responses are
# pushed into the queue for the SSE stream to forward as 'event: message'.
# Key: connection_id, Value: asyncio.Queue of JSON strings
_sse_connection_queues: Dict[str, asyncio.Queue] = {}

# Map from session_id → connection_id (set when initialize is processed)
_session_to_connection: Dict[str, str] = {}

# Resource subscription registry for MCP resources/subscribe support.
#
# Structure: session_id → set of bare resource URIs
#
# Design rationale — why session_id → set(uri) and not uri → set(session_id):
#
#   Every lifecycle event in this file (session expiry, DELETE /mcp, server
#   restart) is keyed by session_id. The cleanup paths at clear_all_sessions(),
#   cleanup_expired_sessions(), and delete_session() all receive a session_id
#   and call .pop(session_id, None) on every side-table. With this orientation,
#   subscription cleanup is a single O(1) pop — identical to how
#   _session_to_connection is cleaned up. The inverted structure would require
#   an O(U) scan over every URI entry to remove the expired session_id.
#
# Notification fan-out (get_subscribed_sessions) scans all entries — O(S) where
# S = number of sessions with subscriptions. This is acceptable because schema
# change notifications are rare (at most one per 60-second refresh cycle) and
# session counts in this deployment are bounded by MCP_SESSION_MAX_COUNT, which
# is a small enterprise-scale ceiling. The O(1) cleanup benefit outweighs the
# O(S) lookup cost at this scale.
#
# Key:   session_id (str)
# Value: set of bare resource URIs, e.g. {"openpages://schema/SOXIssue"}
#        URIs are always bare — no ?mode= query params.
_resource_subscriptions: Dict[str, Set[str]] = {}

# Background cleanup task reference
_cleanup_task: Optional[asyncio.Task] = None

# Timeout (seconds) for enqueueing a mandatory JSON-RPC response onto a bounded
# SSE queue.  If the consumer has not drained the queue within this window the
# response is returned directly in the HTTP body (Streamable HTTP fallback) so
# the client is never left waiting indefinitely.  The value is chosen to be
# shorter than the SSE keep-alive interval (15 s) so a dead-consumer situation
# is detected within a single keep-alive cycle.
_SSE_RESPONSE_ENQUEUE_TIMEOUT: float = 5.0

# Models
class JsonRpcRequest(BaseModel):
    """
    JSON-RPC 2.0 request model
    
    Attributes:
        jsonrpc: JSON-RPC version (always "2.0")
        method: Method name to invoke
        params: Method parameters (optional)
        id: Request identifier (optional, omit for notifications)
    """
    jsonrpc: str = "2.0"
    method: str
    params: Optional[Dict[str, Any]] = {}
    id: Optional[str] = None

class JsonRpcResponse(BaseModel):
    """
    JSON-RPC 2.0 response model
    
    Attributes:
        jsonrpc: JSON-RPC version (always "2.0")
        result: Method result (present on success)
        error: Error object (present on failure)
        id: Request identifier matching the request
    """
    jsonrpc: str = "2.0"
    result: Optional[Any] = None
    error: Optional[Dict[str, Any]] = None
    id: Optional[str] = None


def clear_all_sessions():
    """
    Clear all session data (for server restart/shutdown).
    
    This function is called during server lifespan events to ensure
    clean state on restart and prevent stale data accumulation.
    """
    global _active_sessions, _sse_connection_queues, _session_to_connection, _resource_subscriptions
    _active_sessions.clear()
    _sse_connection_queues.clear()
    _session_to_connection.clear()
    _resource_subscriptions.clear()
    clear_all_client_info()
    logger.info("Cleared all session data")


async def cleanup_expired_sessions():
    """
    Background task to periodically clean up expired sessions.
    
    Removes sessions that have exceeded their TTL and orphaned SSE queues.
    Runs continuously until cancelled.
    """
    from src.app.config.settings import settings as _settings
    
    while True:
        try:
            await asyncio.sleep(_settings.MCP_SESSION_CLEANUP_INTERVAL)
            
            current_time = time.time()
            expired_sessions = []
            
            # Find expired sessions
            for session_id, (created_at, last_access) in list(_active_sessions.items()):
                age = current_time - last_access
                if age > _settings.MCP_SESSION_TTL:
                    expired_sessions.append(session_id)
            
            # Remove expired sessions
            expired_count = len(expired_sessions)
            for session_id in expired_sessions:
                _active_sessions.pop(session_id, None)
                forget_client_info(session_id)
                # Clean up associated SSE connection
                conn_id = _session_to_connection.pop(session_id, None)
                if conn_id:
                    _sse_connection_queues.pop(conn_id, None)
                # Clean up resource subscriptions
                _resource_subscriptions.pop(session_id, None)
            
            # Clean up orphaned SSE queues (connections without sessions)
            active_conn_ids = set(_session_to_connection.values())
            orphaned_conns = [
                conn_id for conn_id in _sse_connection_queues.keys()
                if conn_id not in active_conn_ids
            ]
            orphaned_count = len(orphaned_conns)
            for conn_id in orphaned_conns:
                _sse_connection_queues.pop(conn_id, None)
                logger.debug(f"Cleaned up orphaned SSE queue: {conn_id}")
            
            if expired_sessions or orphaned_conns:
                logger.info(
                    "session cleanup complete",
                    extra={
                        "operation": "cleanup_expired_sessions",
                        "expired_sessions_removed": expired_count,
                        "orphaned_queues_removed": orphaned_count,
                        "active_sessions": len(_active_sessions),
                        "active_queues": len(_sse_connection_queues),
                    },
                )
        except asyncio.CancelledError:
            logger.info("Session cleanup task cancelled")
            break
        except Exception as e:
            logger.error(f"Error in session cleanup task: {e}", exc_info=True)


async def start_cleanup_task():
    """Start the background session cleanup task"""
    global _cleanup_task
    if _cleanup_task is None or _cleanup_task.done():
        _cleanup_task = asyncio.create_task(cleanup_expired_sessions())
        logger.info("Started session cleanup background task")


async def stop_cleanup_task():
    """Stop the background session cleanup task"""
    global _cleanup_task
    if _cleanup_task and not _cleanup_task.done():
        _cleanup_task.cancel()
        try:
            await _cleanup_task
        except asyncio.CancelledError:
            pass
        _cleanup_task = None
        logger.info("Stopped session cleanup background task")


# ---------------------------------------------------------------------------
# Resource subscription helpers (MCP resources/subscribe support)
# ---------------------------------------------------------------------------

def subscribe_session(session_id: Optional[str], uri: str) -> None:
    """Register a resource URI subscription for a session.

    Called by the resources/subscribe handler in request_processor.py when an
    agent explicitly subscribes to a schema resource. No-op when session_id is
    None (e.g. SSE-transport clients such as MCP Inspector that never send a
    Mcp-Session-Id header).

    Must be called on the main asyncio event loop. No locking needed because
    all mutations to module-level dicts in this file are single-threaded on the
    FastAPI event loop.

    Raises:
        ValueError: If the session already has
            MCP_RESOURCE_SUBSCRIPTION_MAX_PER_SESSION distinct subscriptions and
            the requested URI is not already in the set (duplicate subscriptions
            remain idempotent and never raise).

    Args:
        session_id: Session identifier returned at initialize, or None.
        uri: Bare resource URI, e.g. "openpages://schema/SOXIssue".
             Must not include query parameters.
    """
    if not session_id:
        return
    existing = _resource_subscriptions.get(session_id)
    if existing is None:
        _resource_subscriptions[session_id] = set()
        existing = _resource_subscriptions[session_id]
    # Idempotency: if already subscribed, do nothing (no capacity consumed).
    if uri in existing:
        return
    # Enforce per-session cap before adding.
    cap = _app_settings.MCP_RESOURCE_SUBSCRIPTION_MAX_PER_SESSION
    if len(existing) >= cap:
        raise ValueError(
            f"Subscription limit reached for session (limit={cap}). "
            "Unsubscribe from an existing resource before adding a new one."
        )
    existing.add(uri)
    logger.debug(
        f"Session subscribed to resource URI "
        f"(session={session_id}, uri={uri}, "
        f"total_for_session={len(existing)})"
    )


def unsubscribe_session(session_id: Optional[str], uri: str) -> None:
    """Remove a resource URI subscription for a session.

    No-op when session_id is None or the URI was not previously subscribed.
    Prunes the session's entry from _resource_subscriptions if the set becomes
    empty after removal.

    Args:
        session_id: Session identifier, or None.
        uri: Bare resource URI to unsubscribe from.
    """
    if not session_id:
        return
    subs = _resource_subscriptions.get(session_id)
    if subs:
        subs.discard(uri)
        if not subs:
            # Prune empty sets so the registry stays compact
            _resource_subscriptions.pop(session_id, None)
    logger.debug(f"Session unsubscribed from resource URI (session={session_id}, uri={uri})")


def get_subscribed_sessions(uri: str) -> List[str]:
    """Return the session IDs that have subscribed to the given URI.

    Used by the notification fan-out path: after a schema refresh completes,
    SchemaCacheManager calls this to discover which sessions need a
    notifications/resources/updated message.

    Complexity: O(S) scan over sessions with at least one subscription, where
    S is bounded by MCP_SESSION_MAX_COUNT. This is acceptable because schema
    change events are rare (one per 60-second batch at most) and S is small in
    this enterprise deployment.

    Phantom-delivery window: the returned list is a point-in-time snapshot of
    _resource_subscriptions. Between this call and the caller's fan-out loop, a
    session in the list may expire or be deleted by the background cleanup task
    or a DELETE /mcp request. send_resource_notification handles this gracefully
    — it returns False when the session has no open SSE queue — so no crash or
    error occurs. Callers should treat False returns as expected, not anomalies.

    Args:
        uri: Bare resource URI, e.g. "openpages://schema/SOXIssue".

    Returns:
        List of session_id strings subscribed to the URI at the time of the
        call (may be empty). Some entries may no longer be valid by the time
        the caller iterates the list.
    """
    return [sid for sid, uris in _resource_subscriptions.items() if uri in uris]


async def send_resource_notification(session_id: str, notification: Dict[str, Any]) -> bool:
    """Push a JSON-RPC server-initiated notification to a session's SSE queue.

    Looks up the open SSE connection for the session via _session_to_connection
    and puts the serialised notification dict into the matching
    _sse_connection_queues entry. Returns False (without raising) when the
    session has no open SSE stream — Streamable HTTP clients that have not
    opened a GET /mcp connection will silently miss the notification.

    The queue is bounded (maxsize=256).  When the queue is full the notification
    is dropped and False is returned rather than blocking the caller.

    Args:
        session_id: Target session identifier.
        notification: JSON-RPC 2.0 notification dict.
                      Must NOT contain an "id" field (notifications have no id).

    Returns:
        True if the notification was placed on the SSE queue, False otherwise.
    """
    conn_id = _session_to_connection.get(session_id)
    if not conn_id:
        logger.debug(
            f"send_resource_notification: session has no linked SSE connection "
            f"(session={session_id}, method={notification.get('method')})"
        )
        return False
    queue = _sse_connection_queues.get(conn_id)
    if queue is None:
        logger.debug(
            f"send_resource_notification: SSE queue not found "
            f"(session={session_id}, conn={conn_id}, method={notification.get('method')})"
        )
        return False
    try:
        queue.put_nowait(_json_module.dumps(notification))
    except asyncio.QueueFull:
        logger.warning(
            "SSE notification queue full — dropping notification",
            extra={
                "session": session_id,
                "conn": conn_id,
                "uri": notification.get("params", {}).get("uri"),
                "queue_size": queue.qsize(),
                "operation": "send_resource_notification",
            },
        )
        return False
    logger.debug(
        f"Queued resource notification "
        f"(session={session_id}, conn={conn_id}, method={notification.get('method')})"
    )
    return True


async def broadcast_resource_list_changed() -> int:
    """Send notifications/resources/list_changed to all currently active sessions.

    Per the implementation decision, list_changed is broadcast to all active
    sessions — not only subscribed ones — because a change in the available
    resource list is relevant to every connected agent regardless of whether it
    has called resources/subscribe.

    Takes a snapshot of _active_sessions keys before iterating to avoid
    dict-mutation issues if a session expires concurrently (same defensive
    pattern used by cleanup_expired_sessions).

    Returns:
        The number of sessions to which the notification was successfully queued.
    """
    notification = {
        "jsonrpc": "2.0",
        "method": "notifications/resources/list_changed",
        "params": {}
    }
    # Snapshot to avoid mutation during iteration
    session_ids = list(_active_sessions.keys())
    delivered = 0
    for sid in session_ids:
        if await send_resource_notification(sid, notification):
            delivered += 1
    logger.info(
        "broadcast_resource_list_changed complete",
        extra={
            "operation": "broadcast_resource_list_changed",
            "delivered": delivered,
            "total_sessions": len(session_ids),
        },
    )
    return delivered


async def _verify_openpages_access(
    mcp_server,
    authorization: Optional[str],
    api_key: Optional[str],
) -> None:
    """Connect-time access probe (runs only at `initialize`).

    Resolves the transport credential (HTTP Authorization header — type 1, or the
    API-key header — type 3) into an OpenPages bearer and makes a real
    GET /api/v2/types. Establishes nothing on its own; on any failure it raises an
    HTTPException so the caller aborts before a session is created (fail-closed).

    ``Authorization: Basic`` is the exception: it is a **channel** credential naming the
    calling service, never a user, so it bypasses the user resolver and is probed against
    OpenPages verbatim. See the inline note below for why.

    No-op outside user-auth mode (server-credential deployments run on their own
    creds and the channel gate is already skipped there).

    Types 2 & 4 (op_auth_header / op_auth_ticket) are deliberately NOT consulted:
    they are body context-var artifacts that don't exist at the HTTP `initialize`
    boundary, and the Orchestrate ticket flow must remain driven per tool call.

    Raises:
        HTTPException(401): credential resolution failed or OpenPages rejected it (401/403).
        HTTPException(502): OpenPages returned a non-auth error status (5xx / other 4xx).
        HTTPException(503): OpenPages was unreachable (network/timeout).
    """
    if not _app_settings.verify_access_on_connect_active():
        return

    # ── Basic: channel credential, probed directly (no user resolution) ──────
    # AuthService deliberately refuses to resolve Basic as a user (see
    # ``is_basic_auth_scheme``), so sending it through the resolver would raise
    # PassthroughAuthError and 401 the very credential the channel gate just accepted —
    # the on-prem chat could never establish a session. Probe OpenPages with the header
    # as-is instead: OP validates it natively, which proves the channel credential is
    # genuine rather than merely present (the gate only checks presence). Who the caller
    # *is* stays undecided here; ``op_auth_ticket`` settles that per tool call.
    #
    # An API key outranks Basic: it is a real user artifact (type 3) whose exchange also
    # warms the token cache for subsequent tool calls, so when both are present the
    # resolver still runs.
    if authorization and is_basic_auth_scheme(authorization) and not api_key:
        logger.info("Connect-time probe using Basic channel credential (no user resolution)")
        auth_override = authorization
    else:
        try:
            result = await mcp_server.auth_service.resolve_for_request(
                authorization=authorization,  # type 1 — passthrough, no exchange
                api_key=api_key,              # type 3 — real exchange, caches bearer for later tool calls
            )
        except PassthroughAuthError:
            raise HTTPException(
                status_code=401,
                detail="Authentication failed",
                headers={"WWW-Authenticate": "Bearer"},
            )
        except Exception:
            # Token-exchange / IDP failures — never log credential values.
            logger.warning("Connect-time credential resolution failed")
            raise HTTPException(
                status_code=401,
                detail="Authentication failed",
                headers={"WWW-Authenticate": "Bearer"},
            )
        auth_override = result.auth_override

    try:
        await mcp_server.client.verify_access(auth_override=auth_override)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (401, 403):
            raise HTTPException(
                status_code=401,
                detail="Authentication failed",
                headers={"WWW-Authenticate": "Bearer"},
            )
        # Fail-closed on 5xx / other 4xx — distinct status so clients can tell
        # "OpenPages is unhealthy" from "you're not allowed".
        raise HTTPException(status_code=502, detail="Upstream verification failed")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Verification unavailable")


# Single JSON-RPC endpoint
@router.post("")
async def jsonrpc_endpoint(request: Request):
    """
    JSON-RPC endpoint for MCP server (MCP Streamable HTTP transport, spec 2025-03-26)
    
    Supports methods:
    - initialize  → creates session, returns Mcp-Session-Id header
    - tools/list
    - tools/call / tools/invoke
    - resources/list
    - resources/read
    - prompts/list
    - prompts/get
    - ping
    - notifications/initialized
    - shutdown
    
    Session enforcement:
    - All non-initialize requests must include Mcp-Session-Id header
    - Unknown session IDs return 404
    """
    from src.app.mcp.remote.server_instance import get_server
    
    mcp_server = get_server()
    if not mcp_server:
        logger.error("MCP Server not initialized - this may be due to connection issues with OpenPages")
        raise HTTPException(
            status_code=500,
            detail="MCP Server not initialized. This may be due to connection issues with the OpenPages server. Check server logs for details."
        )
    
    request_id = None
    try:
        body_bytes = await request.body()
        # Log method and path only at INFO; full headers/body only at DEBUG to avoid leaking auth tokens
        _preview = body_bytes[:200]
        try:
            _method_preview = _json_module.loads(body_bytes).get("method", "?")
        except Exception:
            _method_preview = "?"
        
        # Capture transport-level auth artifacts (types 1 & 3) as request-scoped
        # ContextVars so they reach the tool handlers without crossing the LLM
        # argument surface. NOTE: we deliberately do NOT copy these into
        # op_auth_header (that would collapse types 1/2 and let a channel/header
        # credential shadow the per-call user artifact).
        auth_header = request.headers.get("Authorization")
        # The API key may arrive under any of the configured header names (different
        # agent deployments use different headers); first present wins.
        api_key_header = None
        for _hdr in _app_settings.get_apikey_header_names():
            api_key_header = request.headers.get(_hdr)
            if api_key_header:
                break
        auth_authorization_var.set(auth_header)
        auth_apikey_var.set(api_key_header)

        # Republish the calling client's identity (from its initialize handshake)
        # for the duration of this request, so AI auditing can name the agent that
        # made a change without asking the model to name itself.
        #
        # Only a session id that is currently active is trusted for this lookup.
        # Session enforcement below is off by default, so without this check a
        # request presenting someone else's session header would get that
        # client's name stamped on its audit records.
        _client_session_id = request.headers.get("mcp-session-id")
        set_current_client_info(
            get_client_info_for_session(_client_session_id)
            if _client_session_id in _active_sessions
            else None
        )

        logger.debug(f"MCP request body (first 200 bytes): {_preview}")
        
        try:
            request_data = _json_module.loads(body_bytes)
        except Exception:
            request_data = {}
        request_id = request_data.get("id")
        method = request_data.get("method", "")
        
        # Check if this is a notification (no id)
        is_notification = request_id is None
        
        # Session enforcement per MCP Streamable HTTP spec 2025-03-26:
        # - initialize creates a new session (no session header required)
        # - all other requests must present a valid Mcp-Session-Id
        # - MCP_SESSION_ENFORCEMENT=false turns this off only while the connect-time
        #   check is off (server-credential mode or MCP_VERIFY_ACCESS_ON_CONNECT=false)
        # - old SSE-transport clients (e.g. MCP Inspector) POST to the endpoint URL
        #   that includes ?connection_id=<uuid>; it stands in for the session header
        #   while the session initialize linked it to is active
        from src.app.config.settings import settings as _settings
        _conn_id_for_enforcement = request.query_params.get("connection_id")
        _linked_session_id = None
        if _conn_id_for_enforcement and _conn_id_for_enforcement in _sse_connection_queues:
            _linked_session_id = next(
                (sid for sid, cid in _session_to_connection.items()
                 if cid == _conn_id_for_enforcement and sid in _active_sessions),
                None,
            )
        _is_sse_transport_client = _linked_session_id is not None
        if _is_sse_transport_client:
            # These clients may not send Mcp-Session-Id, so refresh the linked session here
            created_at, _ = _active_sessions[_linked_session_id]
            _active_sessions[_linked_session_id] = (created_at, time.time())
        if method != "initialize" and _settings.session_enforcement_effective() and not _is_sse_transport_client:
            session_id = request.headers.get("mcp-session-id")
            if session_id is None:
                logger.warning(f"Request for '{method}' missing required Mcp-Session-Id header")
                raise HTTPException(status_code=400, detail="Mcp-Session-Id header required")
            elif session_id not in _active_sessions:
                logger.warning(f"Unknown Mcp-Session-Id '{session_id}' for method '{method}'")
                raise HTTPException(status_code=404, detail="Session not found")
            else:
                # Update last access time for valid session
                created_at, _ = _active_sessions[session_id]
                _active_sessions[session_id] = (created_at, time.time())
        
        # No method name remapping needed here — request_processor handles all variants
        # (e.g. tools/list, list_tools, tools/call, call_tool, resources/list, etc.)
        
        # Types 1 (Authorization) and 3 (API key) are carried via request-scoped
        # ContextVars set above — not injected into the tool arguments. Types 2
        # (op_auth_header) and 4 (op_auth_ticket) arrive as context-var tool args
        # set by the embedded chat and are handled by mcp/context.py.

        # Connect-time access verification (user-auth mode only): before a session is
        # minted, resolve the header credential and probe OpenPages GET /api/v2/types.
        # On failure this raises (fail-closed) and no session is created. Runs only at
        # `initialize`; tool calls are not re-checked (they rely on the established
        # session, enforced via session_enforcement_effective()).
        if method == "initialize":
            await _verify_openpages_access(mcp_server, auth_header, api_key_header)

        # Resolve session_id for subscribe/unsubscribe handlers.
        # Modern Streamable HTTP clients send Mcp-Session-Id header.
        # Old SSE-transport clients (MCP Inspector) never send the header but do
        # POST with ?connection_id=<uuid>; look up their session via the mapping.
        _request_session_id = request.headers.get("mcp-session-id")
        if not _request_session_id and _conn_id_for_enforcement:
            # SSE-transport client: reverse-lookup session from the connection_id
            for _sid, _cid in _session_to_connection.items():
                if _cid == _conn_id_for_enforcement:
                    _request_session_id = _sid
                    break

        # Process request
        response = await mcp_server.run_streamable_http(request_data, session_id=_request_session_id)
        
        # For notifications, return 202 Accepted with no body as per MCP spec
        if is_notification:
            logger.debug(f"Returning 202 Accepted for notification: {method}")
            return Response(status_code=202)
        
        # For initialize, create a session and attach Mcp-Session-Id header.
        # Also link the session to any pending SSE connection (old SSE transport).
        if method == "initialize":
            # Check session count limit
            if len(_active_sessions) >= _settings.MCP_SESSION_MAX_COUNT:
                logger.warning(f"Session limit reached ({_settings.MCP_SESSION_MAX_COUNT}), rejecting new session")
                raise HTTPException(
                    status_code=503,
                    detail=f"Maximum session limit reached ({_settings.MCP_SESSION_MAX_COUNT})"
                )
            
            session_id = str(uuid.uuid4())
            current_time = time.time()
            _active_sessions[session_id] = (current_time, current_time)

            # Bind the handshake's clientInfo to this session so later tools/call
            # requests can attribute changes to the agent that made them.
            remember_client_info(
                session_id, request_data.get("params", {}).get("clientInfo")
            )

            # Link session to SSE connection if one is waiting (old SSE transport)
            conn_id = request.query_params.get("connection_id")
            if conn_id and conn_id in _sse_connection_queues:
                _session_to_connection[session_id] = conn_id
                logger.debug(f"Linked session {session_id} to SSE connection {conn_id}")
            logger.info(f"Created MCP session: {session_id} (total: {len(_active_sessions)})")
            return Response(
                content=_json_module.dumps(response),
                media_type="application/json",
                headers={"Mcp-Session-Id": session_id}
            )
        
        # Route JSON-RPC responses for old SSE-transport clients (MCP Inspector).
        # Inspector POSTs with ?connection_id=<uuid>; push the response onto its
        # SSE queue and return 202 so the body-less SSE stream forwards it as
        # 'event: message'.
        #
        # Modern Streamable HTTP clients always receive the JSON response in the
        # HTTP body — the GET /mcp stream is exclusively for server-initiated
        # notifications and must never carry JSON-RPC responses.
        conn_id_from_query = request.query_params.get("connection_id")
        if conn_id_from_query and conn_id_from_query in _sse_connection_queues:
            response_json = _json_module.dumps(response)
            queue = _sse_connection_queues[conn_id_from_query]
            try:
                await asyncio.wait_for(
                    queue.put(response_json),
                    timeout=_SSE_RESPONSE_ENQUEUE_TIMEOUT,
                )
                logger.debug(
                    f"Pushed response for '{method}' to SSE queue via connection_id query param"
                    f" (conn={conn_id_from_query})"
                )
                return Response(status_code=202)
            except asyncio.TimeoutError:
                logger.warning(
                    "SSE response queue enqueue timed out — falling back to HTTP body",
                    extra={
                        "operation": "sse_response_enqueue",
                        "connection_id": conn_id_from_query,
                        "queue_size": queue.qsize(),
                        "method": method,
                    },
                )
                # Fall through to the direct HTTP body return below.

        # All other responses (Streamable HTTP clients): return JSON in HTTP body.
        # Do NOT push onto the GET /mcp notification stream — that stream is only
        # for server-initiated notifications, not JSON-RPC responses.
        return Response(
            content=_json_module.dumps(response),
            media_type="application/json"
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error processing JSON-RPC request: {e}", exc_info=True)
        # Per MCP Streamable HTTP spec:
        # - If we have a request_id the HTTP transport succeeded; return a
        #   JSON-RPC error response with HTTP 200 (error is at the RPC layer).
        # - If request_id is None we could not parse the request at all;
        #   that is a transport-level failure → HTTP 500.
        if request_id is not None:
            return Response(
                content=_json_module.dumps({
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32603,  # Internal error
                        "message": "Internal server error"
                    },
                    "id": request_id
                }),
                media_type="application/json",
                status_code=200
            )
        else:
            return Response(
                content=_json_module.dumps({
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32700,  # Parse error / transport failure
                        "message": "Internal server error"
                    },
                    "id": None
                }),
                media_type="application/json",
                status_code=500
            )
    finally:
        # Drop the caller's identity on the way out. The lookup above already
        # overwrites it at the top of every request, so this is belt-and-braces
        # rather than a fix for a known leak — it keeps the invariant local
        # instead of depending on the next request to reset it.
        set_current_client_info(None)

# Helper function for SSE streaming
async def sse_stream(post_url: str, conn_id: Optional[str] = None, session_id: Optional[str] = None):
    """
    Generate SSE events per MCP Streamable HTTP spec (2025-03-26).
    
    Immediately sends an 'endpoint' event so that older SSE-transport clients
    (e.g. MCP Inspector) learn the POST URL (with connection_id query param).
    
    If conn_id is provided, drains the connection queue and forwards each
    response as 'event: message' for old SSE-transport clients.
    
    Keep-alive uses SSE comment lines (': ping') which are ignored by all clients.
    
    Args:
        post_url: The absolute URL of the POST endpoint for JSON-RPC requests
        conn_id: Connection ID for the SSE response queue (old transport)
        session_id: Mcp-Session-Id associated with this stream (for cleanup)
        
    Yields:
        SSE-formatted strings
    """
    try:
        # Build endpoint URL with connection_id so the POST handler can route
        # responses back to this SSE stream
        endpoint_url = f"{post_url}?connection_id={conn_id}" if conn_id else post_url
        yield f"event: endpoint\ndata: {endpoint_url}\n\n"
        logger.debug(f"SSE stream: sent endpoint event with URL {endpoint_url}")
        
        # Main loop: drain SSE response queue (for old transport) and send keep-alive pings
        while True:
            if conn_id and conn_id in _sse_connection_queues:
                queue = _sse_connection_queues[conn_id]
                # Wait for next response (with timeout for keep-alive)
                try:
                    response_json = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: message\ndata: {response_json}\n\n"
                    logger.debug(f"SSE stream: forwarded response (conn={conn_id})")
                except asyncio.TimeoutError:
                    # No response in 15s — send keep-alive ping
                    yield ": ping\n\n"
            else:
                # No SSE queue (new Streamable HTTP client) — just keep-alive
                await asyncio.sleep(15)
                yield ": ping\n\n"
    except asyncio.CancelledError:
        logger.debug("SSE stream cancelled - client disconnected")
        raise
    except Exception as e:
        logger.error(f"Error in SSE stream: {e}")
        raise
    finally:
        # Clean up connection queue on disconnect
        if conn_id:
            _sse_connection_queues.pop(conn_id, None)
            logger.debug(
                "SSE stream closed",
                extra={
                    "operation": "sse_stream_cleanup",
                    "connection_id": conn_id,
                    "session_id": session_id,
                },
            )
        else:
            logger.debug("SSE stream closed")
        # Remove the session→connection mapping only when it still points to
        # this departing connection.  A newer reconnect may have already replaced
        # it, and we must not evict the replacement.
        if session_id and _session_to_connection.get(session_id) == conn_id:
            _session_to_connection.pop(session_id, None)
            logger.debug(
                "SSE session mapping removed on disconnect",
                extra={
                    "operation": "sse_stream_cleanup",
                    "session_id": session_id,
                    "connection_id": conn_id,
                },
            )

# GET endpoint for mcp-proxy connection with SSE support
@router.get("")
async def mcp_proxy_connection(request: Request):
    """
    GET endpoint for optional SSE stream (MCP Streamable HTTP spec 2025-03-26).
    
    Clients MAY open this to receive server-initiated messages.
    Validates session ID if provided.
    
    Also supports the older SSE transport used by tools like MCP Inspector:
    - Generates a connection_id and creates an SSE response queue
    - Immediately sends an 'endpoint' event with the POST URL + connection_id
    - Forwards POST responses back over the stream as 'event: message' events
    """
    session_id = request.headers.get("mcp-session-id")
    if session_id and session_id not in _active_sessions:
        logger.warning(f"GET /mcp: unknown session '{session_id}'")
        raise HTTPException(status_code=404, detail="Session not found")

    # Enforce SSE connection cap before allocating any resources.
    if len(_sse_connection_queues) >= _app_settings.MCP_SSE_MAX_CONNECTIONS:
        logger.warning(
            f"GET /mcp: SSE connection limit reached "
            f"({_app_settings.MCP_SSE_MAX_CONNECTIONS}), rejecting request"
        )
        raise HTTPException(status_code=503, detail="Too many SSE connections")

    # Generate a connection ID for this SSE stream.
    # For old SSE-transport clients (MCP Inspector) the endpoint event URL
    # includes this ID so POST requests can route responses back over the stream.
    # For modern Streamable HTTP clients the stream carries notifications only.
    conn_id = str(uuid.uuid4())
    _sse_connection_queues[conn_id] = asyncio.Queue(maxsize=256)

    # Associate the session with this connection so server-initiated
    # notifications (send_resource_notification) can find the queue.
    # Only set when the client is using the Streamable HTTP transport
    # (identified by the Mcp-Session-Id header).  Old SSE-transport clients
    # (Inspector) link session→connection at initialize time via ?connection_id=,
    # not here, so we must not overwrite that mapping with the new conn_id.
    if session_id and session_id in _active_sessions:
        existing_conn = _session_to_connection.get(session_id)
        if existing_conn and existing_conn in _sse_connection_queues:
            # Old SSE transport: session already linked to an active connection;
            # update to the new one (client reconnected its SSE stream).
            _session_to_connection[session_id] = conn_id
        elif not existing_conn:
            # Streamable HTTP or first connection: set the mapping.
            _session_to_connection[session_id] = conn_id
        logger.debug(
            "SSE session mapped to connection",
            extra={
                "operation": "mcp_proxy_connection",
                "session_id": session_id,
                "connection_id": conn_id,
            },
        )

    # Build the absolute POST URL for the endpoint event
    base_url = str(request.base_url).rstrip("/")
    post_url = f"{base_url}{request.url.path}"
    logger.debug(f"SSE connection opened, conn={conn_id}, session={session_id}, post_url={post_url}")

    return StreamingResponse(
        sse_stream(post_url, conn_id=conn_id, session_id=session_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"  # Disable buffering in nginx
        }
    )


# DELETE endpoint for session termination (MCP Streamable HTTP spec 2025-03-26)
@router.delete("")
async def delete_session(request: Request):
    """
    DELETE endpoint to terminate an MCP session.
    
    Per MCP Streamable HTTP spec 2025-03-26, clients SHOULD send DELETE
    to cleanly terminate a session. Server removes the session and returns 200.
    """
    session_id = request.headers.get("mcp-session-id")
    if session_id:
        if session_id in _active_sessions:
            _active_sessions.pop(session_id, None)
            forget_client_info(session_id)
            # Clean up SSE connection queue if linked
            conn_id = _session_to_connection.pop(session_id, None)
            if conn_id:
                _sse_connection_queues.pop(conn_id, None)
            # Clean up resource subscriptions
            _resource_subscriptions.pop(session_id, None)
            logger.info(
                "session deleted",
                extra={
                    "operation": "delete_session",
                    "session_id": session_id,
                    "connection_id": conn_id,
                },
            )
            return Response(status_code=200)
        else:
            logger.warning(f"DELETE /mcp: unknown session '{session_id}'")
            raise HTTPException(status_code=404, detail="Session not found")
    # No session ID — nothing to do
    return Response(status_code=200)

# Made with Bob