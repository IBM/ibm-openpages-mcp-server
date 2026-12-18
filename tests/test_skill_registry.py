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
Tests for SkillRegistry and GRC Skills loading.
"""

import pathlib
import pytest

from src.app.mcp.skills.skill_registry import SkillRegistry


@pytest.fixture
def temp_skills_dir(tmp_path):
    """Create a temporary skills directory structure."""
    skill_a = tmp_path / "skill-a"
    skill_a.mkdir()
    (skill_a / "SKILL.md").write_text(
        "---\nname: skill-a\ndescription: Test Skill A description\nversion: 1.0\n---\n# Skill A Content\nDetailed steps here."
    )
    refs_a = skill_a / "references"
    refs_a.mkdir()
    (refs_a / "ref-doc.md").write_text("# Reference Document\nDetailed reference content.")

    skill_b = tmp_path / "skill-b"
    skill_b.mkdir()
    (skill_b / "SKILL.md").write_text(
        "---\nname: skill-b\ndescription: Test Skill B description\nversion: 1.0\n---\n# Skill B Content"
    )

    return tmp_path


def test_skill_registry_discovery(temp_skills_dir):
    """Test discovering skills in a directory."""
    registry = SkillRegistry(skills_dir=str(temp_skills_dir))
    catalog = registry.get_catalog()

    assert registry.enabled is True
    assert len(catalog) == 2
    names = [s["name"] for s in catalog]
    assert "skill-a" in names
    assert "skill-b" in names

    skill_a = next(s for s in catalog if s["name"] == "skill-a")
    assert skill_a["description"] == "Test Skill A description"


def test_skill_registry_get_skill(temp_skills_dir):
    """Test getting main skill instructions."""
    registry = SkillRegistry(skills_dir=str(temp_skills_dir))
    content = registry.get_skill("skill-a")

    assert content is not None
    assert "Detailed steps here" in content


def test_skill_registry_get_skill_reference(temp_skills_dir):
    """Test getting a reference document within a skill."""
    registry = SkillRegistry(skills_dir=str(temp_skills_dir))
    ref_content = registry.get_reference("skill-a", "ref-doc.md")

    assert ref_content is not None
    assert "Detailed reference content" in ref_content


def test_skill_registry_nonexistent_skill(temp_skills_dir):
    """Test requesting a nonexistent skill returns None."""
    registry = SkillRegistry(skills_dir=str(temp_skills_dir))
    assert registry.get_skill("nonexistent") is None


def test_skill_registry_nonexistent_reference(temp_skills_dir):
    """Test requesting a nonexistent reference file returns None."""
    registry = SkillRegistry(skills_dir=str(temp_skills_dir))
    assert registry.get_reference("skill-a", "missing.md") is None


def test_bundled_openpages_developer_guide_skill():
    """Verify that the bundled openpages-developer-guide skill loads correctly."""
    registry = SkillRegistry(skills_dir="skills")
    catalog = registry.get_catalog()

    assert any(s["name"] == "openpages-developer-guide" for s in catalog)
    content = registry.get_skill("openpages-developer-guide")
    assert content is not None
    assert "OpenPages Developer Guide" in content
