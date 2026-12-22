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
Documentation Resources Module

Provides reusable documentation content that AI agents can read once
and cache for the session, significantly reducing token consumption.
"""

import json
from typing import Dict, Any


class DocumentationResources:
    """
    Manages documentation resources for the MCP server
    
    These resources contain instructions and examples that are identical
    across multiple schemas or tools. By providing them as separate resources,
    AI agents can read them once and reference them many times.
    """
    
    @staticmethod
    def get_schema_usage_guide() -> Dict[str, Any]:
        """
        Get comprehensive schema usage instructions
        
        This replaces the usage_instructions object that was previously
        embedded in every schema response (150 tokens per schema).
        
        Returns:
            Dict containing complete usage instructions with examples
        """
        return {
            "title": "OpenPages Schema Usage Guide",
            "version": "1.0",
            "description": "Essential instructions for working with OpenPages object schemas",
            
            "field_usage": {
                "field_names": {
                    "rule": "Always use exact field names as shown in the 'name' property",
                    "query_format": "Enclose field names in square brackets for queries",
                    "example": "SELECT [Resource ID], [Name], [Status] FROM [SOXIssue]"
                },
                "field_types": {
                    "rule": "Respect data_type constraints when creating or updating objects",
                    "types": {
                        "STRING_TYPE": "Text values",
                        "INTEGER_TYPE": "Whole numbers",
                        "DECIMAL_TYPE": "Decimal numbers",
                        "BOOLEAN_TYPE": "true or false",
                        "DATE_TYPE": "ISO 8601 date format (YYYY-MM-DD)",
                        "ENUM_TYPE": "Must use exact values from enum_values array",
                        "MULTI_VALUE_ENUM": "Array of values from enum_values array"
                    }
                },
                "required_fields": {
                    "rule": "Fields with required=true must be provided when creating objects",
                    "example": "If 'Name' has required=true, you must include it in create operations"
                },
                "read_only_fields": {
                    "rule": "Fields with read_only=true cannot be set during create or update",
                    "examples": ["Resource ID", "Created By", "Creation Date", "Last Modified By", "Last Modification Date"]
                },
                "enum_fields": {
                    "rule": "For ENUM_TYPE fields, use exact values from the enum_values array",
                    "example": "If Status enum_values are ['Draft', 'Active', 'Closed'], you must use one of these exact values"
                }
            },
            
            "operation_examples": {
                "query": {
                    "description": "Querying objects with field filters",
                    "example": "SELECT [Resource ID], [Name], [Status] FROM [SOXIssue] WHERE [Status] = 'Active'"
                },
                "create": {
                    "description": "Creating a new object with required fields",
                    "example": {
                        "name": "New Issue",
                        "title": "Security Issue",
                        "Status": "Draft"
                    }
                },
                "update": {
                    "description": "Updating an existing object",
                    "example": {
                        "id": "12345",
                        "Status": "Active",
                        "Priority": "High"
                    }
                }
            },
            
            "best_practices": [
                "Always check required=true fields before creating objects",
                "Use exact enum values - case sensitive",
                "Enclose all field and type names in [square brackets] for queries",
                "Read-only fields are automatically set by the system",
                "Date fields use ISO 8601 format (YYYY-MM-DD)",
                "For relationships, use Resource ID or full path"
            ],
            
            "common_mistakes": [
                {
                    "mistake": "Using field names without square brackets in queries",
                    "correct": "SELECT [Name] FROM [SOXIssue]",
                    "incorrect": "SELECT Name FROM SOXIssue"
                },
                {
                    "mistake": "Using wrong enum value case",
                    "correct": "Status: 'Active'",
                    "incorrect": "Status: 'active'"
                },
                {
                    "mistake": "Trying to set read-only fields",
                    "correct": "Only set editable fields",
                    "incorrect": "Setting 'Created By' or 'Resource ID'"
                }
            ]
        }
    
    @staticmethod
    def get_query_syntax_guide() -> Dict[str, Any]:
        """
        Get comprehensive query syntax documentation
        
        This replaces the extensive inline documentation in the
        execute_openpages_query tool description (500+ tokens).
        
        Returns:
            Dict containing complete query syntax with examples
        """
        return {
            "title": "OpenPages Query Syntax Guide",
            "version": "1.0",
            "description": "Complete guide to OpenPages query language syntax and patterns",
            
            "basic_syntax": {
                "structure": "SELECT [fields] FROM [ObjectType] WHERE [conditions] ORDER BY [fields]",
                "required_rules": [
                    "Enclose all names in square brackets: [ObjectType], [FieldName]",
                    "Field names are case-sensitive",
                    "Use single quotes for string values: 'Active'",
                    "Multiple conditions with AND/OR"
                ]
            },
            
            "select_clause": {
                "description": "Specify which fields to retrieve",
                "examples": [
                    "SELECT [Resource ID], [Name] FROM [SOXIssue]",
                    "SELECT * FROM [SOXRisk]",
                    "SELECT [Name], [Status], [Priority] FROM [SOXControl]"
                ]
            },
            
            "where_clause": {
                "description": "Filter results with conditions",
                "operators": {
                    "=": "Equal to",
                    "<>": "Not equal to",
                    "<": "Less than",
                    ">": "Greater than",
                    "<=": "Less than or equal",
                    ">=": "Greater than or equal",
                    "LIKE": "Pattern matching with % wildcard",
                    "IN": "Match any value in list",
                    "IS NULL": "Field has no value",
                    "IS NOT NULL": "Field has a value"
                },
                "examples": [
                    "WHERE [Status] = 'Active'",
                    "WHERE [Priority] IN ('High', 'Critical')",
                    "WHERE [Name] LIKE '%Security%'",
                    "WHERE [Creation Date] >= '2024-01-01'",
                    "WHERE [Status] = 'Active' AND [Priority] = 'High'"
                ]
            },
            
            "mandatory_workflow_for_join_queries": {
                "description": "Required steps when user asks to find objects 'under' or 'within' another object",
                "step_1": {
                    "title": "Check Relationship Type",
                    "description": "Read openpages://catalog/relationships to determine if relationship is direct (parent/child) or indirect (ancestor)",
                    "action": "Look for the source type in the 'rels' array. Check if target type exists in 'parent' or 'child' arrays. Format: {\"type\":\"SourceType\",\"parent\":[\"TypeA\"],\"child\":[\"TypeB\"]}",
                    "decision": "If target type found in 'parent' or 'child' arrays → Use PARENT/CHILD. If not found → Use ANCESTOR"
                },
                "step_2_direct": {
                    "title": "For Direct Parent/Child Relationships",
                    "description": "When catalog shows direct parent or child relationship",
                    "substeps": {
                        "a": "Read schemas for both types: openpages://schema/{ParentType} and openpages://schema/{ChildType}",
                        "b": "Get exact field names from schemas (case-sensitive, may have prefixes)",
                        "c": "Execute JOIN query with PARENT() or CHILD() function",
                        "example_parent": "SELECT [ChildType].[Name], [ParentType].[Name] FROM [ChildType] JOIN [ParentType] ON PARENT([ChildType])",
                        "example_child": "SELECT [ParentType].[Name], [ChildType].[Name] FROM [ParentType] JOIN [ChildType] ON CHILD([ParentType])"
                    }
                },
                "step_2_indirect": {
                    "title": "For Indirect (Ancestor) Relationships",
                    "description": "When no direct parent/child relationship exists in catalog",
                    "substeps": {
                        "a": "Get parent object's Resource ID: SELECT [ParentType].[Resource ID] FROM [ParentType] WHERE [ParentType].[Name] = 'parent-name'",
                        "b": "Read schemas for both types: openpages://schema/{ParentType} and openpages://schema/{ChildType}",
                        "c": "Execute JOIN query with ANCESTOR() function using numeric Resource ID",
                        "example": "SELECT [ChildType].[Name] FROM [ParentType] JOIN [ChildType] ON ANCESTOR([ParentType]) WHERE [ParentType].[Resource ID] = 8228",
                        "critical_note": "Resource ID must be NUMERIC (no quotes) for ANCESTOR queries"
                    }
                },
                "complete_example_direct": {
                    "scenario": "Find children of ParentType when direct relationship exists",
                    "step_1": "Check openpages://catalog/relationships - found {\"type\":\"ParentType\",\"child\":[\"ChildType\"]}",
                    "step_2": "Read openpages://schema/ParentType and openpages://schema/ChildType",
                    "step_3": "Execute: SELECT [ParentType].[Name], [ChildType].[Name], [ChildType].[Status] FROM [ParentType] JOIN [ChildType] ON PARENT([ParentType]) WHERE [ParentType].[Name] = 'parent-name'"
                },
                "complete_example_indirect": {
                    "scenario": "Find descendants when no direct relationship exists",
                    "step_1": "Check openpages://catalog/relationships - ChildType NOT in ParentType's 'parent' or 'child' arrays",
                    "step_2": "Get Resource ID: SELECT [ParentType].[Resource ID] FROM [ParentType] WHERE [ParentType].[Name] = 'parent-name' → Result: 8228",
                    "step_3": "Read openpages://schema/ParentType and openpages://schema/ChildType",
                    "step_4": "Execute: SELECT [ChildType].[Name], [ChildType].[Status] FROM [ParentType] JOIN [ChildType] ON ANCESTOR([ParentType]) WHERE [ParentType].[Resource ID] = 8228"
                },
                "common_mistakes": [
                    {
                        "mistake": "Using Name in ANCESTOR",
                        "wrong": "WHERE [ObjectTypeA].[Name] = 'RB-01-Risk00189'",
                        "correct": "WHERE [ObjectTypeA].[Resource ID] = 8228"
                    },
                    {
                        "mistake": "Quotes around Resource ID",
                        "wrong": "WHERE [ObjectTypeA].[Resource ID] = '8228'",
                        "correct": "WHERE [ObjectTypeA].[Resource ID] = 8228"
                    },
                    {
                        "mistake": "Assuming field names",
                        "wrong": "[Status], [Due Date]",
                        "correct": "Read schema first: [OPSS-AI:Status], [OPSS-AI:Due Date]"
                    },
                    {
                        "mistake": "Claiming relationships exist without checking",
                        "correct": "Read catalog/schema to verify relationships"
                    }
                ]
            },
            
            "join_clause": {
                "description": "Query related objects using hierarchical relationships",
                "functions": {
                    "PARENT": "Navigate to direct parent (one level up)",
                    "CHILD": "Navigate to direct children (one level down)",
                    "ANCESTOR": "Navigate to any ancestor (multiple levels up)"
                },
                "note": "DESCENDANT is NOT supported. Use ANCESTOR instead for multi-level hierarchies.",
                "syntax": "JOIN [TargetType] ON FUNCTION([SourceType])",
                "critical_rule": "The argument to PARENT/CHILD/ANCESTOR must be the FROM type, never the JOIN target",
                "examples": [
                    "FROM [ObjectTypeC] JOIN [ObjectTypeB] ON PARENT([ObjectTypeC])",
                    "FROM [ObjectTypeA] JOIN [ObjectTypeB] ON CHILD([ObjectTypeA])",
                    "FROM [ObjectTypeC] JOIN [ObjectTypeA] ON ANCESTOR([ObjectTypeC])"
                ]
            },
            
            "order_by_clause": {
                "description": "Sort results by one or more fields",
                "syntax": "ORDER BY [Field1] ASC, [Field2] DESC",
                "examples": [
                    "ORDER BY [Name] ASC",
                    "ORDER BY [Creation Date] DESC",
                    "ORDER BY [Priority] DESC, [Name] ASC"
                ]
            },
            
            "limit_clause": {
                "description": "Limit number of results returned",
                "syntax": "LIMIT number",
                "examples": [
                    "LIMIT 10",
                    "LIMIT 100"
                ],
                "note": "Maximum limit is typically 1000 rows"
            },
            
            "common_patterns": [
                {
                    "pattern": "Find all active objects",
                    "query": "SELECT [Resource ID], [Name] FROM [SOXIssue] WHERE [Status] = 'Active'"
                },
                {
                    "pattern": "Find objects created in date range",
                    "query": "SELECT [Name], [Creation Date] FROM [SOXRisk] WHERE [Creation Date] >= '2024-01-01' AND [Creation Date] <= '2024-12-31'"
                },
                {
                    "pattern": "Find objects with specific parent",
                    "query": "SELECT [SOXIssue].[Name], [SOXControl].[Name] FROM [SOXIssue] JOIN [SOXControl] ON PARENT([SOXIssue]) WHERE [SOXControl].[Name] = 'Access Control'"
                },
                {
                    "pattern": "Find high priority items sorted by date",
                    "query": "SELECT [Name], [Priority], [Creation Date] FROM [SOXIssue] WHERE [Priority] = 'High' ORDER BY [Creation Date] DESC LIMIT 20"
                },
                {
                    "pattern": "Search by name pattern",
                    "query": "SELECT [Resource ID], [Name] FROM [SOXControl] WHERE [Name] LIKE '%Security%'"
                }
            ],
            
            "best_practices": [
                "Always use square brackets around field and type names",
                "Use LIMIT to prevent large result sets",
                "For hierarchical queries, read the schema to find correct relationship direction",
                "Test queries with small limits first",
                "Use specific field names instead of SELECT * for better performance"
            ],
            
            "troubleshooting": {
                "no_results": [
                    "Check field name spelling and case",
                    "Verify enum values are exact matches",
                    "Ensure date format is YYYY-MM-DD",
                    "Try broader WHERE conditions"
                ],
                "syntax_error": [
                    "Verify all names are in [square brackets]",
                    "Check for missing quotes around string values",
                    "Ensure JOIN function argument is the FROM type",
                    "Validate operator syntax (=, <>, LIKE, etc.)"
                ]
            }
        }
    
    @staticmethod
    def get_schema_usage_quick_rules() -> Dict[str, str]:
        """
        Get minimal inline usage rules for hybrid mode
        
        This provides 15 tokens of essential guidance inline while
        referencing the full documentation resource.
        
        Returns:
            Dict with minimal quick reference rules
        """
        return {
            "field_names": "Use [brackets]",
            "required": "Check required=true",
            "enums": "Use exact values",
            "read_only": "Cannot set system fields"
        }
    

    @staticmethod
    def get_workflow_guide() -> Dict[str, Any]:
        """
        Get a step-by-step guide for querying OpenPages workflow stages.

        Covers the key EPIC questions:
          - Show all items in a workflow stage
          - Why can't I promote to the next step?
          - What are the conditions to advance?
          - Who will be the next assignee?
          - Who changed a field and when?

        Returns:
            Dict containing the workflow query guide
        """
        return {
            "title": "OpenPages Workflow Query Guide",
            "version": "1.6",
            "description": (
                "Step-by-step guide for answering common workflow questions using the two MCP workflow tools. "
                "Read openpages://workflow/schema/definitions to understand the response shape of get_workflow_definitions "
                "and openpages://workflow/schema/instances to understand the response shape of get_workflow_instances "
                "(base fields plus optional available_transitions, history, and events enrichment blocks)."
            ),

            "tools_overview": {
                "get_workflow_definitions": (
                    "Returns published workflow definitions. "
                    "Default (include_activities omitted or false): lightweight listing — name, id, label, state only, no stages or transitions. "
                    "Pass include_activities=true only when stage or transition detail is needed. "
                    "When include_activities=true, always pair with activity_detail to control response size: "
                    "use 'structure' (default) for stage/transition navigation questions, "
                    "'actions' when you need to know which fields each action modifies, "
                    "'full' only when inspecting exact field-setter values or date formulas. "
                    "Use 'name' to look up by workflow name or label (case-insensitive exact match). "
                    "Use 'object_type' to filter by GRC object type (single value only). "
                    "Use 'id' to fetch one definition directly."
                ),
                "get_workflow_instances": (
                    "Without 'id': searches active (open) instances using optional filters. "
                    "DEFAULT (both 'user' and 'user_role' omitted): returns ALL open instances across ALL users. "
                    "Pass user_role='assignee' (and omit 'user') to scope to the current user's items. "
                    "Filters: user_role, user, object_type, workflow_definition, stage, grc_object_id, with sorting and pagination. "
                    "Pass grc_object_id with show_available_transitions=true to resolve the active instance "
                    "AND evaluate transitions for that object in a single call. "
                    "With 'id': fetches one specific active instance. "
                    "show_available_transitions also works in search mode when grc_object_id is provided. "
                    "show_history and show_events are ONLY valid with 'id'."
                )
            },

            "argument_reference": {
                "get_workflow_definitions": {
                    "id": {
                        "type": "string (numeric)",
                        "default": "omitted",
                        "multi_value": False,
                        "notes": "Fetches that single definition directly. All other arguments are ignored when id is set."
                    },
                    "name": {
                        "type": "string",
                        "default": "omitted — no name filter",
                        "multi_value": False,
                        "notes": (
                            "Case-insensitive exact match against both technical name and display label. "
                            "Pass whatever the user typed — server resolves both forms. "
                            "Ignored when 'id' is set."
                        )
                    },
                    "object_type": {
                        "type": "string",
                        "default": "omitted — all object types",
                        "multi_value": False,
                        "notes": "Single value only — name or numeric ID. Comma-separated values are NOT supported. Ignored when 'id' is set."
                    },
                    "include_activities": {
                        "type": "boolean",
                        "default": False,
                        "notes": (
                            "False (default): lightweight listing — name, id, label, state only. No stages or transitions. "
                            "True: returns stage and transition detail controlled by activity_detail. "
                            "Only set true when stage or transition detail is actually needed."
                        )
                    },
                    "activity_detail": {
                        "type": "string",
                        "enum": ["structure", "actions", "full"],
                        "default": "structure",
                        "notes": (
                            "Only used when include_activities=true. Controls how much action detail is returned per stage. "
                            "'structure' (default): stage names, labels, types, access_type, transition names, labels, "
                            "targets, has_condition, comment_requirement, is_default, is_automatic, eval_expr. "
                            "Actions reduced to type name only. pre_actions/post_actions omitted. "
                            "Use for: what stages exist, what transitions are available, can I promote, who is next assignee. "
                            "'actions': everything in structure plus field names touched (fields[], target_type), "
                            "pre_actions/post_actions, and validate-action conditions and error messages. "
                            "Use for: what blocks a transition, which fields it sets, and what an entry action does. "
                            "'full': complete field-setter value expression trees, notify/bulk/text_override "
                            "transition flags, all pre/post action detail. "
                            "Use for: exact value set on a field, date formula expressions, notify settings. "
                            "NOTE: activity.name and activity.label are kept at every level — they are not "
                            "duplicates; name is the system identifier used in transition.target references "
                            "and eval_expr, label is the localised UI display string."
                        )
                    }
                },
                "get_workflow_instances_search": {
                    "_applies_when": "'id' is omitted — search mode",
                    "_enrichment_flags_note": "show_history, show_events, and events_limit are NOT valid in search mode — they only work with 'id'. show_available_transitions IS valid in search mode but REQUIRES grc_object_id to also be set.",
                    "grc_object_id": {
                        "type": "string (numeric)",
                        "default": "omitted — no object filter",
                        "multi_value": False,
                        "notes": (
                            "GRC object resource ID (e.g. op_object_id from context). "
                            "Returns only the active workflow instance(s) for that specific object. "
                            "Required when using show_available_transitions in search mode."
                        )
                    },
                    "show_available_transitions": {
                        "type": "boolean",
                        "default": False,
                        "notes": (
                            "When true, appends a top-level available_transitions map (keyed by activity_instance_id) "
                            "to the search response. The MCP layer merges this into each activity_instances[] element "
                            "so the response shape matches the single-instance enriched format. "
                            "REQUIRES grc_object_id to be set — returns HTTP 400 otherwise."
                        )
                    },
                    "user_role": {
                        "type": "string",
                        "default": "omitted — no user filter; combined with 'user' omitted this returns ALL instances",
                        "allowed_values": ["assignee", "subscriber", "oversight"],
                        "multi_value": False,
                        "notes": (
                            "REQUIRED to scope results to a specific user. "
                            "'assignee': filter by activity assignee. "
                            "'subscriber': filter by activity subscriber. "
                            "'oversight': filter by process owner. "
                            "When user_role is set and 'user' is omitted: current session user is applied automatically."
                        )
                    },
                    "user": {
                        "type": "string",
                        "default": "omitted — current session user (effective only when user_role is also set)",
                        "multi_value": False,
                        "notes": (
                            "Omit when querying the current user's items — the session user is resolved automatically from the auth token. "
                            "Pass only when querying a different user (e.g. user='jsmith'). "
                            "Has no effect if user_role is also omitted."
                        )
                    },
                    "object_type": {
                        "type": "string",
                        "default": "omitted — all object types",
                        "multi_value": False,
                        "notes": "Single value only — name or numeric ID. Comma-separated values are NOT supported."
                    },
                    "workflow_definition": {
                        "type": "string",
                        "default": "omitted — all workflows",
                        "multi_value": False,
                        "notes": (
                            "Workflow technical name, display label, or numeric ID. "
                            "Labels are resolved automatically after an empty initial search."
                        )
                    },
                    "stage": {
                        "type": "string",
                        "default": "omitted — all stages",
                        "multi_value": False,
                        "notes": (
                            "Stage system name or display label. Single value only; numeric stage IDs are not accepted. "
                            "Labels are resolved automatically after an empty initial search. "
                            "Check filter_warnings for unknown or ambiguous labels."
                        )
                    },
                    "sort_field": {
                        "type": "string",
                        "default": "due_date",
                        "allowed_values": ["due_date", "workflow", "stage"],
                        "multi_value": False
                    },
                    "sort_direction": {
                        "type": "string",
                        "default": "asc",
                        "allowed_values": ["asc", "desc"],
                        "multi_value": False
                    },
                    "offset": {
                        "type": "integer",
                        "default": 1,
                        "notes": "1-based page number."
                    },
                    "limit": {
                        "type": "integer",
                        "default": 50,
                        "notes": "Maximum results per page. Server default is 50."
                    }
                },
                "get_workflow_instances_single": {
                    "_applies_when": "'id' is provided — single instance fetch",
                    "id": {
                        "type": "string (numeric)",
                        "notes": "Activity instance ID of an active (open) stage. Returns 404 if not found or instance is closed."
                    },
                    "show_available_transitions": {
                        "type": "boolean",
                        "default": False,
                        "notes": (
                            "Appends available_transitions block — condition-evaluated transitions the current user can execute right now. "
                            "Also valid in search mode when grc_object_id is provided (see get_workflow_instances_search)."
                        )
                    },
                    "show_history": {
                        "type": "boolean",
                        "default": False,
                        "notes": "Appends history block — all predecessor stages (complete and cancelled) for the same process."
                    },
                    "show_events": {
                        "type": "boolean",
                        "default": False,
                        "notes": "Appends events block — process audit event log."
                    },
                    "events_limit": {
                        "type": "integer",
                        "default": 50,
                        "notes": "Only used with show_events=true. Pass 0 to return all events."
                    }
                }
            },

            "use_cases": {
                "my_open_items": {
                    "question": "Show me my open workflow items / workflows assigned to me",
                    "steps": [
                        "1. Call get_workflow_instances with user_role='assignee' and omit 'user'.",
                        "2. The server resolves the current user from the session token and filters to their assigned items.",
                        "3. Optionally add object_type or workflow_definition to narrow the results."
                    ],
                    "tip": (
                        "user_role is REQUIRED to scope to the current user. "
                        "Omitting BOTH 'user' and 'user_role' returns all open instances across all users — "
                        "not the current user's items."
                    )
                },

                "show_items_in_stage": {
                    "question": "Show me all issues in stage 'Review'",
                    "steps": [
                        "1. Call get_workflow_instances with stage=<system name or display label>.",
                        "2. The tool automatically resolves a display label after an empty initial search.",
                        "3. If filter_warnings reports an ambiguous label, add workflow_definition or object_type.",
                        "4. The response activity_instances[].workflow.activity.name confirms the resolved stage."
                    ],
                    "tip": "Pass the user's stage value directly; manual definition lookup is not required."
                },

                "why_cant_promote": {
                    "question": "Why can't I promote this item to the next step?",
                    "steps": [
                        "1. Call get_workflow_instances with grc_object_id=<op_object_id> and show_available_transitions=true.",
                        "   This resolves the active instance AND evaluates transitions in ONE call.",
                        "   If activity_instances[] is empty: the item has no open workflow — it may already be closed.",
                        "2. Each element of activity_instances[] now contains an available_transitions block directly.",
                        "3. If available_transitions.transitions is EMPTY: the current user has no available actions.",
                        "   Reasons: conditions not met, wrong access_type, not the assignee, or comment_requirement='required'.",
                        "4. If transitions are present: show the user what actions ARE available (including comment_requirement).",
                        "5. For validation failures, call get_workflow_definitions with include_activities=true "
                        "   and activity_detail='actions'. Inspect validation_condition and validation_error_message.",
                        "6. Cross-reference the condition with the object's field values using execute_openpages_query."
                    ],
                    "key_fields": {
                        "available_transitions[].comment_requirement": "none | optional | required — 'required' blocks execution until a comment is provided.",
                        "available_transitions[].is_automatic": "True means the engine fires this automatically — user does not need to act.",
                        "WFTransitionType.has_condition": "True if a condition guards this transition (from the definition).",
                        "WFActivityType.access_type": "open | assignees | read_only — only assignees can act when access_type=assignees.",
                        "transition.actions[type=validate].validation_condition": "Expression tree defining what must be true.",
                        "transition.actions[type=validate].validation_error_message": "Message shown when validation fails."
                    }
                },

                "next_assignee": {
                    "question": "Who will be in charge of the next step?",
                    "steps": [
                        "1. Call get_workflow_instances with id=<instance_id> and show_available_transitions=true.",
                        "2. Each transition has a 'target' field — the name of the next activity.",
                        "3. Call get_workflow_definitions and inspect the target activity's assignees or access_type.",
                        "4. Note: actual runtime assignees may be set dynamically by pre/post actions."
                    ],
                    "tip": "If assignees are set dynamically, look at pre_actions and post_actions in the definition for FieldSetter actions."
                },

                "workflow_history": {
                    "question": "What stages has this item gone through? When did each stage start?",
                    "steps": [
                        "1. Call get_workflow_instances with id=<instance_id> and show_history=true.",
                        "2. The history.activity_instances array lists ALL stages (completed, cancelled, open) with assignees and timestamps."
                    ]
                },

                "transition_audit": {
                    "question": "Who made which transitions and when?",
                    "steps": [
                        "1. Call get_workflow_instances with id=<instance_id> and show_events=true.",
                        "2. Each event includes: event_type, actor (username), timestamp, and activity_instance_id.",
                        "3. Filter for event_type='transition' to see just transition actions."
                    ]
                },

                "full_picture_one_call": {
                    "question": "Get everything about an instance in one call",
                    "steps": [
                        "1. Call get_workflow_instances with id=<instance_id>, show_available_transitions=true, show_history=true, show_events=true.",
                        "2. The response contains base instance data plus all three enrichment blocks in a single round trip."
                    ]
                },

                "count_items_in_stage": {
                    "question": "How many issues are currently in stage 'Review'?",
                    "steps": [
                        "1. Call get_workflow_instances with stage=<system name or display label> and limit=1.",
                        "2. paging.total_count in the response gives the exact count without fetching all records.",
                        "3. Check filter_warnings before interpreting an empty response as a zero count."
                    ],
                    "tip": (
                        "paging.total_count is always returned regardless of limit. "
                        "Use limit=1 for any count-only question to minimize data transfer."
                    )
                }
            },

            "filtering_instances": {
                "default_no_args": "Omitting both 'user' and 'user_role' returns ALL open instances across ALL users.",
                "by_current_user": "Pass user_role='assignee' (or 'subscriber'/'oversight') and omit 'user' — the server scopes to the current user via the session token.",
                "by_specific_user": "Pass user='jsmith' and user_role='assignee' to see items assigned to a specific user.",
                "by_grc_object": "Pass grc_object_id=<numeric resource ID> (e.g. op_object_id from context) to get only the active instance(s) for that specific GRC object.",
                "by_object_type": "Pass object_type='SOXIssue' (or any configured type) to get_workflow_instances.",
                "by_workflow": (
                    "Pass a workflow technical name, display label, or numeric ID. "
                    "Display labels are resolved automatically after an empty initial search."
                ),
                "by_stage": (
                    "Pass a stage system name or display label. Display labels are resolved automatically; "
                    "use workflow_definition or object_type when filter_warnings reports ambiguity."
                ),
                "count_only": (
                    "For count-only questions, pass limit=1. "
                    "paging.total_count is always present and accurate regardless of page size."
                ),
                "pagination": "Use offset (page number, 1-based) and limit (page size) for large result sets."
            },

            "schema_guide": {
                "openpages://workflow/schema/definitions": (
                    "Response schema for get_workflow_definitions: "
                    "stages (activities), transitions, conditions, actions, and all field types."
                ),
                "openpages://workflow/schema/instances": (
                    "Response schema for get_workflow_instances: base fields (id, status, criticality, due_date, "
                    "assignees, grc_object, workflow) and optional enrichment blocks "
                    "(available_transitions, history, events). "
                    "Each element of the search result activity_instances[] has the same base shape."
                )
            },

            "history_note": (
                "Only 'node'-type activity stages create IWFActivityInstance records tracked in history. "
                "The 'start', 'gateway', and 'end' activity types are structural routing nodes that "
                "auto-transition without creating tracked instances — they will never appear in history results."
            ),

            "common_mistakes": [
                {
                    "mistake": "Calling separate history/events/transitions tools",
                    "correct": "Use get_workflow_instances with id=<id> and show_history=true / show_events=true / show_available_transitions=true. All enrichment is returned in ONE call."
                },
                {
                    "mistake": "Omitting both 'user' and 'user_role' to get the current user's items",
                    "correct": "Omitting both parameters returns ALL open instances across ALL users — not the current user's items. To scope to the current user, pass user_role='assignee' (or 'subscriber'/'oversight') and omit 'user'."
                },
                {
                    "mistake": "Passing 'user' without 'user_role' to query a specific user",
                    "correct": "Passing only 'user' without 'user_role' also filters by assignee (server-side default). Always pass user_role explicitly to make intent clear and avoid ambiguity."
                },
                {
                    "mistake": "Expecting to query a closed/completed workflow instance",
                    "correct": "Both the search endpoint and the single-instance endpoint operate on active (open) instances only. Closed instances are not supported."
                },
                {
                    "mistake": "Expecting 'start' or 'end' stages in workflow instance history",
                    "correct": "Only 'node'-type stages appear in history. Start and end activities are structural nodes that do not create tracked instances."
                },
                {
                    "mistake": "Treating every empty label-filtered response as a genuine zero count",
                    "correct": (
                        "Stage and workflow labels are resolved automatically after an empty initial search. "
                        "Check filter_warnings for unknown or ambiguous labels before reporting zero results."
                    )
                },
                {
                    "mistake": "Fetching a full page of results just to answer 'how many'",
                    "correct": (
                        "Set limit=1 for count-only questions. "
                        "paging.total_count is always in the response regardless of page size."
                    )
                }
            ]
        }

    @staticmethod
    def format_as_minified_json(content: Dict[str, Any]) -> str:
        """
        Format documentation as minified JSON for AI consumption
        
        Args:
            content: Documentation content dictionary
            
        Returns:
            Minified JSON string (no whitespace)
        """
        return json.dumps(content, separators=(',', ':'))


def query_string_escaping_rule(escape_style: str = "backslash") -> str:
    """Return the escaping rule documentation snippet for the given escape style."""
    if escape_style == "backslash":
        return (
            "STRING LITERALS: Escape an apostrophe as \\' ('O\\'Brien') and a question mark as \\? ('What\\?'). "
            "Other backslashes are ordinary characters, and a value cannot end with a backslash. "
            "Doubled quotes ('') are not an escape. "
            "Reserved words inside properly quoted values are data, not commands."
        )
    return (
        "STRING LITERALS: Use doubled single quotes to escape apostrophes: 'O''Brien'. "
        "Reserved words inside properly quoted values are data, not commands."
    )