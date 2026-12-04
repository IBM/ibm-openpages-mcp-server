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
Unit tests for Skill tools in ToolHandlers (list_skills and get_skill).
"""

import json
import pytest
from unittest.mock import MagicMock

from src.app.mcp.tool_handlers import ToolHandlers
from src.app.mcp.skills.skill_registry import SkillRegistry
from src.app.config.settings import Settings


@pytest.fixture
def temp_skills_registry(tmp_path):
    skill_a = tmp_path / "skill-a"
    skill_a.mkdir()
    (skill_a / "SKILL.md").write_text(
        "---\nname: skill-a\ndescription: Test Skill A\nversion: 1.0\n---\n# Skill A\nInstructions."
    )
    refs_a = skill_a / "references"
    refs_a.mkdir()
    (refs_a / "guide.md").write_text("# Reference Guide\nDeep details.")

    return SkillRegistry(skills_dir=str(tmp_path))


@pytest.fixture
def handlers(temp_skills_registry):
    settings = Settings()
    return ToolHandlers(
        object_tools={},
        settings=settings,
        query_tool=MagicMock(),
        skill_registry=temp_skills_registry,
    )


@pytest.mark.asyncio
async def test_handle_list_skills(handlers):
    """Test handle_list_skills returns catalog of skills."""
    result = await handlers.handle_list_skills({})
    assert "result" in result
    text = result["result"][0]["text"]

    assert "Available GRC Skills" in text
    assert "Name: skill-a" in text
    assert "Description: Test Skill A" in text
    assert "Total: 1 skill(s)" in text


@pytest.mark.asyncio
async def test_handle_get_skill_main(handlers):
    """Test handle_get_skill returns main markdown content."""
    result = await handlers.handle_get_skill({"name": "skill-a"})
    assert "result" in result
    text = result["result"][0]["text"]

    assert "# Skill A" in text
    assert "Instructions" in text


@pytest.mark.asyncio
async def test_handle_get_skill_reference(handlers):
    """Test handle_get_skill returns reference document."""
    result = await handlers.handle_get_skill({"name": "skill-a", "reference": "guide.md"})
    assert "result" in result
    text = result["result"][0]["text"]

    assert "# Reference Guide" in text
    assert "Deep details" in text


@pytest.mark.asyncio
async def test_handle_get_skill_not_found(handlers):
    """Test handle_get_skill returns error for missing skill."""
    result = await handlers.handle_get_skill({"name": "nonexistent"})
    assert "not found" in result["result"][0]["text"].lower()
