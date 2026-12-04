# (C) Copyright IBM Corp. 2025, 2026.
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
OpenPages MCP Server Implementation

This module implements a Model Context Protocol (MCP) server
that interfaces with IBM OpenPages to provide tools for managing issues,
controls, and other OpenPages objects.

Refactored to use modular components for better maintainability.
"""

import asyncio
import json
import logging
import os
import pathlib
import time
from typing import Any, Dict, List, Literal, Optional, Tuple, Union

from src.app.config.settings import Settings, settings
from src.app.core.openpages_client import OpenPagesClient
from src.app.mcp.ai_audit import build_ai_audit_schema
from src.app.mcp.context import build_context_schema, build_full_context_schema
from src.app.mcp.docs.documentation_resources import query_string_escaping_rule
from src.app.mcp.prompt_handlers import PromptHandlers
from src.app.mcp.request_processor import RequestProcessor
from src.app.mcp.resource_handlers import ResourceHandlers
from src.app.mcp.schema_builder import SchemaBuilder
from src.app.mcp.skills.skill_registry import SkillRegistry
from src.app.mcp.tool_handlers import ToolHandlers
from src.app.tools.generic_object_tools import GenericObjectTools
from src.app.tools.query_tool import QueryTool
from src.app.tools.workflow_tools import WorkflowTools
from src.app.utils import build_tool_name

# Version information
__version__ = "1.0.0"

# Configure logging
logger = logging.getLogger(__name__)


class MCPServer:
    """
    MCP Server implementation
    
    This class implements a Model Context Protocol (MCP) server that interfaces
    with IBM OpenPages. It provides tools for OpenPages objects, such as issues, controls, etc through a JSON-RPC interface.
    
    Supports both local (stdio) and remote (HTTP) transport modes.
    """
    
    def __init__(self, custom_settings: Optional[Settings] = None) -> None:
        """
        Initialize the MCP server
        
        Sets up the OpenPages client, initializes tool modules, and loads the tools schema.
        
        Args:
            custom_settings: Optional custom settings object to use instead of global settings
        """
        logger.info("=== Initializing MCP Server ===")
        
        # Use provided settings or fall back to global settings
        self.settings = custom_settings if custom_settings else settings
        
        # Track background tasks for graceful shutdown
        self._background_loader_task: Optional[asyncio.Task] = None
        
        # Create OpenPages client
        base_url = self.settings.OPENPAGES_BASE_URL
        if base_url and not (base_url.startswith('http://') or base_url.startswith('https://')):
            base_url = 'https://' + base_url
            logger.info(f"Added https:// protocol to base URL: {base_url}")
        
        logger.info(f"Using OpenPages base URL: {base_url}")
        
        # Initialize the OpenPages client
        try:
            self.client = OpenPagesClient(
                base_url,
                self.settings.OPENPAGES_AUTHENTICATION_TYPE,
                self.settings.OPENPAGES_USERNAME,
                self.settings.OPENPAGES_PASSWORD,
                self.settings.OPENPAGES_APIKEY,
                self.settings.OPENPAGES_AUTHENTICATION_URL,
                custom_settings=self.settings,
                instance_name=self.settings.OPENPAGES_INSTANCE_NAME
            )
            logger.debug("OpenPages client initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize OpenPages client: {e}")
            raise RuntimeError(f"Failed to initialize OpenPages client: {e}")
        
        # Initialize modular components first (schema_builder needed by tools)
        self.schema_builder = SchemaBuilder(
            self.client,
            max_cache_size=self.settings.SCHEMA_CACHE_MAX_SIZE,
            cache_ttl=self.settings.SCHEMA_CACHE_TTL
        )
        
        # Initialize skill registry if enabled
        if self.settings.SKILLS_ENABLED:
            self.skill_registry = SkillRegistry(
                self.settings.SKILLS_DIR,
                max_file_size=self.settings.SKILLS_MAX_FILE_SIZE
            )
        else:
            self.skill_registry = None

        # Initialize workflow tools
        self.workflow_tools = WorkflowTools(self.client)

        # Initialize tool modules
        try:
            self.object_tools = {}
            for obj_config in self.settings.OPENPAGES_OBJECT_TYPES:
                obj_type = obj_config.get("type_id")
                tool_prefix = obj_config.get("tool_prefix")
                if obj_type and tool_prefix:
                    self.object_tools[tool_prefix] = GenericObjectTools(self.client, obj_config, self.schema_builder)
                    logger.debug(f"Initialized dynamic tool for {obj_type} with prefix {tool_prefix}")
            
            # Initialize OpenPages query tool
            self.query_tool = QueryTool(self.client)
            logger.debug("Initialized OpenPages query tool")
            
            logger.debug("Tool modules initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize tool modules: {e}")
            raise RuntimeError(f"Failed to initialize tool modules: {e}")
        
        # Initialize auth service
        from src.app.auth.service import AuthService
        self.auth_service = AuthService(self.settings, self.client)

        # Initialize remaining modular components
        self.resource_handlers = ResourceHandlers(
            self.schema_builder,
            self.settings,
            skill_registry=self.skill_registry
        )
        self.prompt_handlers = PromptHandlers(self.settings)

        # Pass resource_handlers and self reference to tool handlers
        self.tool_handlers = ToolHandlers(
            self.object_tools,
            self.settings,
            self.query_tool,
            self.resource_handlers,
            mcp_server=self,
            auth_service=self.auth_service,
            workflow_tools=self.workflow_tools,
            skill_registry=self.skill_registry
        )
        
        # Load tools schema from JSON file
        self._load_tools_schema()
        
        # Initialize request processor with tools and callback
        self.request_processor = RequestProcessor(
            __version__,
            self.tools,
            self.tool_handlers,
            self.resource_handlers,
            self.prompt_handlers,
            dynamic_schemas_loaded=False,
            list_tools_callback=self._handle_list_tools_with_schema_loading
        )
        
        # Flag to indicate if dynamic schemas have been loaded
        self.dynamic_schemas_loaded: bool = False
        
        logger.info(f"MCP Server initialized. Base tools loaded: {len(self.tools)}, Dynamic schemas loaded: {self.dynamic_schemas_loaded}")
        
    def _build_openpages_query_description(self) -> str:
        """
        Build dynamic OpenPages query tool description based on configured object types
        """
        object_types = []
        for obj_config in self.settings.OPENPAGES_OBJECT_TYPES:
            type_id = obj_config.get("type_id", "")
            display_name = obj_config.get("display_name", "")
            if type_id:
                desc = f"[{type_id}]"
                if display_name and display_name != type_id:
                    desc += f" - {display_name}"
                object_types.append(desc)
        
        limit = getattr(self.settings, "OBJECT_TYPE_ENUM_LIMIT", 25)
        if not isinstance(limit, int):
            limit = 25
        if object_types:
            overflow_note = (
                f"\n- ... and {len(object_types) - limit} more — read openpages://catalog/object_types for the full list"
                if len(object_types) > limit else ""
            )
            object_types_section = (
                "CONFIGURED OBJECT TYPES (available in this instance):\n"
                + "\n".join(f"- {ot}" for ot in object_types[:limit])
                + overflow_note
            )
        else:
            object_types_section = """EXAMPLE OBJECT TYPES (OpenPages supports many object types - these are common examples):
- [ObjectTypeA] - First object type
- [ObjectTypeB] - Second object type
- [ObjectTypeC] - Third object type
- [ObjectTypeD] - Fourth object type
- [ObjectTypeE] - Fifth object type
- [ObjectTypeF] - Sixth object type
- Any custom object types defined in your OpenPages instance"""
        
        escape_style = getattr(self.settings, "OPENPAGES_QUERY_ESCAPE_STYLE", "backslash")
        if not isinstance(escape_style, str):
            escape_style = "backslash"
        string_escaping = query_string_escaping_rule(escape_style)
        
        return f"""Execute queries against OpenPages using the OpenPages query language.

STRING LITERALS: {string_escaping} Reserved words inside properly quoted values are data, not commands.

DOCUMENTATION: Read openpages://docs/query_syntax for complete syntax, examples, and best practices.

⚠️ MANDATORY WORKFLOW FOR JOIN QUERIES:

When user asks to find objects "under" or "within" another object (e.g., "action items under risk RB-01-Risk00189"):

**STEP 1: Get Parent Object's Resource ID FIRST**
- Query parent by Name to get Resource ID: SELECT [ParentType].[Resource ID] FROM [ParentType] WHERE [ParentType].[Name] = 'parent-name'
- CRITICAL: ANCESTOR queries REQUIRE numeric Resource ID, NOT Name
- Example: SELECT [SOXRisk].[Resource ID] FROM [SOXRisk] WHERE [SOXRisk].[Name] = 'RB-01-Risk00189'

**STEP 2: Read Schema for Field Names**
- get_resource tool with openpages://schema/{{ChildType}} to get EXACT field names
- Field names are case-sensitive and may have prefixes (e.g., [OPSS-AI:Status])
- DO NOT assume field names - they vary by instance

**STEP 3: Check Relationships (Optional - for PARENT/CHILD only)**
- Read openpages://catalog/relationships OR openpages://schema/{{ParentType}}
- Catalog format: {{"type":"ParentType","parent":["TypeA"],"child":["TypeB"]}}
- Look for ChildType in the "parent" or "child" arrays
- If ChildType NOT in arrays → Use ANCESTOR (recommended for multi-level)

**STEP 4: Execute JOIN Query**
- Use ANCESTOR for multi-level hierarchies (simpler, no intermediate types needed)
- ANCESTOR syntax: FROM [ParentType] JOIN [ChildType] ON ANCESTOR([ParentType]) WHERE [ParentType].[Resource ID] = numeric_id
- Resource ID must be NUMERIC (no quotes): WHERE [SOXRisk].[Resource ID] = 8228
- Use exact field names from schema: [OPSS-AI:Status], not [Status]

💡 **RECOMMENDED: Use ANCESTOR for multi-level hierarchies**
- Simpler: No need to know intermediate object types
- Single query: Gets all descendants regardless of depth
- Example: Risk→Task works even if path is Risk→Control→Task

**Complete Example: "Find action items under risk RB-01-Risk00189"**

Step 1: Get Resource ID
Query: SELECT [SOXRisk].[Resource ID] FROM [SOXRisk] WHERE [SOXRisk].[Name] = 'RB-01-Risk00189'
Result: Resource ID = 8228

Step 2: Read schema for exact field names
get_resource: openpages://schema/SOXTask
Result: Fields are [OPSS-AI:Status], [OPSS-AI:Due Date], [OPSS-AI:Assignee]

Step 3: Execute ANCESTOR query with numeric Resource ID
Query: SELECT [SOXTask].[Resource ID], [SOXTask].[Name], [SOXTask].[OPSS-AI:Status] FROM [SOXRisk] JOIN [SOXTask] ON ANCESTOR([SOXRisk]) WHERE [SOXRisk].[Resource ID] = 8228

⚠️ COMMON MISTAKES TO AVOID:
1. ❌ Using Name in ANCESTOR: WHERE [SOXRisk].[Name] = 'RB-01-Risk00189'
   ✅ Use Resource ID: WHERE [SOXRisk].[Resource ID] = 8228
2. ❌ Quotes around Resource ID: WHERE [SOXRisk].[Resource ID] = '8228'
   ✅ No quotes (numeric): WHERE [SOXRisk].[Resource ID] = 8228
3. ❌ Assuming field names: [Status], [Due Date]
   ✅ Read schema first: [OPSS-AI:Status], [OPSS-AI:Due Date]
4. ❌ Claiming relationships exist without checking
   ✅ Read catalog/schema to verify relationships

SCHEMA WORKFLOW: Read openpages://catalog/object_types to discover available types (format: {{"types":[{{"name":"SOXTask","label":"Action Item"}}]}}). For relationships between types, read openpages://catalog/relationships (format: {{"rels":[{{"type":"SOXTask","parent":["SOXIssue"],"child":["SOXDocument"]}}]}}). For detailed field information, read openpages://schema/{{ObjectType}}. Cache for the session.

{object_types_section}

BASIC SYNTAX: SELECT [fields] FROM [ObjectType] WHERE [conditions]
• Enclose names in [square brackets]
• Use full qualification: [ObjectType].[FieldName]
• Case-sensitive - must match schema exactly
• NO aliases (AS keyword not supported)

Data Types:
• Strings: 'text' (single quotes)
• Numbers: 123, 45.67
• Dates: 'YYYY-MM-DD' (e.g., '2026-02-08')
• Booleans: TRUE, FALSE
• NULL: NULL

Operators:
=, <>, <, >, <=, >=, LIKE, IN, IS NULL, IS NOT NULL, AND, OR, NOT

Examples:
SELECT [ObjectType].[Resource ID], [ObjectType].[Name]
FROM [ObjectType]
WHERE [ObjectType].[Status] = 'Active'
ORDER BY [ObjectType].[Name]

## COUNTING RECORDS

When users ask "how many" or request counts, use COUNT queries for efficiency:

Simple Count:
SELECT COUNT(*) FROM [ObjectType] WHERE [ObjectType].[Status] = 'Active'

Grouped Count:
SELECT [ObjectType].[Status], COUNT(*)
FROM [ObjectType]
GROUP BY [ObjectType].[Status]
ORDER BY COUNT(*) DESC

⚠️ COUNT Limitation: Cannot be used with JOIN operations (see RESTRICTIONS)

## HIERARCHICAL JOINS

⚠️ CRITICAL: Read openpages://catalog/relationships or openpages://schema/{{ObjectType}} BEFORE constructing JOIN queries!

The relationships catalog shows minimal relationship info: {{"direction": "parent|child", "type": "TargetType"}}

DECISION LOGIC - When to use PARENT vs ANCESTOR:

1. Check openpages://catalog/relationships or schema for direct relationship:
   - Catalog format: {{"type":"SourceType","parent":["TypeA"],"child":["TypeB"]}}
   - If TargetType in "child" array → Use PARENT (one level only)
   - If TargetType in "parent" array → Use CHILD (one level only)

2. If NO direct relationship found:
   - **PREFER ANCESTOR** - Simpler, no need to know intermediate types
   - Alternative: Chain multiple PARENT joins (complex, requires knowing all intermediate types)

💡 ANCESTOR Benefits:
- Works without knowing intermediate object types
- Single query for all descendants at any depth
- Simpler to construct and maintain

⚠️ NOTE: DESCENDANT is NOT supported. Use ANCESTOR instead for multi-level hierarchies.

SYNTAX PATTERNS:

Direct Parent (navigate UP one level):
FROM [ChildType] JOIN [ParentType] ON CHILD([ChildType])
Example: FROM [ObjectTypeB] JOIN [ObjectTypeA] ON CHILD([ObjectTypeB])

Direct Children (navigate DOWN one level):
FROM [ParentType] JOIN [ChildType] ON PARENT([ParentType])
Example: FROM [ObjectTypeA] JOIN [ObjectTypeB] ON PARENT([ObjectTypeA])

Indirect Children (RECOMMENDED - ALL descendants at any level):
FROM [ParentType] JOIN [ChildType] ON ANCESTOR([ParentType]) WHERE [ParentType].[Resource ID] = numeric_id
Example: FROM [ObjectTypeA] JOIN [ObjectTypeC] ON ANCESTOR([ObjectTypeA]) WHERE [ObjectTypeA].[Resource ID] = 12345
Gets all ObjectTypeC under ObjectTypeA, regardless of intermediate levels (ObjectTypeB, etc.)

⚠️ ANCESTOR RESTRICTIONS:
  - MUST filter by Resource ID: WHERE [ParentType].[Resource ID] = numeric_id (NO quotes, NO Name field)
  - Resource ID must be NUMERIC without quotes (e.g., 8228, not '8228')
  - Cannot use Name field: WHERE [ParentType].[Name] = 'xyz' will FAIL
  - Only ONE JOIN allowed
  - Cannot use OUTER JOIN
  - Cannot SELECT/filter on [ParentType] (except Resource ID)
  - Slower than PARENT - use only when needed

Examples:
Direct parent: FROM [ObjectTypeC] JOIN [ObjectTypeB] ON CHILD([ObjectTypeC])
Direct child: FROM [ObjectTypeA] JOIN [ObjectTypeB] ON PARENT([ObjectTypeA])
Indirect children: FROM [ObjectTypeA] JOIN [ObjectTypeC] ON ANCESTOR([ObjectTypeA]) WHERE [ObjectTypeA].[Resource ID] = 1234
With filters: FROM [ObjectTypeA] JOIN [ObjectTypeB] ON PARENT([ObjectTypeA]) WHERE [ObjectTypeA].[Status] = 'Active'

⚠️ CRITICAL REMINDERS:
- ANCESTOR requires Resource ID (numeric, no quotes): WHERE [Type].[Resource ID] = 8228
- PARENT/CHILD can use Name: WHERE [Type].[Name] = 'name-value'
- Always read schema BEFORE constructing queries to get exact field names
- Field names are case-sensitive and may include prefixes

## RESTRICTIONS

NOT Supported:
• Aliases (AS keyword)
• DISTINCT, TOP, LIMIT, OFFSET in query (use tool parameters instead)
• Aggregates with JOIN (query separately and count in code)
• Subqueries, CTEs, UNION

## COMMON ERRORS

"Query failed to be transformed" → Check PARENT/CHILD argument (must be FROM type)
"Invalid Field" → Field name doesn't match schema (verify cached schema)
"Aggregate functions cannot be used" → Remove aggregates from multi-type queries
"""
    
    def _load_tools_schema(self) -> None:
        """
        Initialize base tools schema and dynamically add tools for configured object types
        """
        logger.info(f"Initializing base tools schema (exposure mode: {self.settings.TOOL_EXPOSURE_MODE})")
        
        # Get context schema to add to all tools (only auth context variables)
        context_properties = build_context_schema()
        full_context_properties = build_full_context_schema()
        
        # Check tool exposure mode
        exposure_mode = self.settings.TOOL_EXPOSURE_MODE.lower()
        
        # Start with base tools (always available)
        self.tools = [
            {
                "name": "echo",
                "description": "Echo the input text. Accepts optional context variables.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "description": "Echo the input text. Accepts optional context variables."
                        },
                        **context_properties
                    },
                    "required": ["text"]
                }
            },
            {
                "name": "get_context",
                "description": (
                    "Returns the current OpenPages UI context: the object the user is viewing "
                    "(type, ID, name), the current view type and name, workflow stage, user "
                    "identity, locale, base URL, and any errors/alerts currently shown in the UI "
                    "(op_errors; a JSON array of alert objects, or a JSON-encoded string of one). "
                    "Call this when the user asks about an error, warning or failure on screen. "
                    "Call this FIRST whenever the user's request involves the current object, "
                    "current view, or phrases like 'what I'm on', 'this risk/control/issue', "
                    "'summarize current', or any context-aware action. "
                    "Also call this when the user refers to themselves ('me', 'my', 'assigned to me') "
                    "to get op_username. "
                    "Do NOT pass context variables manually to other tools — call this tool "
                    "to retrieve them, then use the returned values in subsequent tool calls."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        **full_context_properties
                    },
                    "required": []
                }
            },
            {
                "name": "list_resources",
                "description": "List all available OpenPages resources including object type schemas and the object types catalog. Use this to discover what resources are available before accessing them. This tool provides the same information as the resources/list endpoint for MCP clients that cannot use that endpoint.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        **context_properties
                    },
                    "required": []
                }
            },
            {
                "name": "get_resource",
                "description": "Get a resource by its URI. Resources include object type schemas (openpages://schema/{ObjectType}), the object types catalog (openpages://catalog/object_types), and the object relationships catalog (openpages://catalog/relationships). ⚠️ CRITICAL: You MUST call this tool to get exact field names BEFORE constructing ANY query. Field names vary by instance and may include field group prefixes (e.g., [OPSS-Iss:Status]). DO NOT assume field names - always verify against the schema. This tool provides the same information as the resources/read endpoint for MCP clients that cannot use that endpoint. 💡 PERFORMANCE TIP: Start with mode='compact' for 5-10x faster response. Automatically switch to mode='full' if user asks about fields not in compact schema or needs enum values.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "uri": {
                            "type": "string",
                            "description": "The resource URI to retrieve. Examples: 'openpages://schema/ObjectTypeA', 'openpages://catalog/object_types', 'openpages://catalog/relationships'. Use list_resources to see available URIs."
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["full", "compact"],
                            "description": "Schema mode: 'compact' (default, only required/system fields, 70-90% smaller) or 'full' (all fields with enum values). Start with compact, then automatically switch to full when user asks about fields not in compact schema or needs enum values/optional fields."
                        },
                        **context_properties
                    },
                    "required": ["uri"]
                }
            }
        ]

        # Add list_skills and get_skill if skills enabled
        if self.settings.SKILLS_ENABLED:
            self.tools.append({
                "name": "list_skills",
                "description": "List the GRC playbooks (skills) available on this server. Call this first when the user asks for a multi-step GRC job (triage, assessment, remediation planning) to check whether a playbook covers it. Returns name + one-line description for each skill.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        **context_properties
                    },
                    "required": []
                }
            })
            self.tools.append({
                "name": "get_skill",
                "description": "Read a GRC playbook and follow its steps. Returns the full skill instructions only — the server never executes them; the agent reads them and then acts through the normal GRC tools. Use list_skills first to discover available skills. Optionally pass a reference filename to retrieve a specific deep-detail reference document attached to the skill.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Skill name as returned by list_skills (e.g. 'regulatory-change-triage')"
                        },
                        "reference": {
                            "type": "string",
                            "description": "Optional: filename of a reference document within the skill (e.g. 'rcm-field-mapping.md'). Omit to get the main SKILL.md."
                        },
                        **context_properties
                    },
                    "required": ["name"]
                }
            })
        
        # Add execute_openpages_query tool if mode is "all" or "ontology_based"
        if exposure_mode in ["all", "ontology_based"]:
            logger.info("Adding generic execute_openpages_query tool")
            self.tools.append({
                "name": "execute_openpages_query",
                "description": self._build_openpages_query_description(),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "OpenPages query language statement. ⚠️ CRITICAL: NEVER use aliases or AS keyword - they are NOT supported. ✅ ALWAYS use full object type names: [ObjectType].[FieldName] everywhere in the query. ⚠️ You MUST call get_resource tool BEFORE constructing this query to get exact field names. Field names are case-sensitive and may include field group prefixes. MUST enclose all entity names in square brackets. WRONG: FROM [ObjectTypeA] AS [c] | CORRECT: FROM [ObjectTypeA]. Example: SELECT [ObjectType].[Resource ID], [ObjectType].[Name] FROM [ObjectType] JOIN [OtherType] ON PARENT([ObjectType]) WHERE [ObjectType].[Group-Name:Field-Name]= 'Active'. Escape apostrophes using the configured string-escaping rule in this tool's description."
                        },
                        "offset": {
                            "type": "integer",
                            "description": "Result offset for pagination (default: 0)",
                            "minimum": 0
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of results to return (default: 20, max: 500)",
                            "minimum": 1,
                            "maximum": 500
                        },
                        "format": {
                            "type": "string",
                            "enum": ["table", "json", "list"],
                            "description": "Output format: 'table' (default), 'json', or 'list'"
                        },
                        **context_properties
                    },
                    "required": ["query"]
                }
            })
        else:
            logger.info("Skipping generic execute_openpages_query tool (exposure mode: type_based)")
        
        # Always add delete tool (no type-specific equivalent)
        logger.info("Adding generic delete tool (always available)")
        self._add_generic_delete_tool()
        
        # Add generic tools if mode is "all" or "ontology_based"
        if exposure_mode in ["all", "ontology_based"]:
            logger.info("Adding generic upsert, associate, dissociate, trigger_rules, and workflow tools")
            self._add_generic_upsert_tool()
            self._add_generic_associate_dissociate_tools()
            self._add_generic_trigger_rules_tool()
            self._add_workflow_tools()
        else:
            logger.info("Skipping generic upsert/associate/dissociate/workflow tools (exposure mode: type_based)")

        # Add type-specific tools if mode is "all" or "type_based"
        if exposure_mode in ["all", "type_based"]:
            logger.info("Adding type-specific upsert and query tools")
            self._add_dynamic_tools_to_schema()
        else:
            logger.info("Skipping type-specific tools (exposure mode: ontology_based)")
    
    def _add_generic_delete_tool(self) -> None:
        """Add generic delete_object tool."""
        logger.info("Adding generic delete tool")
        
        object_type_enum = []
        object_type_descriptions = []
        
        for obj_config in self.settings.OPENPAGES_OBJECT_TYPES:
            tool_prefix = obj_config.get("tool_prefix")
            type_id = obj_config.get("type_id")
            display_name = obj_config.get("display_name", tool_prefix)
            
            if tool_prefix:
                object_type_enum.append(tool_prefix)
                object_type_descriptions.append(f"'{tool_prefix}' ({type_id} - {display_name})")
        
        namespace = self.settings.NAMESPACE
        tool_name = build_tool_name("delete_object", namespace)
        
        limit = getattr(self.settings, "OBJECT_TYPE_ENUM_LIMIT", 25)
        if not isinstance(limit, int):
            limit = 25
        types_list = ", ".join(object_type_descriptions[:limit])
        if len(object_type_descriptions) > limit:
            types_list += f", and {len(object_type_descriptions) - limit} more (see openpages://catalog/object_types)"
        
        context_properties = build_context_schema()
        ai_audit_properties = build_ai_audit_schema()
        
        self.tools.append({
            "name": tool_name,
            "description": f"Delete any configured object in OpenPages by resource ID, path, or name. Read openpages://catalog/object_types for the list of available object types. If multiple objects match the name, an error will be returned with the list of matches. Accepts optional context variables.\n## AI AUDITING\nSend 'update_rationale' with every write you make on a user's behalf: one or two plain sentences saying why you made the change. It is recorded in the OpenPages audit log for compliance auditors. It never appears on the object itself.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "object_type": {
                        "type": "string",
                        "description": "Type of object to delete (e.g., 'SOXIssue' or 'Issue'). Accepts the technical type name, tool prefix, or display label as returned by openpages://catalog/object_types."
                    },
                    "resource_id": {
                        "type": "string",
                        "description": "Resource ID of the object to delete (one of resource_id, path, or name is required)"
                    },
                    "path": {
                        "type": "string",
                        "description": "Full path of the object to delete (one of resource_id, path, or name is required)"
                    },
                    "name": {
                        "type": "string",
                        "description": "Name of the object to delete. If multiple objects have the same name, an error will be returned (one of resource_id, path, or name is required)"
                    },
                    **ai_audit_properties,
                    **context_properties
                },
                "required": ["object_type", "update_rationale"]
            }
        })
        logger.info(f"Added generic {tool_name} tool")
    
    def _add_generic_upsert_tool(self) -> None:
        """Add generic upsert_object tool."""
        logger.info("Adding generic upsert tool")
        
        object_type_enum = []
        object_type_descriptions = []
        
        for obj_config in self.settings.OPENPAGES_OBJECT_TYPES:
            tool_prefix = obj_config.get("tool_prefix")
            type_id = obj_config.get("type_id")
            display_name = obj_config.get("display_name", tool_prefix)
            
            if tool_prefix:
                object_type_enum.append(tool_prefix)
                object_type_descriptions.append(f"'{tool_prefix}' ({type_id} - {display_name})")
        
        namespace = self.settings.NAMESPACE
        tool_name = f"{namespace}_upsert_object" if namespace else "upsert_object"
        
        context_properties = build_context_schema()
        ai_audit_properties = build_ai_audit_schema()
        
        self.tools.append({
            "name": tool_name,
            "description": f"""Create or update any configured object in OpenPages (upsert operation).
Read openpages://catalog/object_types for the list of available object types.

## QUICK START
1. Read schema ONCE: openpages://schema/{{ObjectType}} → cache field names, types, enum values
2. Provide 'name' (required) and 'fields' object with schema-based field names
3. For NEW objects: Must specify primaryParentId OR (primaryParentType + primaryParentName) OR copy_from

## COPYING/DUPLICATING OBJECTS
• Use 'copy_from' parameter with source object's Resource ID, full path, or name
• All properties (parent, fields, description) are copied automatically
• Override any field by explicitly providing it in the request
• Supports: Resource ID (e.g., '10509'), full path (e.g., '/issue-IS001-001'), or name (e.g., 'issue-IS001-001')
• Example: {{"object_type": "SOXIssue", "name": "New-Issue", "copy_from": "10509"}}


## OPERATION MODE
Auto-detects insert vs update:
• Has 'id' or 'path' and exists → UPDATE
• 'name' matches one object → UPDATE
• Otherwise → INSERT

Override with 'operation' parameter: 'insert', 'update', or 'auto' (default)

## FIELD REQUIREMENTS
Schema-Based (read schema first):
• Field names: Case-sensitive, include prefixes (e.g., 'FieldGroup:FieldName')
• Enum fields: Use exact 'name' from schema's enum_values array
• Data types: Match schema (STRING_TYPE, ENUM_TYPE, INTEGER_TYPE, DATE_TYPE, etc.)

New Objects Only:
• primaryParentId: Resource ID or full path (e.g., '10101' or '/_op_sox/Folder')
• OR primaryParentType + primaryParentName: Type and name combination
On update, a new primaryParentId (or primaryParentType + primaryParentName) moves the record to that parent.

## ENUM VALUES
• ENUM_TYPE: Single string (e.g., 'Value1')
• MULTI_VALUE_ENUM: Array of strings (e.g., ['Value1', 'Value2'])
• Get valid values from schema's enum_values array

## AI AUDITING
Send 'update_rationale' with every write you make on a user's behalf: one or two plain sentences saying why you made the change. It is recorded in the OpenPages audit log for compliance auditors. It is NOT the object's 'description' field and never appears on the object — do not put the same text in both.

Accepts optional context variables.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "object_type": {
                        "type": "string",
                        "description": "Type of object to upsert (e.g., 'SOXIssue' or 'Issue'). Accepts the technical type name, tool prefix, or display label as returned by openpages://catalog/object_types."
                    },
                    "name": {
                        "type": "string",
                        "description": "Name of the object (required)"
                    },
                    "id": {
                        "type": "string",
                        "description": "Resource ID for direct lookup (optional). If provided and exists, will update; if doesn't exist, will insert."
                    },
                    "path": {
                        "type": "string",
                        "description": "Full path for lookup (optional). If provided and exists, will update; if doesn't exist, will insert."
                    },
                    "operation": {
                        "type": "string",
                        "enum": ["insert", "update", "auto"],
                        "description": "Operation mode: 'insert' (force create), 'update' (force update), or 'auto' (intelligent decision, default)"
                    },
                    "copy_from": {
                        "type": "string",
                        "description": "Resource ID, full path, or name of an existing object to copy properties from. Supports: Resource ID (e.g., '10509'), full path (e.g., '/issue-IS001-001' or 'Issue/issue-IS001-001'), or name (e.g., 'issue-IS001-001'). When specified, all fields (including primaryParentId, description, title, and custom fields) will be copied from the source object. You can override any field by explicitly providing it. If multiple objects have the same name, use Resource ID or path instead. This is useful for duplicating objects."
                    },
                    "primaryParentId": {
                        "type": "string",
                        "description": "🔴 REQUIRED FOR NEW OBJECTS (unless using copy_from): The main hierarchical parent (typically for folder location). Supports: Resource ID (e.g., '10101'), full path (e.g., '/_op_sox/Project/Default/Folder'), or use primaryParentType+primaryParentName instead. For ADDITIONAL/SECONDARY parents, use associateParent_* fields. When creating a new object, you MUST provide either this field OR both primaryParentType+primaryParentName OR use copy_from parameter."
                    },
                    "primaryParentType": {
                        "type": "string",
                        "description": "🔴 REQUIRED FOR NEW OBJECTS (with primaryParentName): Type of the main parent object. Alternative to primaryParentId. When creating a new object, you MUST provide this field along with primaryParentName if not using primaryParentId. For additional parents, use associateParent_* fields. Example: 'SOXBusEntity', 'SOXProcess'"
                    },
                    "primaryParentName": {
                        "type": "string",
                        "description": "🔴 REQUIRED FOR NEW OBJECTS (with primaryParentType): Name of the main parent object. Alternative to primaryParentId. When creating a new object, you MUST provide this field along with primaryParentType if not using primaryParentId. For additional parents, use associateParent_* fields."
                    },
                    "title": {
                        "type": "string",
                        "description": "Title of the object (optional)"
                    },
                    "description": {
                        "type": "string",
                        "description": "Description of the object (optional)"
                    },
                    "fields": {
                        "type": "object",
                        "description": "🔴 SCHEMA-BASED FIELDS ONLY: Dynamic field values as key-value pairs. ALL field names and values MUST come from the object type's schema (retrieved via get_resource). Field names must match exactly as defined in the schema (including any prefixes). For ENUM_TYPE fields, use exact 'name' values from the schema's enum_values array. Example: {'FieldGroup:FieldName1': 'StringValue', 'FieldGroup:FieldName2': 'EnumValue', 'FieldGroup:FieldName3': 'user@example.com'}",
                        "additionalProperties": True
                    },
                    **ai_audit_properties,
                    **context_properties
                },
                "required": ["object_type", "name", "update_rationale"]
            }
        })
        logger.info(f"Added generic {tool_name} tool")

    def _add_generic_associate_dissociate_tools(self) -> None:
        """Add generic associate and dissociate tools."""
        logger.info("Adding generic associate and dissociate tools")
        
        namespace = self.settings.NAMESPACE
        context_properties = build_context_schema()
        
        associate_tool_name = build_tool_name("associate_objects", namespace)
        dissociate_tool_name = build_tool_name("dissociate_objects", namespace)
        
        self.tools.append({
            "name": associate_tool_name,
            "description": "Associate objects in OpenPages using parent/child relationships. Read openpages://catalog/object_types for the list of available object types. ⚠️ CRITICAL: You MUST read the resource schema (openpages://schema/{ObjectType}) BEFORE using this tool to discover available associations. The schema shows the exact OpenPages type IDs (e.g., 'SOXRisk', 'SOXControl') and which relationship types are valid. Use the type IDs from the schema, NOT the tool_prefix values. Only Parent and Child relationship types are supported by the OpenPages REST API. Accepts optional context variables.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "object_type": {
                        "type": "string",
                        "description": "Type of source object (e.g., 'SOXIssue'). Use the technical type name as returned by openpages://catalog/object_types."
                    },
                    "resource_id": {
                        "type": "string",
                        "description": "Resource ID of the source object (one of resource_id, path, or name is required)"
                    },
                    "path": {
                        "type": "string",
                        "description": "Full path of the source object (one of resource_id, path, or name is required)"
                    },
                    "name": {
                        "type": "string",
                        "description": "Name of the source object (one of resource_id, path, or name is required)"
                    },
                    "associations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "relationship_type": {
                                    "type": "string",
                                    "enum": ["Parent", "Child"],
                                    "description": "Type of relationship: 'Parent' or 'Child' (only these are supported by REST API). Check the resource schema to see which relationship types are available for this object type."
                                },
                                "target_id": {
                                    "type": "string",
                                    "description": "Resource ID of target object (one of target_id, target_name, or target_path is required)"
                                },
                                "target_name": {
                                    "type": "string",
                                    "description": "Name of target object (requires target_type)"
                                },
                                "target_path": {
                                    "type": "string",
                                    "description": "Full path to target object"
                                },
                                "target_type": {
                                    "type": "string",
                                    "description": "OpenPages type ID of target object (e.g., 'SOXRisk', 'SOXControl', 'SOXIssue' - NOT the tool_prefix like 'risk', 'control', 'issue'). REQUIRED when using target_name, RECOMMENDED for validation. Check the resource schema at openpages://schema/{ObjectType} to see the exact type IDs and which target types are valid for the chosen relationship_type."
                                }
                            },
                            "required": ["relationship_type"]
                        },
                        "description": "Array of associations to create. Each association must specify a valid relationship_type and target_type combination as defined in the resource schema (openpages://schema/{ObjectType})."
                    },
                    **context_properties
                },
                "required": ["object_type", "associations"]
            }
        })
        logger.info(f"Added generic {associate_tool_name} tool")
        
        self.tools.append({
            "name": dissociate_tool_name,
            "description": "Dissociate objects in OpenPages using parent/child relationships. Read openpages://catalog/object_types for the list of available object types. ⚠️ CRITICAL: You MUST read the resource schema (openpages://schema/{ObjectType}) BEFORE using this tool to discover available associations. The schema shows the exact OpenPages type IDs (e.g., 'SOXRisk', 'SOXControl') and which relationship types are valid. Use the type IDs from the schema, NOT the tool_prefix values. Only Parent and Child relationship types are supported by the OpenPages REST API. Accepts optional context variables.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "object_type": {
                        "type": "string",
                        "description": "Type of source object (e.g., 'SOXIssue'). Use the technical type name as returned by openpages://catalog/object_types."
                    },
                    "resource_id": {
                        "type": "string",
                        "description": "Resource ID of the source object (one of resource_id, path, or name is required)"
                    },
                    "path": {
                        "type": "string",
                        "description": "Full path of the source object (one of resource_id, path, or name is required)"
                    },
                    "name": {
                        "type": "string",
                        "description": "Name of the source object (one of resource_id, path, or name is required)"
                    },
                    "associations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "relationship_type": {
                                    "type": "string",
                                    "enum": ["Parent", "Child"],
                                    "description": "Type of relationship: 'Parent' or 'Child' (only these are supported by REST API). Check the resource schema to see which relationship types are available for this object type."
                                },
                                "target_id": {
                                    "type": "string",
                                    "description": "Resource ID of target object (one of target_id, target_name, or target_path is required)"
                                },
                                "target_name": {
                                    "type": "string",
                                    "description": "Name of target object (requires target_type)"
                                },
                                "target_path": {
                                    "type": "string",
                                    "description": "Full path to target object"
                                },
                                "target_type": {
                                    "type": "string",
                                    "description": "OpenPages type ID of target object (e.g., 'SOXRisk', 'SOXControl', 'SOXIssue' - NOT the tool_prefix like 'risk', 'control', 'issue'). REQUIRED when using target_name, RECOMMENDED for validation. Check the resource schema at openpages://schema/{ObjectType} to see the exact type IDs and which target types are valid for the chosen relationship_type."
                                }
                            },
                            "required": ["relationship_type"]
                        },
                        "description": "Array of associations to remove. Each association must specify a valid relationship_type and target_type combination as defined in the resource schema (openpages://schema/{ObjectType})."
                    },
                    **context_properties
                },
                "required": ["object_type", "associations"]
            }
        })
        logger.info(f"Added generic {dissociate_tool_name} tool")

    def _add_generic_trigger_rules_tool(self) -> None:
        """Add trigger_rules tool."""
        namespace = self.settings.NAMESPACE
        tool_name = build_tool_name("trigger_rules", namespace)
        context_properties = build_context_schema()

        self.tools.append({
            "name": tool_name,
            "description": "Explicitly invoke the OpenPages rules engine against a specific object (e.g. a Regulatory Event) to evaluate routing and business rules. Call this after creating an object and adding library associations so the correct routing rule fires (Change Management, Enforcement Action, Guidance Alert, or fallback). Returns structured success or error — never raises an exception.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "object_id": {
                        "type": "string",
                        "description": "The resource ID of the OpenPages object to evaluate rules against (e.g. a Regulatory Event ID returned by the create call)"
                    },
                    "object_type": {
                        "type": "string",
                        "description": "The object type name (e.g. 'SOXBusEntity') — used for logging and validation"
                    },
                    **context_properties
                },
                "required": ["object_id", "object_type"]
            }
        })
        logger.info(f"Added generic {tool_name} tool")

    def _add_workflow_tools(self) -> None:
        """Add workflow definitions and workflow instances tools."""
        namespace = self.settings.NAMESPACE
        workflow_defs_tool_name = build_tool_name("get_workflow_definitions", namespace)
        workflow_inst_tool_name = build_tool_name("get_workflow_instances", namespace)
        context_properties = build_context_schema()

        self.tools.append({
            "name": workflow_defs_tool_name,
            "description": (
                "Get OpenPages workflow process definitions (templates that describe stages and actions). "
                "STEP 1: Before calling this tool, read openpages://docs/workflow_guide for step-by-step "
                "query patterns and openpages://workflow/schema/definitions to understand the response fields. "
                "STEP 2: Use 'name' to look up a workflow — matched against both the workflow name "
                "and label automatically, so pass whatever the user typed (e.g. 'BC Test Plan Creation'). "
                "Use 'object_type' to filter by the GRC object type — SINGLE value only, not comma-separated. "
                "Use 'id' to fetch one definition directly when you already know the numeric ID. "
                "include_activities is false by default — only set it true when you need stage and transition detail. "
                "When include_activities=true, activity_detail controls response size: "
                "'structure' (default) returns stage names, transition names, targets, and conditions — enough for most questions. "
                "'actions' adds touched fields, validation conditions, and validation messages. "
                "Use it to explain why a validation blocks promotion. "
                "'full' adds complete field-setter value expressions — only needed for deep action inspection. "
                "Without any filter: lists all published workflow definitions."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "Numeric workflow definition ID (e.g. '36'). When provided, fetches that single definition directly. When omitted, lists/filters definitions using name or object_type."
                    },
                    "object_type": {
                        "type": "string",
                        "description": "GRC object type name to filter by (e.g. 'SOXTask', 'SOXIssue'). Use the exact type_id — read openpages://catalog/object_types for the full list. Single value only. Ignored when 'id' is set."
                    },
                    "name": {
                        "type": "string",
                        "description": "Workflow name or label to filter by (e.g. 'BC Test Plan Creation', 'Control Assessment'). Case-insensitive, exact match. Matched against both the workflow name and the label — pass whatever the user typed. Ignored when 'id' is set."
                    },
                    "include_activities": {
                        "type": "boolean",
                        "description": "Whether to include stage and transition detail (default false). Leave as false unless you need stage or transition details — omitting it returns a lightweight name/ID listing. When true, use activity_detail to control response size."
                    },
                    "activity_detail": {
                        "type": "string",
                        "enum": ["structure", "actions", "full"],
                        "description": "Only used when include_activities=true. Controls how much action detail is returned per stage. Default: 'structure' — stage names, labels, types, access_type, transition names, targets, has_condition, comment_requirement, eval_expr. Actions shown as type name only. No pre_actions/post_actions. Keeps response small on any workflow. 'actions' — adds field names touched by each action (fields[], target_type), pre_actions/post_actions, and validation conditions and messages. Use it to explain validation failures without requesting 'full'. 'full' — complete field-setter value expressions, notify/bulk/text_override transition flags, all pre/post action detail. Only use when inspecting exact field values or date formulas set by an action."
                    },
                    **context_properties
                },
                "required": []
            }
        })

        self.tools.append({
            "name": workflow_inst_tool_name,
            "description": (
                "Get OpenPages workflow instances. "
                "STEP 1: Before calling this tool, read openpages://docs/workflow_guide for step-by-step "
                "query patterns and openpages://workflow/schema/instances to understand the response fields. "
                "Without 'id': searches active (open) instances using optional filters. "
                "The 'stage' and 'workflow_definition' filters accept technical names or display labels. "
                "After an empty initial search, display labels are resolved and retried automatically. "
                "Check filter_warnings when an empty response may contain an unknown or ambiguous label. "
                "With 'id': fetches one specific active instance. "
                "Use show_available_transitions=true, show_history=true, or show_events=true "
                "to enrich a single instance fetch — all data is returned in ONE call, no separate tools needed. "
                "Pass grc_object_id with show_available_transitions=true in search mode to resolve the active "
                "instance AND evaluate transitions for that object in a single call. "
                "USER SCOPING: omitting both 'user' and 'user_role' returns ALL open instances across ALL users. "
                "To scope to the current user, you MUST pass user_role (e.g. 'assignee'). "
                "COUNT QUERIES: set limit=1 — total_count is always in paging regardless of page size. "
                "See openpages://docs/workflow_guide for full user scoping patterns and defaults."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "Numeric activity instance ID (e.g. '385'). When provided, fetches that single active instance. When omitted, searches using the filter parameters below."
                    },
                    "show_history": {
                        "type": "boolean",
                        "description": "Only valid with 'id'. When true, appends a 'history' block with all predecessor activity instances for the owning process (complete and cancelled stages that preceded the current open stage). Use this to answer: 'What stages has this gone through?', 'Who was assigned at each stage?'. Default false."
                    },
                    "show_events": {
                        "type": "boolean",
                        "description": "Only valid with 'id'. When true, appends an 'events' block with the process audit event log (transitions, assignee changes, lifecycle events). Use this to answer: 'Who made which transitions and when?'. Default false."
                    },
                    "events_limit": {
                        "type": "integer",
                        "description": "Only used with show_events=true. Maximum number of most-recent events to return (default 50, 0 = all events)."
                    },
                    "grc_object_id": {
                        "type": "string",
                        "description": "Only used in search (when 'id' is omitted). Numeric GRC object resource ID to filter on (e.g. the op_object_id value from context). Returns only the active workflow instance(s) for that specific GRC object. Combine with show_available_transitions=true to resolve the instance AND evaluate transitions in a single call."
                    },
                    "show_available_transitions": {
                        "type": "boolean",
                        "description": "Can be used in BOTH modes:\n- With 'id': appends an 'available_transitions' block to the single instance response.\n- In search (when 'id' is omitted): REQUIRES grc_object_id to also be set. Appends a top-level 'available_transitions' map keyed by activity_instance_id. Use this to answer: \"Why can't I promote?\", \"What can I do next?\". Default false."
                    },
                    "stage": {
                        "type": "string",
                        "description": "Only used in search (when 'id' is omitted). Filter by current workflow stage system name or display label (e.g. 'Review' or 'In Review'). Display labels are resolved automatically after an empty initial search. If filter_warnings reports an ambiguous label, also provide workflow_definition or object_type to narrow the match."
                    },
                    "user": {
                        "type": "string",
                        "description": "Filter by username or user ID. When omitted, the REST layer defaults to the current session user. Pass a specific username (e.g. 'jsmith') to query another user's items."
                    },
                    "user_role": {
                        "type": "string",
                        "enum": ["assignee", "subscriber", "oversight"],
                        "description": "Filter by the user's role in the workflow. When omitted alongside 'user', no user filter is applied and all open instances are returned. Pass 'assignee' (with 'user' omitted) to scope results to the current user's assigned items. See openpages://docs/workflow_guide for full scoping rules."
                    },
                    "object_type": {
                        "type": "string",
                        "description": "GRC object type name to filter on (e.g. 'SOXTask', 'SOXIssue'). Use the exact type_id — read openpages://catalog/object_types for the full list. Single value only."
                    },
                    "workflow_definition": {
                        "type": "string",
                        "description": "Filter by workflow definition technical name, display label, or numeric ID (e.g. 'BC Test Plan Creation' or '36'). Display labels are resolved automatically after an empty initial search."
                    },
                    "sort_field": {
                        "type": "string",
                        "enum": ["due_date", "workflow", "stage"],
                        "description": "Sort results by this field (default: due_date)."
                    },
                    "sort_direction": {
                        "type": "string",
                        "enum": ["asc", "desc"],
                        "description": "Sort direction (default: asc)."
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Page number to return, 1-based (default 1)."
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Maximum number of results per page. For count-only questions ('how many items are in stage X?'), set limit=1 — paging.total_count is always returned regardless of page size, so fetching one record is sufficient and avoids unnecessary data transfer."
                    },
                    **context_properties
                },
                "required": []
            }
        })
        logger.info(f"Added workflow tools: {workflow_defs_tool_name}, {workflow_inst_tool_name}")
    
    def _add_dynamic_tools_to_schema(self) -> None:
        """
        Dynamically add tools to the schema based on configured object types
        """
        logger.info("Adding dynamic tools to schema based on configured object types")
        
        existing_tool_names = {tool["name"] for tool in self.tools}
        
        for obj_config in self.settings.OPENPAGES_OBJECT_TYPES:
            obj_type = obj_config.get("type_id")
            tool_prefix = obj_config.get("tool_prefix")
            display_name = obj_config.get("display_name", obj_type)
            namespace = obj_config.get("namespace", "")
            tool_descriptions = obj_config.get("tool_descriptions", {})
            
            if display_name is None:
                display_name = tool_prefix or "object"
            
            if not obj_type or not tool_prefix:
                logger.warning(f"Skipping invalid object type configuration: {obj_config}")
                continue
                
            logger.debug(f"Processing object type: {obj_type} with prefix {tool_prefix} and namespace {namespace}")
            
            def _make_tool_name(operation: str) -> str:
                if namespace:
                    return f"{namespace}_{operation}_{tool_prefix}"
                return f"{operation}_{tool_prefix}"
            
            context_properties = build_context_schema()
            ai_audit_properties = build_ai_audit_schema()
            
            upsert_tool_name = _make_tool_name("upsert")
            if upsert_tool_name not in existing_tool_names:
                upsert_description = tool_descriptions.get("upsert", f"Create or update a {display_name.lower()} in OpenPages (upsert operation). Accepts optional context variables.\n## AI AUDITING\nSend 'update_rationale' with every write you make on a user's behalf: one or two plain sentences saying why you made the change.")
                self.tools.append({
                    "name": upsert_tool_name,
                    "description": upsert_description,
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": f"Name of the {display_name.lower()} (required)"},
                            "id": {"type": "string", "description": "Resource ID for direct lookup (optional)"},
                            "path": {"type": "string", "description": "Full path for lookup (optional)"},
                            "operation": {"type": "string", "enum": ["insert", "update", "auto"], "description": "Operation mode"},
                            "primaryParentId": {"type": "string", "description": "Parent object ID (optional)"},
                            "title": {"type": "string", "description": "Title (optional)"},
                            "description": {"type": "string", "description": "Description (optional)"},
                            **ai_audit_properties,
                            **context_properties
                        },
                        "required": ["name", "update_rationale"]
                    }
                })
                existing_tool_names.add(upsert_tool_name)
                logger.info(f"Added dynamic tool: {upsert_tool_name}")
                
            query_tool_name = _make_tool_name("query") + "s"
            if query_tool_name not in existing_tool_names:
                query_description = tool_descriptions.get("query", f"Query for {display_name.lower()}s in OpenPages")
                self.tools.append({
                    "name": query_tool_name,
                    "description": query_description,
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "Filter by name (optional)"},
                            "filters": {"type": "object", "description": "Dynamic field filters", "additionalProperties": True},
                            "owner_filter": {"type": "boolean", "description": "Filter by current user (default: False)"},
                            "limit": {"type": "integer", "description": "Max results (default: 20)"},
                            "sort_by": {"type": "string", "description": "Field to sort by"},
                            "sort_order": {"type": "string", "description": "Sort order (ASC/DESC)"},
                            "fields": {"type": "array", "items": {"type": "string", "enum": []}, "description": "Additional fields"},
                            **context_properties
                        }
                    }
                })
                existing_tool_names.add(query_tool_name)
                logger.info(f"Added dynamic tool: {query_tool_name}")
                
        logger.info(f"Dynamic tools schema initialization complete. Total tools: {len(self.tools)}")
    
    async def initialize_client(self) -> None:
        """Initialize the OpenPages client authentication"""
        logger.info("Initializing OpenPages client authentication")
        try:
            await self.client.initialize_auth()
            logger.info("OpenPages client authentication initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize OpenPages client authentication: {e}")
            raise RuntimeError(f"Authentication failed: {e}")
    
    async def cleanup(self) -> None:
        """
        Cleanup resources and wait for background tasks to complete.
        """
        if self._background_loader_task and not self._background_loader_task.done():
            logger.info("Waiting for background schema loader to complete...")
            try:
                await asyncio.wait_for(self._background_loader_task, timeout=30.0)
                logger.info("Background schema loader completed successfully")
            except asyncio.TimeoutError:
                logger.warning("Background schema loader did not complete in time, cancelling...")
                self._background_loader_task.cancel()
                try:
                    await self._background_loader_task
                except asyncio.CancelledError:
                    logger.info("Background schema loader cancelled")
            except Exception as e:
                logger.error(f"Error during background schema loader cleanup: {e}")
    
    async def _background_schema_loader(self) -> None:
        """
        Background task to load individual type schemas sequentially
        """
        logger.info("Starting background schema loading task")
        start_time = time.time()
        
        loaded_count = 0
        failed_count = 0
        
        for obj_config in self.settings.OPENPAGES_OBJECT_TYPES:
            obj_type = obj_config.get("type_id")
            if not obj_type:
                continue
            
            try:
                logger.debug(f"Background loading schema for {obj_type}")
                type_def = await self.schema_builder.get_type_definition(obj_type)
                
                if type_def:
                    loaded_count += 1
                    if loaded_count % 10 == 0:
                        logger.info(f"Background loading progress: {loaded_count}/{len(self.settings.OPENPAGES_OBJECT_TYPES)} types loaded")
                else:
                    failed_count += 1
                    logger.warning(f"Failed to load schema for {obj_type}")
                    
            except Exception as e:
                failed_count += 1
                logger.warning(f"Error loading schema for {obj_type}: {e}")
        
        elapsed = time.time() - start_time
        if loaded_count > 0:
            logger.info(
                f"Background schema loading complete: {loaded_count} loaded, {failed_count} failed "
                f"in {elapsed:.2f}s ({elapsed/loaded_count:.2f}s per type)"
            )
        else:
            logger.info(f"Background schema loading complete: {failed_count} failed in {elapsed:.2f}s")
    
    async def load_dynamic_schemas(self, auth_override: Optional[str] = None) -> None:
        """
        Load dynamic schemas for all configured object types.
        """
        if self.dynamic_schemas_loaded:
            logger.debug("Dynamic schemas already loaded, skipping")
            return
        
        if self.settings.INCLUDE_ALL_OBJECT_TYPES:
            logger.info("INCLUDE_ALL_OBJECT_TYPES is enabled, fetching all object types from OpenPages")
            try:
                types_response = await self.client.get_all_object_types(include_associations=True, auth_override=auth_override)
                
                if isinstance(types_response, dict) and 'types' in types_response:
                    logger.info("Using optimized API with associations included")
                    self.schema_builder.set_types_with_associations(types_response)
                    all_type_ids = sorted([
                        t['name'] for t in types_response.get('types', [])
                        if isinstance(t, dict) and 'name' in t
                    ])
                else:
                    all_type_ids = types_response if isinstance(types_response, list) else []
                    logger.info("Using standard API without associations (will fetch separately)")
                
                logger.info(f"Fetched {len(all_type_ids)} object types from OpenPages")
                
                self.settings.OPENPAGES_OBJECT_TYPES = []
                for type_id in all_type_ids:
                    default_config = {
                        "type_id": type_id,
                        "tool_prefix": type_id.lower(),
                        "display_name": type_id,
                        "path_prefix": type_id,
                        "namespace": self.settings.NAMESPACE or "openpages",
                        "tool_descriptions": {
                            "upsert": f"Create or update a {type_id} in OpenPages.",
                            "query": f"Search and retrieve {type_id} objects from OpenPages."
                        },
                        "resource_fields": {
                            "include_all_fields": True,
                            "fields": []
                        },
                        "type_based_query_filters": {
                            "fields": []
                        }
                    }
                    self.settings.OPENPAGES_OBJECT_TYPES.append(default_config)
                
                logger.info(f"Populated settings with {len(self.settings.OPENPAGES_OBJECT_TYPES)} object type configurations")
                
                if hasattr(self, 'resource_handlers') and self.resource_handlers:
                    self.resource_handlers._configured_types_cache = set(all_type_ids)
                    logger.info(f"Pre-populated resource_handlers configured types cache with {len(all_type_ids)} types")
                    
                    try:
                        logger.info("Pre-caching catalog/relationships resource")
                        relationship_uri = "openpages://catalog/relationships"
                        await self.resource_handlers.handle_read_resource(
                            {"uri": relationship_uri}
                        )
                        logger.info("Successfully pre-cached catalog/relationships resource")
                    except Exception as e:
                        logger.warning(
                            f"Failed to pre-cache catalog/relationships: {e}",
                            exc_info=True
                        )
                
                logger.info("Rebuilding object_tools with dynamically loaded object types")
                self.object_tools = {}
                for obj_config in self.settings.OPENPAGES_OBJECT_TYPES:
                    obj_type = obj_config.get("type_id")
                    tool_prefix = obj_config.get("tool_prefix")
                    if obj_type and tool_prefix:
                        self.object_tools[tool_prefix] = GenericObjectTools(self.client, obj_config, self.schema_builder)
                        logger.debug(f"Initialized dynamic tool for {obj_type} with prefix {tool_prefix}")
                
                logger.info(f"Rebuilt {len(self.object_tools)} object tools")
                
                self.tool_handlers = ToolHandlers(
                    self.object_tools,
                    self.settings,
                    self.query_tool,
                    self.resource_handlers,
                    self,
                    self.auth_service,
                    self.workflow_tools,
                    self.skill_registry
                )
                logger.info("Tool handlers rebuilt with updated object_tools")
                
                self.request_processor.tool_handlers = self.tool_handlers
                logger.info("Request processor updated with new tool_handlers")
                
                logger.info("Rebuilding MCP tools schema")
                self.tools = []
                self._load_tools_schema()
                logger.info(f"Tools rebuilt: {len(self.tools)} tools available")
                
                self.request_processor.tools = self.tools
                logger.info("Request processor updated with new tools list")
                
            except Exception as e:
                logger.error(f"Failed to fetch all object types from OpenPages: {e}. Server will start with limited functionality.")
        
        if self.settings.TOOL_EXPOSURE_MODE == "ontology_based":
            logger.info("TOOL_EXPOSURE_MODE is 'ontology_based' - skipping expensive tool schema building")
            self.dynamic_schemas_loaded = True
            self.request_processor.set_dynamic_schemas_loaded(True)
            self._background_loader_task = asyncio.create_task(self._background_schema_loader())
            logger.info(
                f"Startup complete. {len(self.settings.OPENPAGES_OBJECT_TYPES)} object types available. "
                f"Schemas loading in background."
            )
            return
        
        logger.info("Loading schemas eagerly for type_based/all mode")
        
        configured_type_ids = set(
            obj_config.get("type_id")
            for obj_config in self.settings.OPENPAGES_OBJECT_TYPES
            if obj_config.get("type_id")
        )
        logger.info(f"Pre-fetched {len(configured_type_ids)} configured type IDs for relationship filtering")
        
        async def cache_type_definition_for_catalog(obj_config: Dict[str, Any]) -> None:
            obj_type = obj_config.get("type_id")
            if not obj_type:
                return
            
            try:
                type_def = await self.schema_builder.get_type_definition(obj_type, auth_override=auth_override)
                if not type_def:
                    logger.warning(f"Could not load type definition for {obj_type}")
                    return
                
                from src.app.mcp.resource_handlers import ResourceHandlers
                resource_handler = ResourceHandlers(self.schema_builder, self.settings, skill_registry=self.skill_registry)
                relationships = await resource_handler._extract_hierarchical_relationships(
                    type_def, obj_type, configured_types=configured_type_ids
                )
                
                obj_config["_cached_relationships"] = relationships
                logger.debug(f"Cached type definition and {len(relationships)} detailed relationships for {obj_type}")
            except Exception as e:
                logger.warning(f"Could not cache type definition for {obj_type}: {e}")
                obj_config["_cached_relationships"] = []
        
        tasks = [
            cache_type_definition_for_catalog(obj_config)
            for obj_config in self.settings.OPENPAGES_OBJECT_TYPES
        ]
        await asyncio.gather(*tasks)
        
        self.dynamic_schemas_loaded = True
        self.request_processor.set_dynamic_schemas_loaded(True)
        logger.info(f"Eager loading complete. {len(self.settings.OPENPAGES_OBJECT_TYPES)} object types cached.")
    
    def _update_tool_schema(self, tool_name: str, schema: Dict[str, Any]) -> None:
        """Update a tool's schema."""
        for tool in self.tools:
            if tool["name"] == tool_name:
                tool["inputSchema"] = schema
                logger.info(f"Updated {tool_name} tool with dynamic schema")
                break
    
    async def handle_initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Handle initialize request from MCP client."""
        if not self.dynamic_schemas_loaded:
            logger.debug("Loading base tools schema during initialization")
            self._load_tools_schema()
            self.request_processor.update_tools(self.tools)
        
        return await self.request_processor.handle_initialize(params)
    
    async def _handle_list_tools_with_schema_loading(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Internal method to handle list_tools with dynamic schema loading."""
        if not self.dynamic_schemas_loaded:
            logger.debug("Loading base tools schema")
            self._load_tools_schema()
            self.request_processor.update_tools(self.tools)
        
        await self.load_dynamic_schemas()
        self.request_processor.update_tools(self.tools)
        
        logger.info(f"Returning {len(self.tools)} tools in schema")
        return {
            "tools": self.tools
        }
    
    async def handle_list_tools(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Handle list_tools request from MCP client."""
        return await self.request_processor.handle_list_tools(params)
    
    async def handle_call_tool(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Handle call_tool request from MCP client."""
        return await self.tool_handlers.handle_call_tool(params)
    
    async def handle_shutdown(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Handle shutdown request from MCP client."""
        return await self.request_processor.handle_shutdown(params)
    
    async def process_request(self, request_data: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Process a JSON-RPC request."""
        return await self.request_processor.process_request(request_data)
    
    async def run_streamable_http(self, request_data: Dict[str, Any]) -> Dict[str, Any]:
        """Process an HTTP request for remote mode."""
        return await self.request_processor.run_streamable_http(request_data)


# Made with Bob
