# (C) Copyright IBM Corp. 2026.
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
MCP Client Info Module

Captures the ``clientInfo`` object that every MCP client sends on the
``initialize`` handshake, and makes it readable during later ``tools/call``
requests on the same session.

Why this exists: AI auditing (#61918) has to record *which* AI made a change.
A model cannot reliably state its own name and version, and those are exactly
the values an auditor relies on -- but the calling agent already declares them
in the handshake::

    {"method": "initialize",
     "params": {"clientInfo": {"name": "risk-assessment-agent", "version": "2.0.1"}}}

Storage differs by transport, because the two have different notions of "who is
calling":

* **remote (HTTP)** -- one process serves many clients, so client info is stored
  per ``Mcp-Session-Id`` and republished into a request-scoped ContextVar on each
  incoming request. This mirrors how `auth/context_vars.py` carries transport
  auth artifacts to the tool handlers.
* **local (stdio)** -- exactly one client per process, so the handshake value is
  also kept as a process-wide default. Request tasks in stdio mode do not
  inherit the ContextVar set during ``initialize``, so the default is what
  actually gets read.
"""

import re
from contextvars import ContextVar
from typing import Any, Dict, Optional

from src.app.observability.logger import get_logger

logger = get_logger(__name__)

# Control characters, including newline. Client-supplied name and version reach
# the logs, and an embedded newline would let a client forge a log line.
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")

# Request-scoped client info, set by the HTTP ingress from the session store.
_client_info_var: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "mcp_client_info", default=None
)

# Per-session client info for remote mode. Keyed by Mcp-Session-Id; entries are
# removed alongside the session itself, so this cannot outgrow _active_sessions
# (bounded by MCP_SESSION_MAX_COUNT).
_session_client_info: Dict[str, Dict[str, Any]] = {}

# Process-wide client info for local/stdio mode, where there is only one client.
_default_client_info: Optional[Dict[str, Any]] = None


def normalize_client_info(client_info: Any) -> Optional[Dict[str, Any]]:
    """
    Reduce a raw ``clientInfo`` value to the two fields we use.

    Clients are free to send extra keys; keeping only name and version means a
    surprising payload cannot bloat the session store.

    Args:
        client_info: Raw clientInfo from the initialize params

    Returns:
        ``{"name": ..., "version": ...}`` with present values only, or None
    """
    if not isinstance(client_info, dict):
        return None

    normalized = {}
    for key in ("name", "version"):
        value = client_info.get(key)
        if not isinstance(value, str):
            continue
        # Flatten control characters and runs of whitespace at the boundary, so
        # every later reader -- the log line below, the audit payload -- gets a
        # single-line value without having to remember to sanitise it again.
        flattened = " ".join(_CONTROL_CHARACTERS.sub(" ", value).split())
        if flattened:
            normalized[key] = flattened

    return normalized or None


def remember_client_info(
    session_id: Optional[str], client_info: Any, set_default: bool = False
) -> Optional[Dict[str, Any]]:
    """
    Record the client info from an ``initialize`` handshake.

    Args:
        session_id: Mcp-Session-Id for remote mode; None in local mode
        client_info: Raw clientInfo from the initialize params
        set_default: Also record as the process-wide default (local/stdio mode)

    Returns:
        The normalized client info that was stored, or None
    """
    global _default_client_info

    normalized = normalize_client_info(client_info)
    if not normalized:
        logger.debug("initialize carried no usable clientInfo")
        return None

    if session_id:
        _session_client_info[session_id] = normalized
    if set_default:
        _default_client_info = normalized

    logger.info(
        "MCP client identified",
        extra_fields={
            "operation": "remember_client_info",
            "client_name": normalized.get("name"),
            "client_version": normalized.get("version"),
            # Which store the identity landed in -- the two are not
            # interchangeable, and "why did this session read someone else's
            # client name" starts here.
            "scoped_to_session": bool(session_id),
            "set_as_default": bool(set_default),
        },
    )
    return normalized


def forget_client_info(session_id: str) -> None:
    """Drop the client info for a terminated or expired session."""
    _session_client_info.pop(session_id, None)


def clear_all_client_info() -> None:
    """Clear all stored client info (server restart/shutdown)."""
    global _default_client_info
    _session_client_info.clear()
    _default_client_info = None


def get_client_info_for_session(session_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Look up the client info recorded for a session, if any."""
    if not session_id:
        return None
    return _session_client_info.get(session_id)


def set_current_client_info(client_info: Optional[Dict[str, Any]]) -> None:
    """Publish client info for the duration of the current request."""
    _client_info_var.set(client_info)


def get_current_client_info() -> Optional[Dict[str, Any]]:
    """
    Read the client info that applies to the request being handled.

    Returns:
        The request-scoped value if the ingress published one, otherwise the
        process-wide default (local/stdio mode), otherwise None.
    """
    return _client_info_var.get() or _default_client_info
