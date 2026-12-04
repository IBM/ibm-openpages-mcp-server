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
Skill Registry Module

A skill is a markdown playbook that tells an AI agent how to combine
existing MCP tools to complete a multi-step GRC job.  Skills are static
files baked into the server image.  This registry scans the skills/
directory at startup, parses each SKILL.md, and builds an in-memory
catalog + content map so both the resource layer and the tool layer can
serve them from a single source of truth.

Security: the content map is built from paths enumerated at startup.
At request time only a dictionary lookup is performed — no user input
is ever concatenated into a filesystem path, making path traversal
structurally impossible.

Resilience: a malformed or oversized skill is skipped with a logged
warning.  A missing skills/ directory is a normal state, not an error.
Registry failures never block server startup.
"""

import logging
import pathlib
from typing import Dict, List, Optional, Any

logger = logging.getLogger(__name__)

# Keys expected in SKILL.md frontmatter
_REQUIRED_FRONTMATTER_KEYS = {"name", "description"}
_FRONTMATTER_DELIMITER = "---"


def _parse_frontmatter(text: str) -> tuple[Dict[str, str], str]:
    """
    Parse YAML-style frontmatter from a markdown string without PyYAML.

    Frontmatter is the block between the first two '---' lines.
    Only simple scalar key: value pairs are supported — no nested
    structures, no lists.  This keeps the parser under 40 lines and
    avoids any new dependency.

    Args:
        text: Raw file content.

    Returns:
        Tuple of (frontmatter_dict, body_text).  body_text is the
        content after the closing '---' delimiter.

    Raises:
        ValueError: If frontmatter delimiters are missing or a required
                    key is absent.
    """
    lines = text.splitlines()

    # First non-empty line must open the frontmatter block
    if not lines or lines[0].strip() != _FRONTMATTER_DELIMITER:
        raise ValueError("SKILL.md must start with '---' frontmatter delimiter")

    close_index = None
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == _FRONTMATTER_DELIMITER:
            close_index = i
            break

    if close_index is None:
        raise ValueError("Frontmatter closing '---' delimiter not found")

    frontmatter: Dict[str, str] = {}
    for line in lines[1:close_index]:
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        frontmatter[key.strip()] = value.strip()

    missing = _REQUIRED_FRONTMATTER_KEYS - frontmatter.keys()
    if missing:
        raise ValueError(f"Frontmatter missing required keys: {missing}")

    body = "\n".join(lines[close_index + 1:]).strip()
    return frontmatter, body


class SkillRegistry:
    """
    In-memory registry of GRC agent skills.

    Loads all skills at construction time.  Immutable after __init__ —
    no locks, no TTL, no runtime mutation needed because skills are
    static files baked into the image.
    """

    def __init__(self, skills_dir: str, max_file_size: int = 50_000) -> None:
        """
        Scan skills_dir, parse every SKILL.md, and build the catalog.

        Args:
            skills_dir: Path to the skills root directory (e.g. "skills").
                        Relative paths are resolved from the current working
                        directory, which is the project root when main.py runs.
            max_file_size: Maximum allowed file size in bytes.  Files larger
                           than this ceiling are skipped, not truncated.
        """
        self._catalog: List[Dict[str, str]] = []
        # Maps skill name → {"skill": <SKILL.md body>, "references": {filename: content}}
        self._content_map: Dict[str, Dict[str, Any]] = {}
        self._max_file_size = max_file_size
        self._enabled = False

        if not skills_dir:
            logger.info("Skills directory not configured — skill feature disabled.")
            return

        try:
            root = pathlib.Path(skills_dir)
        except (TypeError, ValueError):
            logger.warning("Invalid skills directory '%s' — skill feature disabled.", skills_dir)
            return

        if not root.exists():
            logger.info(
                "Skills directory '%s' not found — skill feature disabled.", skills_dir
            )
            return

        if not root.is_dir():
            logger.warning(
                "Skills path '%s' exists but is not a directory — skill feature disabled.",
                skills_dir,
            )
            return

        loaded = 0
        skipped = 0

        for skill_dir in sorted(root.iterdir()):
            if not skill_dir.is_dir():
                continue

            skill_file = skill_dir / "SKILL.md"
            if not skill_file.exists():
                logger.debug("Skipping '%s': no SKILL.md found.", skill_dir.name)
                continue

            try:
                size = skill_file.stat().st_size
                if size > self._max_file_size:
                    logger.warning(
                        "Skipping skill '%s': file size %d bytes exceeds ceiling %d.",
                        skill_dir.name, size, self._max_file_size,
                    )
                    skipped += 1
                    continue

                raw = skill_file.read_text(encoding="utf-8")
                frontmatter, body = _parse_frontmatter(raw)

                name = frontmatter["name"]

                # Directory name and frontmatter name must agree so the URI
                # and the model's lookup key always point at the same file.
                if name != skill_dir.name:
                    logger.warning(
                        "Skipping skill in '%s': frontmatter name '%s' does not match "
                        "directory name.  Rename one to match the other.",
                        skill_dir.name, name,
                    )
                    skipped += 1
                    continue

                # Load optional reference files
                references: Dict[str, str] = {}
                refs_dir = skill_dir / "references"
                if refs_dir.is_dir():
                    for ref_file in sorted(refs_dir.iterdir()):
                        if ref_file.suffix.lower() != ".md":
                            continue
                        ref_size = ref_file.stat().st_size
                        if ref_size > self._max_file_size:
                            logger.warning(
                                "Skipping reference '%s' in skill '%s': too large.",
                                ref_file.name, name,
                            )
                            continue
                        references[ref_file.name] = ref_file.read_text(encoding="utf-8")

                self._catalog.append({
                    "name": name,
                    "description": frontmatter.get("description", ""),
                    "version": frontmatter.get("version", ""),
                })
                self._content_map[name] = {
                    "frontmatter": frontmatter,
                    "body": body,
                    "full": raw,
                    "references": references,
                }
                loaded += 1
                logger.debug("Loaded skill: %s (v%s)", name, frontmatter.get("version", "?"))

            except ValueError as exc:
                logger.warning(
                    "Skipping skill '%s': %s", skill_dir.name, exc
                )
                skipped += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Skipping skill '%s': unexpected error — %s", skill_dir.name, exc
                )
                skipped += 1

        if loaded > 0:
            self._enabled = True

        logger.info(
            "Skill registry ready: %d skill(s) loaded, %d skipped.", loaded, skipped
        )

    # ── Public API ────────────────────────────────────────────────────────────

    @property
    def enabled(self) -> bool:
        """True if at least one skill loaded successfully."""
        return self._enabled

    def get_catalog(self) -> List[Dict[str, str]]:
        """Return the catalog: a list of {name, description, version} dicts."""
        return list(self._catalog)

    def get_skill(self, name: str) -> Optional[str]:
        """
        Return the full SKILL.md content for a skill by name.

        Args:
            name: Skill name as declared in frontmatter.

        Returns:
            Full markdown string, or None if the skill does not exist.
        """
        entry = self._content_map.get(name)
        return entry["full"] if entry else None

    def get_reference(self, name: str, filename: str) -> Optional[str]:
        """
        Return a reference file for a skill.

        Args:
            name: Skill name.
            filename: Reference filename (e.g. 'rcm-field-mapping.md').

        Returns:
            File content string, or None if not found.
        """
        entry = self._content_map.get(name)
        if not entry:
            return None
        return entry["references"].get(filename)

    def list_reference_files(self, name: str) -> List[str]:
        """Return filenames of all reference files for a skill."""
        entry = self._content_map.get(name)
        if not entry:
            return []
        return list(entry["references"].keys())
