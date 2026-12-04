"""
Unit tests for the trigger_rules tool.
"""

import json
import pytest
from unittest.mock import AsyncMock, MagicMock

from src.app.tools.generic_object_tools import GenericObjectTools
from src.app.core.openpages_client import OpenPagesClient


@pytest.fixture
def mock_client():
    client = AsyncMock(spec=OpenPagesClient)
    return client


@pytest.fixture
def generic_tools(mock_client):
    object_config = {"type_id": "SOXBusEntity", "display_name": "Business Entity"}
    return GenericObjectTools(mock_client, object_config)


@pytest.mark.asyncio
async def test_trigger_rules_success(generic_tools, mock_client):
    """Test trigger_rules executes successfully against an object."""
    mock_client.trigger_rules.return_value = {
        "status": "SUCCESS",
        "evaluated_rules_count": 3,
        "message": "Rules executed successfully",
    }

    result = await generic_tools.trigger_rules({"object_id": "12345", "object_type": "SOXBusEntity"})
    assert len(result) == 1
    data = json.loads(result[0].text)

    assert data["status"] == "SUCCESS"
    assert data["evaluated_rules_count"] == 3
    mock_client.trigger_rules.assert_awaited_once_with(
        "12345", object_type="SOXBusEntity", auth_override=None
    )


@pytest.mark.asyncio
async def test_trigger_rules_missing_object_id(generic_tools):
    """Test trigger_rules raises ValueError when object_id is missing."""
    with pytest.raises(ValueError, match="object_id"):
        await generic_tools.trigger_rules({"object_type": "SOXBusEntity"})
