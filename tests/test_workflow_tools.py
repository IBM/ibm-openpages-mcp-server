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
Unit tests for WorkflowTools (get_workflow_definitions and get_workflow_instances).
"""

import json
import pytest
from unittest.mock import AsyncMock

from src.app.core.openpages_client import OpenPagesClient
from src.app.tools.workflow_tools import WorkflowTools


@pytest.fixture
def mock_client():
    client = AsyncMock(spec=OpenPagesClient)
    return client


@pytest.fixture
def workflow_tools(mock_client):
    return WorkflowTools(mock_client)


# ── get_workflow_definitions tests ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_workflow_definitions_list_lightweight(workflow_tools, mock_client):
    """Test listing definitions without activities returns lightweight identity fields."""
    mock_client.get_workflow_definitions.return_value = {
        "definitions": [
            {
                "id": "1",
                "name": "wf_issue",
                "label": "Issue Workflow",
                "state": "published",
                "version": "1.0",
                "object_type": "SOXIssue",
                "extra_field": "should_be_stripped_in_lightweight_mode",
            },
            {
                "id": "2",
                "name": "wf_risk",
                "label": "Risk Workflow",
                "state": "published",
                "version": "1.0",
                "object_type": "SOXRisk",
            },
        ]
    }

    result = await workflow_tools.get_workflow_definitions({})
    assert len(result) == 1
    data = json.loads(result[0].text)

    assert "definitions" in data
    assert len(data["definitions"]) == 2
    assert "extra_field" not in data["definitions"][0]
    assert data["definitions"][0]["name"] == "wf_issue"
    mock_client.get_workflow_definitions.assert_awaited_once_with(
        object_type=None, include_activities=False, name=None, auth_override=None
    )


@pytest.mark.asyncio
async def test_get_workflow_definitions_by_id(workflow_tools, mock_client):
    """Test fetching single workflow definition by ID."""
    mock_client.get_workflow_definition_by_id.return_value = {
        "id": "42",
        "name": "wf_control",
        "label": "Control Workflow",
        "activities": [
            {
                "name": "stage1",
                "label": "Draft",
                "type": "USER_TASK",
                "transitions": [{"name": "submit", "target": "stage2"}],
            }
        ],
    }

    result = await workflow_tools.get_workflow_definitions({"id": "42", "include_activities": True})
    assert len(result) == 1
    data = json.loads(result[0].text)

    assert data["id"] == "42"
    assert data["name"] == "wf_control"
    mock_client.get_workflow_definition_by_id.assert_awaited_once_with(
        "42", auth_override=None
    )


@pytest.mark.asyncio
async def test_get_workflow_definitions_filter_by_name(workflow_tools, mock_client):
    """Test filtering workflow definitions by name."""
    mock_client.get_workflow_definitions.return_value = {
        "definitions": [
            {"id": "1", "name": "Issue Workflow", "label": "Issue Workflow", "object_type": "SOXIssue"}
        ]
    }

    result = await workflow_tools.get_workflow_definitions({"name": "Issue Workflow"})
    data = json.loads(result[0].text)

    assert len(data["definitions"]) == 1
    assert data["definitions"][0]["id"] == "1"
    mock_client.get_workflow_definitions.assert_awaited_once_with(
        object_type=None, include_activities=False, name="Issue Workflow", auth_override=None
    )


# ── get_workflow_instances tests ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_workflow_instances_search(workflow_tools, mock_client):
    """Test searching workflow instances with filters."""
    mock_client.search_workflow_instances.return_value = {
        "activity_instances": [
            {"id": "101", "stage": "Draft", "object_id": "5001", "object_type": "SOXIssue"}
        ],
        "paging": {"total_count": 1, "offset": 1, "limit": 20},
    }

    result = await workflow_tools.get_workflow_instances({"stage": "Draft", "limit": 10})
    data = json.loads(result[0].text)

    assert "activity_instances" in data
    assert data["activity_instances"][0]["id"] == "101"
    mock_client.search_workflow_instances.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_workflow_instances_single_with_enrichment(workflow_tools, mock_client):
    """Test fetching single workflow instance with history and events enrichment."""
    mock_client.get_workflow_instance_by_id.return_value = {
        "id": "101",
        "stage": "Review",
        "object_id": "5001",
        "history": [{"stage": "Draft", "completed_by": "user1"}],
        "events": [{"event_type": "TRANSITION", "from_stage": "Draft", "to_stage": "Review"}],
        "available_transitions": [{"name": "approve", "target": "Closed"}],
    }

    result = await workflow_tools.get_workflow_instances({
        "id": "101",
        "show_history": True,
        "show_events": True,
        "show_available_transitions": True,
    })
    data = json.loads(result[0].text)

    assert data["id"] == "101"
    assert "history" in data
    assert "events" in data
    assert "available_transitions" in data
    mock_client.get_workflow_instance_by_id.assert_awaited_once_with(
        "101",
        show_available_transitions=True,
        show_history=True,
        show_events=True,
        events_limit=50,
        auth_override=None,
    )
