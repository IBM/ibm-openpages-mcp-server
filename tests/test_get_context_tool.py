"""
Unit tests for the get_context tool.
"""

import json
import pytest
from unittest.mock import MagicMock

from src.app.mcp.tool_handlers import ToolHandlers
from src.app.config.settings import Settings


@pytest.fixture
def mock_tool_handlers():
    settings = Settings()
    handlers = ToolHandlers(
        object_tools={},
        settings=settings,
        query_tool=MagicMock(),
    )
    return handlers


@pytest.mark.asyncio
async def test_get_context_tool_returns_ui_context(mock_tool_handlers):
    """Test get_context returns UI context variables stripped of credentials."""
    arguments = {
        "op_object_id": "8228",
        "op_object_name": "RB-01-Risk00189",
        "op_object_type_name": "SOXRisk",
        "op_view_type": "task",
        "op_view_name": "Risk Assessment View",
        "op_workflow_stage": "Assessment",
        "op_username": "jsmith",
        "op_user_locale": "en_US",
        "op_base_url": "https://openpages.example.com",
        "op_auth_header": "Bearer secret-token-must-not-be-returned",
    }

    result = await mock_tool_handlers.handle_get_context_tool(arguments)
    assert "result" in result
    text_content = result["result"][0]["text"]
    ctx_data = json.loads(text_content)

    assert ctx_data["op_object_id"] == "8228"
    assert ctx_data["op_object_name"] == "RB-01-Risk00189"
    assert ctx_data["op_object_type_name"] == "SOXRisk"
    assert ctx_data["op_view_type"] == "task"
    assert ctx_data["op_workflow_stage"] == "Assessment"
    assert ctx_data["op_username"] == "jsmith"
    # Auth credentials must not be returned in get_context
    assert "op_auth_header" not in ctx_data
    assert "op_auth_ticket" not in ctx_data


@pytest.mark.asyncio
async def test_get_context_tool_with_op_errors(mock_tool_handlers):
    """Test get_context handles op_errors JSON array."""
    arguments = {
        "op_object_id": "8228",
        "op_errors": json.dumps([
            {"code": "VAL001", "message": "Required field missing: Severity", "level": "ERROR"}
        ]),
    }

    result = await mock_tool_handlers.handle_get_context_tool(arguments)
    assert "result" in result
    text_content = result["result"][0]["text"]
    ctx_data = json.loads(text_content)

    assert ctx_data["op_object_id"] == "8228"
    assert ctx_data["op_errors"] is not None
