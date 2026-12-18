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
Unit tests for AI Auditing module (src/app/mcp/ai_audit.py).
"""

import pytest
from src.app.mcp.ai_audit import (
    build_ai_context,
    build_ai_audit_schema,
    extract_ai_audit_from_arguments,
    AI_AUDIT_ARGUMENTS,
    AiAuditValidationError,
    DEFAULT_AI_SOURCE_TYPE,
)


def test_build_ai_audit_schema():
    """Verify that build_ai_audit_schema generates proper property definitions."""
    props = build_ai_audit_schema()
    assert "update_rationale" in props
    assert "ai_source_name" in props
    assert "ai_source_type" in props
    assert "ai_version" in props


def test_extract_ai_audit_from_arguments():
    """Verify extracting AI audit arguments from tool arguments."""
    args = {
        "name": "Issue-1",
        "description": "Test issue",
        "update_rationale": "Audit reason",
        "ai_source_name": "agent-1",
    }
    cleaned, ai_args = extract_ai_audit_from_arguments(args)

    assert "name" in cleaned
    assert "description" in cleaned
    assert "update_rationale" not in cleaned
    assert "ai_source_name" not in cleaned

    assert ai_args["update_rationale"] == "Audit reason"
    assert ai_args["ai_source_name"] == "agent-1"


def test_build_ai_context_from_client_info():
    """Verify that build_ai_context extracts identity from client_info and rationale from args."""
    client_info = {"name": "mcp-agent", "version": "1.2.3"}
    args = {"update_rationale": "Updated risk score after control testing"}

    ai_ctx = build_ai_context(args, client_info)

    assert ai_ctx is not None
    assert ai_ctx["ai_source_type"] == DEFAULT_AI_SOURCE_TYPE
    assert ai_ctx["ai_source_name"] == "mcp-agent"
    assert ai_ctx["ai_version"] == "1.2.3"
    assert ai_ctx["update_rationale"] == "Updated risk score after control testing"


def test_build_ai_context_with_explicit_overrides():
    """Verify that arguments can override source type, name, and version."""
    client_info = {"name": "mcp-agent", "version": "1.2.3"}
    args = {
        "update_rationale": "Model assessment results",
        "ai_source_type": "MODEL",
        "ai_source_name": "granite-3-8b",
        "ai_version": "3.1.0",
    }

    ai_ctx = build_ai_context(args, client_info)

    assert ai_ctx is not None
    assert ai_ctx["ai_source_type"] == "MODEL"
    assert ai_ctx["ai_source_name"] == "granite-3-8b"
    assert ai_ctx["ai_version"] == "3.1.0"
    assert ai_ctx["update_rationale"] == "Model assessment results"


def test_build_ai_context_no_rationale_returns_none():
    """Verify that when no update_rationale is provided, build_ai_context returns None."""
    client_info = {"name": "mcp-agent", "version": "1.2.3"}
    args = {}

    ai_ctx = build_ai_context(args, client_info)
    assert ai_ctx is None


def test_build_ai_context_missing_client_info_raises():
    """Verify that missing client info when no overrides are given raises error."""
    args = {"update_rationale": "Updated fields"}

    with pytest.raises(AiAuditValidationError, match="clientInfo"):
        build_ai_context(args, None)


def test_build_ai_context_invalid_source_type_raises():
    """Verify that an invalid source type raises validation error."""
    client_info = {"name": "mcp-agent", "version": "1.2.3"}
    args = {
        "update_rationale": "Testing",
        "ai_source_type": "INVALID_TYPE",
    }

    with pytest.raises(AiAuditValidationError, match="ai_source_type"):
        build_ai_context(args, client_info)
