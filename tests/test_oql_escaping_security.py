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
"""Security unit tests for OQL string escaping and injection prevention (CWE-89)."""

from unittest.mock import AsyncMock, MagicMock
import pytest

from src.app.config.settings import settings
from src.app.core.openpages_client import OpenPagesClient
from src.app.core.query_syntax import escape_oql_value, validate_oql_identifier
from src.app.mcp.tool_handlers import ToolHandlers
from src.app.tools.generic_object_tools import GenericObjectTools


def _read_quoted_string(text):
    """Tokenize one OQL quoted string the way the OpenPages lexer does.

    Inside a quoted string the grammar knows two escapes, ``\\'`` and ``\\?``. Any other
    character is literal, except a bare ``'`` (ends the string) and a bare ``?`` (not allowed).
    Returns ``(value, end)`` where ``end`` is the index just past the closing quote.
    """
    assert text.startswith("'")
    value = []
    i = 1
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text) and text[i + 1] in ("'", "?"):
            value.append(text[i + 1])
            i += 2
        elif ch == "'":
            return "".join(value), i + 1
        elif ch == "?":
            raise AssertionError("bare '?' is not allowed inside an OQL string")
        else:
            value.append(ch)
            i += 1
    raise AssertionError("unterminated OQL string")


def _assert_single_literal(raw_value):
    """The escaped value must lex as exactly one string literal holding the original value."""
    literal = "'" + escape_oql_value(raw_value) + "'"
    value, end = _read_quoted_string(literal)
    assert value == raw_value
    assert end == len(literal), "string literal ended early; the rest would be read as query code"


def test_escape_oql_value_basics():
    """Verify escape_oql_value handles basic types, None, and strings."""
    assert escape_oql_value(None) == ""
    assert escape_oql_value("") == ""
    assert escape_oql_value("SimpleName") == "SimpleName"
    assert escape_oql_value(12345) == "12345"
    assert escape_oql_value(True) == "True"


def test_escape_oql_value_backslash_grammar():
    """Verify quotes and question marks get a backslash and other backslashes are unchanged."""
    assert escape_oql_value("O'Connor") == "O\\'Connor"
    assert escape_oql_value("Vendor's Policy") == "Vendor\\'s Policy"
    assert escape_oql_value("What?") == "What\\?"
    assert escape_oql_value(r"C:\Path\File") == r"C:\Path\File"
    assert escape_oql_value("test' OR [Resource ID] > '0") == "test\\' OR [Resource ID] > \\'0"
    assert escape_oql_value("'; DROP TABLE [SOXRisk]; --") == "\\'; DROP TABLE [SOXRisk]; --"


@pytest.mark.parametrize("payload", [
    "O'Brien",
    "x' OR [Resource ID] = 1234",
    "x\\' OR [Resource ID] = 1234",   # backslash before a quote
    "a\\'b",
    "'; DROP TABLE [SOXRisk]; --",
    r"C:\Path\File",
    "What?",
    "Is this a risk?",
    "a\\?b",
])
def test_escaped_value_lexes_as_one_literal(payload):
    """The escaped value must stay inside a single string literal (no early close)."""
    _assert_single_literal(payload)


@pytest.mark.parametrize("payload", ["a\\", "C:\\Path\\", "\\", " OR [Resource ID] = 1234\\"])
def test_escape_oql_value_rejects_trailing_backslash(payload):
    """A trailing backslash would turn the closing quote into an escaped quote."""
    with pytest.raises(ValueError, match="cannot end with a backslash"):
        escape_oql_value(payload)


def test_doubled_quote_escaping_would_close_the_literal_early():
    """Regression: doubling quotes leaves a backslash live, so the string closes early.

    ``x\\' OR ...`` doubled to ``x\\'' OR ...`` lexes as the string ``x'`` followed by query code.
    """
    doubled = "'" + "x\\' OR [Resource ID] = 1234".replace("'", "''") + "'"
    _, end = _read_quoted_string(doubled)
    assert end < len(doubled)


def test_validate_oql_identifier():
    """Verify validate_oql_identifier permits valid identifiers and rejects breakout attempts."""
    assert validate_oql_identifier("SOXIssue") == "SOXIssue"
    assert validate_oql_identifier("SOXBusEntity") == "SOXBusEntity"
    assert validate_oql_identifier("Risk Assessment") == "Risk Assessment"
    assert validate_oql_identifier("OPSS-Risk:Inherent Risk") == "OPSS-Risk:Inherent Risk"
    assert validate_oql_identifier("watsonx-risk:Risk Category") == "watsonx-risk:Risk Category"
    assert validate_oql_identifier("Field.Name-1") == "Field.Name-1"
    # Common OpenPages field characters: slashes, parens, ampersand, comma
    assert validate_oql_identifier("Incurred Loss (USD)") == "Incurred Loss (USD)"
    assert validate_oql_identifier("Loss/Gain:Total") == "Loss/Gain:Total"
    assert validate_oql_identifier("R&D, Operations") == "R&D, Operations"

    # Rejection of brackets, quotes, semicolons, control characters, and trailing newlines
    with pytest.raises(ValueError, match="forbidden characters"):
        validate_oql_identifier("SOXIssue] WHERE 1=1 --")

    with pytest.raises(ValueError, match="forbidden characters"):
        validate_oql_identifier("[SOXIssue]")

    with pytest.raises(ValueError, match="forbidden characters"):
        validate_oql_identifier("SOXIssue'; DROP TABLE")

    with pytest.raises(ValueError, match="forbidden characters"):
        validate_oql_identifier("Type\nName")

    with pytest.raises(ValueError, match="forbidden characters"):
        validate_oql_identifier("SOXIssue\n")

    with pytest.raises(ValueError, match="forbidden characters"):
        validate_oql_identifier("Type\n")

    with pytest.raises(ValueError, match="cannot be empty"):
        validate_oql_identifier("")

    with pytest.raises(ValueError, match="cannot be None"):
        validate_oql_identifier(None)


@pytest.fixture
def mock_openpages_client():
    client = MagicMock(spec=OpenPagesClient)
    client.query = AsyncMock(return_value={"rows": []})
    client.get_content = AsyncMock(return_value=None)
    client.create_object = AsyncMock(return_value={"id": "999"})
    client.update_object = AsyncMock(return_value={"id": "999"})
    client.get_current_user = AsyncMock(return_value="AdminUser")
    client.get_type_definition = AsyncMock(return_value={
        "associations": [],
        "field_definitions": []
    })
    return client


@pytest.fixture
def generic_tools(mock_openpages_client):
    object_config = {
        "type_id": "SOXIssue",
        "name": "Issue",
        "display_name": "Issue",
        "path_prefix": "Issue",
        "fields": {},
    }
    return GenericObjectTools(mock_openpages_client, object_config)


@pytest.mark.asyncio
async def test_upsert_explicit_update_escapes_name(monkeypatch, generic_tools, mock_openpages_client):
    """Verify explicit update query by name escapes quotes with a backslash."""
    mock_openpages_client.query.return_value = {
        "rows": [{"fields": [{"value": "123"}, {"value": "Test's Name"}]}]
    }

    payload = "O'Brien' OR [Resource ID] > '0"
    await generic_tools.upsert_object({
        "operation": "update",
        "name": payload,
        "description": "Updated issue",
    })

    assert mock_openpages_client.query.call_count == 1
    executed_query = mock_openpages_client.query.call_args[0][0]
    assert r"WHERE [Name] = 'O\'Brien\' OR [Resource ID] > \'0'" in executed_query


@pytest.mark.asyncio
async def test_upsert_auto_mode_escapes_name(monkeypatch, generic_tools, mock_openpages_client):
    """Verify auto-mode upsert query by name escapes quotes in OQL statement."""
    payload = "Malicious' OR 1=1 --"
    await generic_tools.upsert_object({
        "name": payload,
        "description": "New issue",
    })

    assert mock_openpages_client.query.call_count == 1
    executed_query = mock_openpages_client.query.call_args[0][0]
    assert r"WHERE [Name] = 'Malicious\' OR 1=1 --'" in executed_query


@pytest.mark.asyncio
async def test_parent_name_resolution_escapes_quotes(generic_tools, mock_openpages_client):
    """Verify _perform_insert escapes primaryParentName when resolving the parent."""
    mock_openpages_client.query.return_value = {
        "rows": [{"fields": [{"value": "888"}]}]
    }

    payload = "Parent's Name' OR '1'='1"
    await generic_tools._perform_insert("New Issue", {
        "primaryParentType": "SOXBusEntity",
        "primaryParentName": payload,
    })

    executed_query = mock_openpages_client.query.call_args_list[0][0][0]
    assert r"SELECT [Resource ID] FROM [SOXBusEntity] WHERE [Name] = 'Parent\'s Name\' OR \'1\'=\'1'" in executed_query


@pytest.mark.asyncio
async def test_parent_type_bracket_injection_prevented(generic_tools, mock_openpages_client):
    """Verify _perform_insert rejects bracket breakout attempts in parent type."""
    result = await generic_tools._perform_insert("New Issue", {
        "primaryParentType": "SOXBusEntity] WHERE 1=1 --",
        "primaryParentName": "SomeParent",
    })

    assert mock_openpages_client.query.call_count == 0
    assert "forbidden characters" in result[0].text


@pytest.mark.asyncio
async def test_field_value_name_resolution_escapes_quotes(monkeypatch, generic_tools, mock_openpages_client):
    """Verify _resolve_association_value escapes name values and validates types."""
    mock_openpages_client.query.return_value = {
        "rows": [{"fields": [{"value": "777"}]}]
    }

    # Case 3: string name with target_type
    payload = "Target's Object' OR 1=1"
    resolved_id = await generic_tools._resolve_association_value(payload, target_type="SOXRisk")
    assert mock_openpages_client.query.call_count == 1
    executed_query = mock_openpages_client.query.call_args[0][0]
    assert r"SELECT [Resource ID] FROM [SOXRisk] WHERE [Name] = 'Target\'s Object\' OR 1=1'" in executed_query
    assert resolved_id == "777"

    # Case 4: dict with type and name
    mock_openpages_client.query.reset_mock()
    dict_payload = {"type": "SOXControl", "name": "Control's Rule' OR 'a'='a"}
    resolved_id = await generic_tools._resolve_association_value(dict_payload)
    assert mock_openpages_client.query.call_count == 1
    executed_query = mock_openpages_client.query.call_args[0][0]
    assert r"SELECT [Resource ID] FROM [SOXControl] WHERE [Name] = 'Control\'s Rule\' OR \'a\'=\'a'" in executed_query


@pytest.mark.asyncio
async def test_associate_objects_by_name_escapes_quotes(monkeypatch, generic_tools, mock_openpages_client):
    """Verify associate_objects escapes quotes when querying by name."""
    payload = "Issue's Name' OR 1=1"
    await generic_tools.associate_objects({
        "name": payload,
        "associations": [{"id": "123", "type": "SOXControl"}],
    })

    assert mock_openpages_client.query.call_count >= 1
    executed_query = mock_openpages_client.query.call_args_list[0][0][0]
    assert r"WHERE [Name] = 'Issue\'s Name\' OR 1=1'" in executed_query


@pytest.mark.asyncio
async def test_dissociate_objects_by_name_escapes_quotes(monkeypatch, generic_tools, mock_openpages_client):
    """Verify dissociate_objects escapes quotes when querying by name."""
    payload = "Issue's Name' OR 1=1"
    await generic_tools.dissociate_objects({
        "name": payload,
        "associations": [{"id": "123", "type": "SOXControl"}],
    })

    assert mock_openpages_client.query.call_count >= 1
    executed_query = mock_openpages_client.query.call_args_list[0][0][0]
    assert r"WHERE [Name] = 'Issue\'s Name\' OR 1=1'" in executed_query


@pytest.mark.asyncio
async def test_query_objects_escapes_all_filters(monkeypatch, generic_tools, mock_openpages_client):
    """Verify query_objects escapes text filters and dynamic filters.

    Date filters are not escaped but rejected outright by validate_date_param
    (see tests/test_system_field_filtering.py), so valid dates are used here.
    """
    
    await generic_tools.query_objects({
        "name": "Risk's Item",
        "title": "Title' OR 1=1",
        "description": "Desc' OR 'a'='a",
        "created_by": "user' OR 'admin'='admin",
        "creation_date_from": "2024-01-01",
        "creation_date_to": "2024-12-31",
        "last_modified_by": "mod'user",
        "last_modification_date_from": "2024-06-01",
        "last_modification_date_to": "2024-06-30",
        "location": "/OpenPages/Path's",
        "owner_filter": True,
        "filters": {
            "status": "Open' OR 'Closed",
            "categories": ["Audit's Cat", "Sec'urity"],
            "is_active": True,
            "score": 100,
        }
    })

    assert mock_openpages_client.query.call_count == 1
    executed_query = mock_openpages_client.query.call_args[0][0]
    
    # Check text and wildcard filters
    assert r"[Name] LIKE '%Risk\'s Item%'" in executed_query
    assert r"[Title] LIKE '%Title\' OR 1=1%'" in executed_query
    assert r"[Description] LIKE '%Desc\' OR \'a\'=\'a%'" in executed_query
    assert r"[Created By] = 'user\' OR \'admin\'=\'admin'" in executed_query
    
    # Check date filters
    assert r"[Creation Date] >= '2024-01-01'" in executed_query
    assert r"[Creation Date] <= '2024-12-31'" in executed_query
    assert r"[Last Modification Date] >= '2024-06-01'" in executed_query
    assert r"[Last Modification Date] <= '2024-06-30'" in executed_query
    
    # Check location and owner
    assert r"[Location] = '/OpenPages/Path\'s'" in executed_query
    assert r"[Owner] = 'AdminUser'" in executed_query
    
    # Check dynamic filters
    assert r"[status] = 'Open\' OR \'Closed'" in executed_query
    assert r"[categories] IN ('Audit\'s Cat', 'Sec\'urity')" in executed_query
    assert r"[is_active] = TRUE" in executed_query
    assert r"[score] = 100" in executed_query


@pytest.mark.asyncio
async def test_query_objects_rejects_invalid_filter_field(generic_tools, mock_openpages_client):
    """Verify query_objects raises ValueError on invalid/bracketed filter keys."""
    with pytest.raises(ValueError, match="forbidden characters"):
        await generic_tools.query_objects({
            "filters": {
                "BadField] WHERE 1=1 --": "val"
            }
        })

    assert mock_openpages_client.query.call_count == 0


@pytest.mark.asyncio
async def test_openpages_client_get_object_count_escaping_and_validation(monkeypatch):
    """Verify get_object_count validates identifiers and escapes values."""
    client = OpenPagesClient.__new__(OpenPagesClient)
    client.query = AsyncMock(return_value={"rows": [{"fields": [{"value": 42}]}]})
    client.logger = MagicMock()

    # Valid call with filter escaping
    count = await OpenPagesClient.get_object_count(
        client,
        object_type="SOXRisk",
        filter_field=["Status", "OPSS-Risk:Inherent Risk"],
        filter_value=["Active' OR 1=1", "High's Level"],
        library_path="/Path's/Risk",
    )
    assert count == 42
    executed_statement = client.query.call_args[0][0]
    assert r"SELECT COUNT(*) FROM [SOXRisk] WHERE [Status] = 'Active\' OR 1=1' AND [OPSS-Risk:Inherent Risk] = 'High\'s Level' AND  [Location] LIKE '/Path\'s/Risk%' " == executed_statement

    # Invalid object type raises ValueError before query
    with pytest.raises(ValueError, match="forbidden characters"):
        await OpenPagesClient.get_object_count(
            client,
            object_type="SOXRisk] WHERE 1=1 --",
        )

    # Invalid filter field raises ValueError before query
    with pytest.raises(ValueError, match="forbidden characters"):
        await OpenPagesClient.get_object_count(
            client,
            object_type="SOXRisk",
            filter_field=["Invalid]Field"],
            filter_value=["value"],
        )


@pytest.mark.asyncio
async def test_openpages_client_object_name_exists(monkeypatch):
    """Verify object_name_exists escapes name and validates type."""
    client = OpenPagesClient.__new__(OpenPagesClient)
    client.query = AsyncMock(return_value={"rows": [{"fields": [{"value": "Found"}]}]})

    exists = await OpenPagesClient.object_name_exists(
        client,
        name="Risk's Item",
        object_type="SOXRisk",
    )
    assert exists is True
    executed_statement = client.query.call_args[0][0]
    assert r"SELECT [Name] FROM [SOXRisk] WHERE [Name] = 'Risk\'s Item'" == executed_statement

    with pytest.raises(ValueError, match="forbidden characters"):
        await OpenPagesClient.object_name_exists(
            client,
            name="Risk",
            object_type="SOXRisk] --",
        )


@pytest.mark.asyncio
async def test_tool_handlers_upsert_copy_from_name_escapes_quotes(monkeypatch):
    """Verify the upsert copy_from-by-name lookup escapes quotes."""
    client = MagicMock()
    client.query = AsyncMock(return_value={"rows": []})

    monkeypatch.setattr(
        settings,
        "OPENPAGES_OBJECT_TYPES",
        [{"tool_prefix": "Issue", "type_id": "SOXIssue", "display_name": "Issue"}]
    )
    mock_tool = MagicMock()
    mock_tool.client = client
    mock_tool.type_id = "SOXIssue"
    mock_tool.path_prefix = "Issue"

    handlers = ToolHandlers({"Issue": mock_tool}, settings)

    await handlers.handle_generic_upsert_tool({
        "object_type": "Issue",
        "name": "New Issue",
        "copy_from": "Source' OR 1=1 --",
    })
    query_name = client.query.call_args[0][0]
    assert r"SELECT [Resource ID], [Name] FROM [SOXIssue] WHERE [Name] = 'Source\' OR 1=1 --' LIMIT 2" == query_name


@pytest.mark.asyncio
async def test_tool_handlers_upsert_copy_from_rejects_bracketed_type(monkeypatch):
    """Verify tool_handlers upsert copy_from rejects invalid type identifiers."""
    client = MagicMock()
    client.query = AsyncMock(return_value={"rows": []})

    monkeypatch.setattr(
        settings,
        "OPENPAGES_OBJECT_TYPES",
        [{"tool_prefix": "Issue", "type_id": "SOXIssue] WHERE 1=1 --", "display_name": "Issue"}]
    )
    mock_tool = MagicMock()
    mock_tool.client = client
    mock_tool.type_id = "SOXIssue] WHERE 1=1 --"
    mock_tool.path_prefix = "Issue"
    mock_tool.get_type_definition = AsyncMock(return_value={"field_definitions": []})
    mock_tool.upsert_object = AsyncMock(return_value=[{"type": "text", "text": "Created"}])

    handlers = ToolHandlers({"Issue": mock_tool}, settings)

    # When type_id is invalid, copy_from query is prevented
    await handlers.handle_generic_upsert_tool({
        "object_type": "Issue",
        "name": "New Issue",
        "copy_from": "SomeName",
    })
    assert client.query.call_count == 0


@pytest.mark.asyncio
async def test_query_objects_rejects_bracketed_type_id(mock_openpages_client):
    """Verify query_objects validates the object type identifier and prevents bracket breakout."""
    bad_tools = GenericObjectTools(mock_openpages_client, {
        "type_id": "SOXIssue] WHERE 1=1 --",
        "name": "Issue",
        "display_name": "Issue",
    })
    with pytest.raises(ValueError, match="forbidden characters"):
        await bad_tools.query_objects({})
    assert mock_openpages_client.query.call_count == 0


@pytest.mark.asyncio
async def test_upsert_name_with_backslash_quote_stays_one_literal(generic_tools, mock_openpages_client):
    """A backslash before a quote must not close the name literal early."""
    payload = "x\\' OR [Resource ID] = 1234"
    await generic_tools.upsert_object({"name": payload, "description": "New issue"})

    executed_query = mock_openpages_client.query.call_args[0][0]
    prefix = "SELECT [Resource ID], [Name] FROM [SOXIssue] WHERE [Name] = "
    assert executed_query.startswith(prefix)
    value, end = _read_quoted_string(executed_query[len(prefix):])
    assert value == payload
    assert executed_query[len(prefix) + end:] == " LIMIT 2"


@pytest.mark.asyncio
async def test_upsert_name_with_question_mark_is_escaped(generic_tools, mock_openpages_client):
    """A bare '?' is a syntax error in OpenPages, so it must be written as \\?."""
    await generic_tools.upsert_object({"name": "Is this a risk?", "description": "New issue"})

    executed_query = mock_openpages_client.query.call_args[0][0]
    assert r"WHERE [Name] = 'Is this a risk\?'" in executed_query


@pytest.mark.asyncio
async def test_upsert_update_with_trailing_backslash_is_rejected(generic_tools, mock_openpages_client):
    """An explicit update by a name ending in a backslash is refused before any query is sent."""
    result = await generic_tools.upsert_object({
        "operation": "update",
        "name": "Risk\\",
        "description": "Updated issue",
    })
    assert mock_openpages_client.query.call_count == 0
    assert "cannot end with a backslash" in result[0].text


@pytest.mark.asyncio
async def test_query_objects_trailing_backslash_cannot_swallow_next_filter(generic_tools, mock_openpages_client):
    """created_by ending in a backslash must not run on into the last_modified_by filter."""
    with pytest.raises(ValueError, match="cannot end with a backslash"):
        await generic_tools.query_objects({
            "created_by": "a\\",
            "last_modified_by": " OR [Resource ID] = 1234",
        })
    assert mock_openpages_client.query.call_count == 0


@pytest.mark.asyncio
async def test_query_objects_filters_with_backslash_quote_stay_separate(generic_tools, mock_openpages_client):
    """Two filters that each contain a backslash before a quote stay two separate literals."""
    created_by = "a\\' OR 1=1 --"
    last_modified_by = "b\\'c"
    await generic_tools.query_objects({
        "created_by": created_by,
        "last_modified_by": last_modified_by,
    })
    executed_query = mock_openpages_client.query.call_args[0][0]

    marker = "[Created By] = "
    start = executed_query.index(marker) + len(marker)
    value, end = _read_quoted_string(executed_query[start:])
    assert value == created_by
    rest = executed_query[start + end:]
    assert rest.startswith(" AND [Last Modified By] = ")

    start2 = len(" AND [Last Modified By] = ")
    value2, end2 = _read_quoted_string(rest[start2:])
    assert value2 == last_modified_by
    assert rest[start2 + end2:].lstrip().startswith("ORDER BY")


def _patch_field_mappings(monkeypatch, generic_tools, field_def_map, field_mapping=None):
    """Make the type definition return the given fields."""
    mapping = field_mapping if field_mapping is not None else {n: f"[{n}]" for n in field_def_map}
    monkeypatch.setattr(
        generic_tools,
        "_get_field_mappings",
        AsyncMock(return_value=(mapping, {}, field_def_map)),
    )


@pytest.mark.asyncio
async def test_query_objects_skips_schema_field_with_invalid_name(monkeypatch, generic_tools, mock_openpages_client):
    """A schema field name outside the allowlist is skipped, not fatal for the whole query."""
    _patch_field_mappings(monkeypatch, generic_tools, {
        "Status": {},
        "Bad] FROM [SOXIssue] --": {},
        "Cost %": {},
        "OPSS-Risk:Rating": {},
    })

    await generic_tools.query_objects({"fetch_all_properties": True})

    assert mock_openpages_client.query.call_count == 1
    executed_query = mock_openpages_client.query.call_args[0][0]
    assert "[Status]" in executed_query
    assert "[OPSS-Risk:Rating]" in executed_query
    assert "Bad]" not in executed_query
    assert "Cost %" not in executed_query


@pytest.mark.asyncio
async def test_query_objects_skips_invalid_requested_schema_field(monkeypatch, generic_tools, mock_openpages_client):
    """A requested field whose schema name is invalid is skipped; valid ones still run."""
    _patch_field_mappings(
        monkeypatch,
        generic_tools,
        field_def_map={},
        field_mapping={"Status": "[Status]", "Evil": "[Evil] FROM [SOXRisk] --"},
    )

    await generic_tools.query_objects({"fields": ["Status", "Evil"]})

    executed_query = mock_openpages_client.query.call_args[0][0]
    assert "[Status]" in executed_query
    assert "Evil" not in executed_query
    assert "SOXRisk" not in executed_query


@pytest.mark.asyncio
async def test_query_objects_skipped_field_log_has_no_field_name(monkeypatch, generic_tools, mock_openpages_client, caplog):
    """The warning reports a count only, never the rejected name."""
    _patch_field_mappings(monkeypatch, generic_tools, {"Secret] --": {}, "Status": {}})

    with caplog.at_level("WARNING"):
        await generic_tools.query_objects({"fetch_all_properties": True})

    assert "Skipped schema fields" in caplog.text
    assert "Secret" not in caplog.text


@pytest.mark.asyncio
async def test_upsert_auto_mode_trailing_backslash_name_returns_error_without_insert(generic_tools, mock_openpages_client):
    """Auto mode must not insert a duplicate when the name cannot be looked up."""
    result = await generic_tools.upsert_object({"name": "Risk\\", "description": "New issue"})

    assert mock_openpages_client.query.call_count == 0
    assert mock_openpages_client.create_object.call_count == 0
    assert "cannot end with a backslash" in result[0].text


def test_backslash_escaping_rule_matches_helper():
    """The text shown to the model must describe the same rules the helper applies."""
    from src.app.mcp.docs.documentation_resources import query_string_escaping_rule

    rule = query_string_escaping_rule("backslash")
    assert "\\'" in rule
    assert "\\?" in rule
    assert "cannot end with a backslash" in rule
    # OpenPages has no escape for a backslash, so the text must not teach one.
    assert "'\\\\\\\\'" not in rule
    assert "Escape a literal backslash" not in rule
    assert query_string_escaping_rule() == rule
