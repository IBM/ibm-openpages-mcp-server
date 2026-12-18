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
Tests for handle_get_context_tool

Covers the auth-stripping invariant: op_auth_header and op_auth_ticket must
never be echoed back in the response, regardless of what the caller provides.
The _SENSITIVE set at tool_handlers.py:2192 is the sole enforcement point —
a misspelling or deletion there would leak credentials to the agent's context
window without any other guard catching it.
"""

import json
import pytest
from unittest.mock import MagicMock, patch, AsyncMock

from src.app.mcp.context import ALLOWED_CONTEXT_VARIABLES

# The 11 non-auth vars that MUST be present in the response when supplied
_NON_AUTH_VARS = ALLOWED_CONTEXT_VARIABLES - {"op_auth_header", "op_auth_ticket"}

# Full set of all 13 context variables with realistic values
_ALL_13_VARS = {
    "op_username": "jsmith",
    "op_user_profile_id": "42",
    "op_user_locale": "en_US",
    "op_user_profile_name": "John Smith",
    "op_base_url": "https://tenant-a.ibm.com/openpages",
    "op_view_type": "task",
    "op_view_name": "Risk Detail",
    "op_object_type_name": "SOXRisk",
    "op_object_id": "8228",
    "op_object_name": "Credit Risk",
    "op_workflow_stage": "Draft",
    "op_auth_header": "Bearer eyJhbGciOiJSUzI1NiJ9.payload.signature",
    "op_auth_ticket": "opct_abc123xyz",
}


def _make_handler():
    """Construct a minimal ToolHandlers instance with mocked dependencies.

    _start_periodic_cleanup is patched to a no-op so no background coroutine
    is created, avoiding 'coroutine was never awaited' warnings in the test run.
    """
    from src.app.mcp.tool_handlers import ToolHandlers

    settings = MagicMock()
    settings.NAMESPACE = ""

    with patch.object(ToolHandlers, "_start_periodic_cleanup", return_value=None, create=True):
        return ToolHandlers(
            object_tools={},
            settings=settings,
            auth_service=None,
        )


@pytest.mark.asyncio
async def test_auth_vars_stripped_from_response():
    """op_auth_header and op_auth_ticket must never appear in the returned JSON."""
    handler = _make_handler()
    response = await handler.handle_get_context_tool(_ALL_13_VARS)

    text = response["result"][0]["text"]
    ctx = json.loads(text)

    assert "op_auth_header" not in ctx, (
        "op_auth_header must be stripped — credential must never reach the agent"
    )
    assert "op_auth_ticket" not in ctx, (
        "op_auth_ticket must be stripped — credential must never reach the agent"
    )


@pytest.mark.asyncio
async def test_all_non_auth_vars_present_in_response():
    """All 11 non-auth context variables must be present in the returned JSON."""
    handler = _make_handler()
    response = await handler.handle_get_context_tool(_ALL_13_VARS)

    text = response["result"][0]["text"]
    ctx = json.loads(text)

    for var in _NON_AUTH_VARS:
        assert var in ctx, f"{var} should be present in get_context response"
        assert ctx[var] == _ALL_13_VARS[var], (
            f"{var} value should be passed through unchanged"
        )


@pytest.mark.asyncio
async def test_response_contains_exactly_11_vars():
    """Response must have exactly 11 keys — all 13 minus the 2 auth vars."""
    handler = _make_handler()
    response = await handler.handle_get_context_tool(_ALL_13_VARS)

    text = response["result"][0]["text"]
    ctx = json.loads(text)

    assert len(ctx) == 11, (
        f"Expected 11 context vars in response (13 minus 2 auth), got {len(ctx)}: {list(ctx.keys())}"
    )


@pytest.mark.asyncio
async def test_auth_only_call_returns_empty_context():
    """When only auth vars are supplied the response must be an empty JSON object."""
    handler = _make_handler()
    auth_only = {
        "op_auth_header": "Bearer eyJ...",
        "op_auth_ticket": "opct_xyz",
    }
    response = await handler.handle_get_context_tool(auth_only)

    text = response["result"][0]["text"]
    ctx = json.loads(text)

    assert ctx == {}, (
        "Response must be empty when only auth vars are passed — nothing safe to return"
    )


@pytest.mark.asyncio
async def test_partial_context_auth_stripped():
    """Auth stripping works even when only a subset of non-auth vars is provided."""
    handler = _make_handler()
    partial = {
        "op_username": "alice",
        "op_object_id": "999",
        "op_auth_header": "Bearer secret_token",   # must be stripped
    }
    response = await handler.handle_get_context_tool(partial)

    text = response["result"][0]["text"]
    ctx = json.loads(text)

    assert "op_auth_header" not in ctx
    assert ctx.get("op_username") == "alice"
    assert ctx.get("op_object_id") == "999"
    assert len(ctx) == 2


@pytest.mark.asyncio
async def test_response_is_valid_json():
    """Response text must be valid JSON."""
    handler = _make_handler()
    response = await handler.handle_get_context_tool(_ALL_13_VARS)

    assert "result" in response
    assert len(response["result"]) == 1
    assert response["result"][0]["type"] == "text"

    # Must not raise
    ctx = json.loads(response["result"][0]["text"])
    assert isinstance(ctx, dict)


# Made with Bob
