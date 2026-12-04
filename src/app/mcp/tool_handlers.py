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
Tool Handlers Module

This module handles the execution of MCP tools for OpenPages operations.
It routes tool calls to the appropriate handlers based on tool names and
manages the execution lifecycle including error handling and response formatting.

The ToolHandlers class supports:
- Echo tool for testing
- Context retrieval tool (get_context)
- Skills playbooks (list_skills, get_skill)
- OpenPages workflow tools (get_workflow_definitions, get_workflow_instances)
- OpenPages query tool for executing queries against OpenPages
- Generic object tools (upsert, query, delete, associate, dissociate, trigger_rules)
- Dynamic tool routing based on naming conventions
- Namespace support for tool organization
- Context variable extraction and passing
- AI Auditing integration
"""

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, TypedDict

from src.app.auth.service import PassthroughAuthError
from src.app.auth.token_validator import TokenValidationError
from src.app.mcp.ai_audit import (
    AI_AUDIT_ARGUMENTS,
    AiAuditValidationError,
    AiContext,
    build_ai_context,
    describe_ai_context,
    extract_ai_audit_from_arguments,
)
from src.app.mcp.client_info import get_current_client_info
from src.app.mcp.context import (
    AUTH_CONTEXT_VARIABLES,
    CLIENT_IDENTITY_VARIABLES,
    extract_context_from_arguments,
    parse_op_errors,
    summarize_op_errors,
)
from src.app.observability import metrics as metrics_module
from src.app.observability.logger import get_logger, log_method_call, set_request_context
from src.app.observability.tracing import (
    is_tracing_enabled,
    record_context_error_attributes,
    set_span_error,
    set_span_ok,
    start_async_span,
)
from src.app.utils import build_tool_name

logger = get_logger(__name__)


def _flag_error_text(result: Any) -> Any:
    """Mark a handler result as an MCP error when its first text starts with 'Error'."""
    if isinstance(result, dict):
        if "content" not in result and "result" in result:
            result["content"] = result.pop("result")
        is_error = bool(result.get("isError") or result.get("_isError") or result.get("is_error"))
        items = result.get("content")
        first = items[0] if isinstance(items, list) and items else None
        text = first.get("text") if isinstance(first, dict) else getattr(first, "text", None)
        if isinstance(text, str) and text.startswith("Error"):
            is_error = True
        result["isError"] = is_error
        result["_isError"] = is_error
    return result


class MCPContentItem(TypedDict):
    """Single content item in MCP tool response."""
    type: str  # "text", "image", "resource", etc.
    text: str  # Content text


class MCPToolResponse(TypedDict):
    """Standard MCP tool response format."""
    result: List[MCPContentItem]


class ToolHandlers:
    """
    Handles execution of MCP tools
    
    This class routes tool calls to the appropriate handlers and manages
    the execution of different tool operations.
    """
    
    def __init__(
        self,
        object_tools: Dict[str, Any],
        settings,
        query_tool=None,
        resource_handlers=None,
        mcp_server=None,
        auth_service=None,
        workflow_tools=None,
        skill_registry=None,
    ):
        """
        Initialize tool handlers
        
        Args:
            object_tools: Dictionary of object-specific tool instances
            settings: Application settings
            query_tool: OpenPages query tool instance (optional)
            resource_handlers: ResourceHandlers instance for schema access (optional)
            mcp_server: MCP server instance for dynamic schema loading (optional)
            auth_service: AuthService instance for per-request authentication (optional)
            workflow_tools: WorkflowTools instance for workflow operations (optional)
            skill_registry: SkillRegistry instance for serving GRC playbooks (optional)
        """
        self.object_tools = object_tools
        self.settings = settings
        self.query_tool = query_tool
        self.resource_handlers = resource_handlers
        self.mcp_server = mcp_server
        self.auth_service = auth_service
        self.workflow_tools = workflow_tools
        self.skill_registry = skill_registry

        # Build the generic tool names based on namespace
        namespace = settings.NAMESPACE
        self.generic_delete_tool_name = build_tool_name("delete_object", namespace)
        self.generic_associate_tool_name = build_tool_name("associate_objects", namespace)
        self.generic_dissociate_tool_name = build_tool_name("dissociate_objects", namespace)
        self.generic_upsert_tool_name = f"{namespace}_upsert_object" if namespace else "upsert_object"
        self.trigger_rules_tool_name = build_tool_name("trigger_rules", namespace)
        self.workflow_definitions_tool_name = build_tool_name("get_workflow_definitions", namespace)
        self.workflow_instances_tool_name = build_tool_name("get_workflow_instances", namespace)
    
    async def cleanup(self):
        """Cleanup resources."""
        pass
    
    def _extract_tenant_id(self, base_url: str) -> Optional[str]:
        """Extract tenant_id from OpenPages URL with multiple pattern support."""
        if not base_url:
            return None
        
        patterns = [
            (r'https?://([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.[^/]+\.aws\.[^/]+\.governance\.ibm\.com', 'AWS UUID'),
            (r'https?://([^.]+)\.region\.gc\.aws', 'AWS GovCloud'),
            (r'https?://([^.]+)\.[^/]+\.aws\.[^/]+\.governance\.ibm\.com', 'AWS Standard'),
            (r'https?://([^.]+)\.openpages\.ibm\.com', 'IBM Cloud'),
            (r'https?://openpages\.([^.]+)\.com', 'Alternative'),
        ]
        
        for pattern, pattern_name in patterns:
            match = re.search(pattern, base_url)
            if match:
                tenant_id = match.group(1)
                logger.info(f"Extracted tenant_id '{tenant_id}' from URL using {pattern_name} pattern")
                return tenant_id
        
        match = re.match(r'https?://([^.]+)\.', base_url)
        if match:
            tenant_id = match.group(1)
            logger.warning(f"Extracted tenant_id '{tenant_id}' using fallback pattern (first subdomain)")
            return tenant_id
        
        logger.warning(f"Could not extract tenant_id from URL: {base_url}")
        return None
    
    async def _resolve_auth_and_user(self, context) -> tuple:
        """
        Resolve auth override for API authentication.
        
        NOTE: This method is for API authentication only, NOT for logging.
        User ID for logging is set in handle_call_tool before this is called.

        Raises PassthroughAuthError or TokenValidationError on passthrough failures.

        Returns:
            Tuple of (auth_override_string_or_None, AuthResult_or_None)
        """
        if not self.auth_service:
            return None, None

        auth_result = await self.auth_service.resolve_user_auth(context)
        auth_override = auth_result.auth_header if auth_result else None
        return auth_override, auth_result

    async def _resolve_auth_override(self, context) -> tuple:
        """
        Resolve auth override from context variable.
        DEPRECATED: Use _resolve_auth_and_user instead.
        """
        return await self._resolve_auth_and_user(context)
    
    async def _get_default_parent_id(self, object_type: str, auth_override: Optional[str] = None) -> Optional[str]:
        """Query for the default parent entity based on object type."""
        try:
            logger.info("Fetching default primary parent entity based on object type")

            if object_type == "Register":
                logger.info("Querying for default parent 'Use Case Library'")
                result = await self.mcp_server.client.query(
                    statement="SELECT [Resource ID] FROM [SOXBusEntity] WHERE [Name] = 'Use Case Library'",
                    limit=1,
                    auth_override=auth_override
                )
                
                if result and result.get("rows") and len(result["rows"]) > 0:
                    fields = result["rows"][0].get("fields", [])
                    if fields and len(fields) > 0:
                        for field in fields:
                            if field.get("name") == "Resource ID":
                                parent_id = field.get("value")
                                if parent_id:
                                    logger.info(f"Found default parent 'Use Case Library': {parent_id}")
                                    return parent_id
                
                logger.warning("Default parent 'Use Case Library' not found")
                return None
            
        except Exception as e:
            logger.warning(f"Failed to query for default parent: {e}")
            return None

    def _resolve_ai_context(
        self, ai_audit_args: Dict[str, Any], tool_label: str
    ) -> tuple[Optional[AiContext], Optional[Dict[str, Any]]]:
        """
        Resolve extracted AI auditing arguments into the REST payload object.

        Returns:
            Tuple of (resolved ai_context or None, error response to return to
            the caller or None to carry on)
        """
        try:
            ai_context = build_ai_context(ai_audit_args, get_current_client_info())
        except AiAuditValidationError as e:
            logger.warning(f"AI auditing rejected the '{tool_label}' request: {e}")
            return None, {
                "result": [
                    {"type": "text", "text": f"Error: {str(e)}"}
                ],
                "_isError": True
            }
        return ai_context, None

    async def _execute_tool(self, tool_method, **kwargs):
        """Execute a tool method."""
        return await tool_method(**kwargs)
    
    def _resolve_object_type(self, object_type_input: str) -> Union[Tuple[str, str], Dict[str, Any]]:
        """
        Resolve an object_type string (tool_prefix, type_id, or display_name) to (tool_prefix, type_id).
        Returns an error dict with content/isError if not found or no tool available.
        """
        lookup_key = object_type_input.strip().lower()
        type_mapping = {}
        for obj_config in self.settings.OPENPAGES_OBJECT_TYPES:
            tool_prefix = obj_config.get("tool_prefix")
            config_type_id = obj_config.get("type_id")
            display_name = obj_config.get("display_name")
            
            if tool_prefix:
                type_mapping[tool_prefix.lower()] = (tool_prefix, config_type_id)
                if config_type_id:
                    type_mapping[config_type_id.lower()] = (tool_prefix, config_type_id)
                if display_name:
                    type_mapping[display_name.lower()] = (tool_prefix, config_type_id)

        if lookup_key in type_mapping:
            object_type, type_id = type_mapping[lookup_key]
            if object_type not in self.object_tools:
                logger.warning(f"No tool available for object type: {object_type}")
                return {
                    "content": [
                        {"type": "text", "text": f"Error: No tool available for object type: {object_type_input}"}
                    ],
                    "isError": True,
                }
            return (object_type, type_id)

        logger.warning(f"Invalid object_type: {object_type_input}")
        available_types = sorted(list(set([v[0] for v in type_mapping.values()])))
        return {
            "content": [
                {"type": "text", "text": f"Error: Invalid object_type '{object_type_input}'. Available types: {', '.join(available_types)}"}
            ],
            "isError": True,
        }

    @log_method_call(log_args=True, log_result=True, level=logging.DEBUG)
    async def handle_echo_tool(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Handle the echo tool."""
        cleaned_args, context = extract_context_from_arguments(arguments)
        text = cleaned_args.get("text", "")
        logger.debug(f"Echo tool called with text: {text[:100]}, context: {context}")
        
        response_text = f"Echo: {text}"
        if context.to_dict():
            response_text += f"\n\nContext: {context.to_dict()}"
        
        return {
            "content": [
                {"type": "text", "text": response_text}
            ],
            "isError": False
        }
    
    @log_method_call(log_args=False, level=logging.DEBUG)
    async def handle_get_context_tool(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle the get_context tool.

        Returns the current OpenPages UI context passed by the client:
        which object the user is viewing, the view type and name, workflow
        stage, user identity, locale, base URL, and errors.
        """
        cleaned_args, context = extract_context_from_arguments(arguments)

        # Return all context vars except auth credentials
        ctx_data = {k: v for k, v in context.to_dict().items() if k not in AUTH_CONTEXT_VARIABLES}

        op_errors = context.op_errors
        parsed_errors = parse_op_errors(op_errors)
        malformed = bool(op_errors) and parsed_errors is None
        error_count = len(parsed_errors) if parsed_errors else (1 if malformed else 0)
        has_errors = error_count > 0

        error_summary: Dict[str, Any] = {"has_op_errors": has_errors}
        if parsed_errors:
            error_summary.update(summarize_op_errors(parsed_errors))
        elif malformed:
            logger.warning(f"Malformed op_errors context received: {type(op_errors).__name__}")
            error_summary["op_errors_count"] = 1
            error_summary["error_type"] = "malformed"

        logger.info("Context retrieved by agent", extra_fields=error_summary)

        record_context_error_attributes(has_errors=has_errors, error_count=error_count)

        logger.debug(f"get_context returning keys: {list(ctx_data.keys())}")

        return {
            "result": [
                {
                    "type": "text",
                    "text": json.dumps(ctx_data)
                }
            ]
        }

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_list_skills(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle the list_skills tool.

        Returns the catalog of available GRC playbooks: name + description for each skill.
        """
        if not self.skill_registry or not self.skill_registry.enabled:
            return {
                "result": [
                    {"type": "text", "text": "No skills are available on this server."}
                ]
            }

        catalog = self.skill_registry.get_catalog()
        if not catalog:
            return {
                "result": [
                    {"type": "text", "text": "No skills are available on this server."}
                ]
            }

        lines = ["Available GRC Skills", "=" * 40]
        for entry in catalog:
            version = f" (v{entry['version']})" if entry.get("version") else ""
            lines.append(f"\nName: {entry['name']}{version}")
            lines.append(f"Description: {entry['description']}")

        lines.append("\n" + "=" * 40)
        lines.append(f"Total: {len(catalog)} skill(s)")
        lines.append("\nUse get_skill(name=<name>) to read a skill's full instructions.")

        return {
            "result": [
                {"type": "text", "text": "\n".join(lines)}
            ]
        }

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_get_skill(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle the get_skill tool.

        Returns the full SKILL.md content for a named skill, or a specific reference file.
        """
        cleaned_args, _ = extract_context_from_arguments(arguments)

        name = cleaned_args.get("name", "").strip()
        reference = cleaned_args.get("reference", "").strip() or None

        if not name:
            return {
                "result": [
                    {"type": "text", "text": "Error: 'name' is required. Call list_skills to see available skill names."}
                ],
                "_isError": True
            }

        if not self.skill_registry or not self.skill_registry.enabled:
            return {
                "result": [
                    {"type": "text", "text": "Skills are not available on this server."}
                ]
            }

        if reference:
            content = self.skill_registry.get_reference(name, reference)
            if content is None:
                available = self.skill_registry.list_reference_files(name)
                if not available:
                    hint = "This skill has no reference files."
                else:
                    hint = f"Available reference files: {', '.join(available)}"
                return {
                    "result": [
                        {"type": "text", "text": f"Reference '{reference}' not found for skill '{name}'. {hint}"}
                    ],
                    "_isError": True
                }
            return {"result": [{"type": "text", "text": content}]}

        content = self.skill_registry.get_skill(name)
        if content is None:
            catalog = self.skill_registry.get_catalog()
            available_names = [e["name"] for e in catalog]
            return {
                "result": [
                    {
                        "type": "text",
                        "text": (
                            f"Skill '{name}' not found. "
                            f"Call list_skills to see available skills. "
                            f"Available: {', '.join(available_names) if available_names else 'none'}"
                        )
                    }
                ],
                "_isError": True
            }

        return {"result": [{"type": "text", "text": content}]}

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_get_workflow_definitions(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Handle the get_workflow_definitions tool."""
        cleaned_args, context = extract_context_from_arguments(arguments)
        auth_override, _ = await self._resolve_auth_and_user(context)

        if not self.workflow_tools:
            logger.error("workflow_tools is None in handle_get_workflow_definitions")
            return {
                "result": [{"type": "text", "text": "Error: workflow tools not initialized"}],
                "_isError": True
            }

        tool_name = self.workflow_definitions_tool_name
        t_start = time.monotonic()
        async with start_async_span(f"mcp.tool.{tool_name}") as span:
            try:
                result = await self.workflow_tools.get_workflow_definitions(
                    cleaned_args, auth_override=auth_override
                )
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_ok(span, duration_ms=duration_ms)
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(tool_name=tool_name, status="success").inc()
                    metrics_module.tool_execution_duration_seconds.labels(tool_name=tool_name).observe(duration_ms / 1000.0)
                return {"result": [{"type": "text", "text": item.text} for item in result]}
            except Exception as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_error(span, e, duration_ms=duration_ms)
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(tool_name=tool_name, status="error").inc()
                    metrics_module.tool_execution_duration_seconds.labels(tool_name=tool_name).observe(duration_ms / 1000.0)
                    metrics_module.tool_execution_errors_total.labels(tool_name=tool_name, error_type=type(e).__name__).inc()
                logger.error(f"Error in {tool_name}: {e}", exc_info=True)
                return {
                    "result": [{"type": "text", "text": f"Error fetching workflow definitions: {str(e)}"}],
                    "_isError": True
                }

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_get_workflow_instances(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Handle the get_workflow_instances tool."""
        cleaned_args, context = extract_context_from_arguments(arguments)
        auth_override, _ = await self._resolve_auth_and_user(context)

        if not self.workflow_tools:
            logger.error("workflow_tools is None in handle_get_workflow_instances")
            return {
                "result": [{"type": "text", "text": "Error: workflow tools not initialized"}],
                "_isError": True
            }

        tool_name = self.workflow_instances_tool_name
        t_start = time.monotonic()
        async with start_async_span(f"mcp.tool.{tool_name}") as span:
            try:
                result = await self.workflow_tools.get_workflow_instances(
                    cleaned_args, auth_override=auth_override
                )
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_ok(span, duration_ms=duration_ms)
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(tool_name=tool_name, status="success").inc()
                    metrics_module.tool_execution_duration_seconds.labels(tool_name=tool_name).observe(duration_ms / 1000.0)
                return {"result": [{"type": "text", "text": item.text} for item in result]}
            except Exception as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_error(span, e, duration_ms=duration_ms)
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(tool_name=tool_name, status="error").inc()
                    metrics_module.tool_execution_duration_seconds.labels(tool_name=tool_name).observe(duration_ms / 1000.0)
                    metrics_module.tool_execution_errors_total.labels(tool_name=tool_name, error_type=type(e).__name__).inc()
                logger.error(f"Error in {tool_name}: {e}", exc_info=True)
                return {
                    "result": [{"type": "text", "text": f"Error fetching workflow instances: {str(e)}"}],
                    "_isError": True
                }

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_trigger_rules_tool(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Handle the trigger_rules tool to invoke OpenPages rules engine on an object."""
        cleaned_args, context = extract_context_from_arguments(arguments)
        logger.debug(f"Trigger rules tool context: {context}")

        auth_override, auth_result = await self._resolve_auth_override(context)
        if auth_result and auth_result.username:
            set_request_context(user_id=auth_result.username)

        object_id = cleaned_args.get("object_id") or cleaned_args.get("resource_id") or cleaned_args.get("id")
        object_type = cleaned_args.get("object_type", "")

        if not object_id:
            logger.error("object_id not provided in trigger_rules request", extra_fields={
                "operation": "trigger_rules",
                "object_type": object_type
            })
            return {
                "result": [
                    {"type": "text", "text": "Error: object_id is required"}
                ],
                "_isError": True
            }

        cleaned_args["object_id"] = object_id

        tool = None
        if object_type and object_type in self.object_tools:
            tool = self.object_tools[object_type]
        elif self.object_tools:
            tool = next(iter(self.object_tools.values()))
        else:
            from src.app.tools.generic_object_tools import GenericObjectTools
            tool = GenericObjectTools(self.query_tool.client if self.query_tool else None, {"type_id": object_type})

        result = await self._execute_tool(
            tool.trigger_rules,
            arguments=cleaned_args,
            auth_override=auth_override
        )
        return {
            "result": [{"type": "text", "text": item.text} for item in result]
        }

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_generic_delete_tool(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle the generic delete_object tool that works for all configured object types
        """
        cleaned_args, context = extract_context_from_arguments(arguments)
        logger.debug(f"Delete tool context: {context}")
        
        auth_override, auth_result = await self._resolve_auth_and_user(context)

        cleaned_args, ai_audit_args = extract_ai_audit_from_arguments(cleaned_args)
        ai_context, ai_audit_error = self._resolve_ai_context(ai_audit_args, "delete_object")
        if ai_audit_error:
            return ai_audit_error

        object_type_input = cleaned_args.get("object_type", "")
        resource_id = cleaned_args.get("resource_id")
        path = cleaned_args.get("path")
        name = cleaned_args.get("name")
        
        if not object_type_input:
            logger.error("object_type not provided in delete_object request")
            return {
                "content": [
                    {"type": "text", "text": "Error: object_type is required"}
                ],
                "isError": True
            }
        
        if not resource_id and not path and not name:
            return {
                "content": [
                    {"type": "text", "text": "Error: At least one of resource_id, path, or name is required"}
                ],
                "isError": True
            }

        resolved = self._resolve_object_type(object_type_input)
        if isinstance(resolved, dict):
            return resolved
        object_type, type_id = resolved
        tool = self.object_tools[object_type]
        logger.info(f"Executing generic delete operation for {object_type}")
        
        span_attrs: Dict[str, Any] = {}
        if is_tracing_enabled():
            span_attrs = {
                "tool.operation": "delete",
                "tool.object_type": object_type,
                "ai_audit.enabled": bool(ai_context),
            }
            if ai_context:
                span_attrs["ai_audit.source_name"] = ai_context["ai_source_name"]
                span_attrs["ai_audit.source_type"] = ai_context["ai_source_type"]
        if ai_context:
            logger.info(f"Delete carries AI audit context: {describe_ai_context(ai_context)}")

        t_start = time.monotonic()
        async with start_async_span("mcp.tool.delete_object", attributes=span_attrs) as span:
            try:
                result = await tool.delete_object(cleaned_args, auth_override=auth_override, ai_context=ai_context)
                
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_ok(span, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name=self.generic_delete_tool_name,
                        status="success"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name=self.generic_delete_tool_name
                    ).observe(duration_ms / 1000.0)
                
                logger.debug(f"Generic delete operation completed successfully for {object_type}")
                return {
                    "result": [{"type": "text", "text": item.text} for item in result]
                }
                
            except Exception as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_error(span, e, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name=self.generic_delete_tool_name,
                        status="error"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name=self.generic_delete_tool_name
                    ).observe(duration_ms / 1000.0)
                    metrics_module.tool_execution_errors_total.labels(
                        tool_name=self.generic_delete_tool_name,
                        error_type=type(e).__name__
                    ).inc()
                
                logger.error(f"Error handling delete_object for {object_type}: {e}", exc_info=True, extra_fields={
                    "object_type": object_type,
                    "error_type": type(e).__name__
                })
                return {
                    "result": [
                        {"type": "text", "text": f"Error deleting {object_type}: {str(e)}"}
                    ],
                    "_isError": True
                }

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_generic_upsert_tool(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle the generic upsert_object tool that works for all configured object types
        """
        cleaned_args, context = extract_context_from_arguments(arguments)
        logger.debug(f"Upsert tool context: {context}")

        auth_override, auth_result = await self._resolve_auth_and_user(context)

        cleaned_args, ai_audit_args = extract_ai_audit_from_arguments(cleaned_args)
        ai_context, ai_audit_error = self._resolve_ai_context(ai_audit_args, "upsert_object")
        if ai_audit_error:
            return ai_audit_error

        object_type_input = cleaned_args.get("object_type", "")
        name = cleaned_args.get("name")
        
        if not object_type_input:
            logger.error("object_type not provided in upsert_object request")
            return {
                "result": [
                    {"type": "text", "text": "Error: object_type is required"}
                ],
                "_isError": True
            }
            
        if not name:
            logger.error("name not provided in upsert_object request")
            return {
                "result": [
                    {"type": "text", "text": "Error: name is required"}
                ],
                "_isError": True
            }
        
        resolved = self._resolve_object_type(object_type_input)
        if isinstance(resolved, dict):
            return resolved
        object_type, type_id = resolved
        tool = self.object_tools[object_type]
        logger.info(f"Executing generic upsert operation for {object_type}")
        
        span_attrs: Dict[str, Any] = {}
        if is_tracing_enabled():
            span_attrs = {
                "tool.operation": "upsert",
                "tool.object_type": object_type,
                "ai_audit.enabled": bool(ai_context),
            }
            if ai_context:
                span_attrs["ai_audit.source_name"] = ai_context["ai_source_name"]
                span_attrs["ai_audit.source_type"] = ai_context["ai_source_type"]
        if ai_context:
            logger.info(f"Upsert carries AI audit context: {describe_ai_context(ai_context)}")

        t_start = time.monotonic()
        async with start_async_span("mcp.tool.upsert_object", attributes=span_attrs) as span:
            try:
                merged_args = {}
                fields = cleaned_args.get("fields", {})
                
                for key, value in cleaned_args.items():
                    if key != "fields":
                        merged_args[key] = value
                
                if fields and isinstance(fields, dict):
                    for field_name, field_value in fields.items():
                        merged_args[field_name] = field_value
                
                copy_from = cleaned_args.get("copy_from")
                if copy_from:
                    logger.info(f"Copying properties from source object: {copy_from}")
                    try:
                        source_obj = None
                        if copy_from.isdigit():
                            source_obj = await tool.client.get_content(copy_from, auth_override=auth_override)
                        elif copy_from.startswith('/'):
                            source_obj = await tool.client.get_content(copy_from, auth_override=auth_override)
                        else:
                            query = f"SELECT [Resource ID], [Name] FROM [{tool.type_id}] WHERE [Name] = '{copy_from}' LIMIT 2"
                            result = await tool.client.query(query, auth_override=auth_override)
                            rows = result.get('rows', [])
                            
                            if len(rows) == 0:
                                return {
                                    "result": [
                                        {"type": "text", "text": f"Error: Source object '{copy_from}' not found for copying"}
                                    ],
                                    "_isError": True
                                }
                            elif len(rows) > 1:
                                return {
                                    "result": [
                                        {"type": "text", "text": f"Error: Multiple source objects found with name '{copy_from}'. Please specify Resource ID or path."}
                                    ],
                                    "_isError": True
                                }
                            else:
                                source_id = rows[0]['fields'][0]['value']
                                source_obj = await tool.client.get_content(str(source_id), auth_override=auth_override)
                        
                        if not source_obj:
                            return {
                                "result": [
                                    {"type": "text", "text": f"Error: Failed to retrieve source object '{copy_from}'"}
                                ],
                                "_isError": True
                            }
                        
                        type_def = await tool.get_type_definition(tool.type_id, auth_override=auth_override)
                        field_defs = type_def.get('field_definitions', [])
                        read_only_fields = set()
                        for fd in field_defs:
                            if fd.get('read_only', False):
                                read_only_fields.add(fd.get('name'))
                        
                        system_fields = {
                            'Resource ID', 'Name', 'Location', 'Creation Date', 'Created By',
                            'Modification Date', 'Last Modified By', 'System Object Identifier'
                        }
                        
                        source_fields = {}
                        location_value = None
                        
                        for field in source_obj.get('fields', {}).get('field', []):
                            field_name = field['name']
                            field_value = field.get('value')
                            
                            if field_name == 'Location':
                                location_value = field_value
                                continue
                            
                            if field_name in system_fields:
                                continue
                            
                            if field_name in read_only_fields:
                                continue
                            
                            if field_value is None:
                                continue
                            
                            if field_name == 'Description':
                                source_fields['description'] = field_value
                            elif field_name == 'Title':
                                source_fields['title'] = field_value
                            else:
                                source_fields[field_name] = field_value
                        
                        if location_value and '/' in location_value:
                            parts = location_value.split('/')
                            if len(parts) > 1:
                                parent_path = '/'.join(parts[:-1])
                                if parent_path and parent_path != '/':
                                    try:
                                        parent_id = await tool.resolve_path_to_id(parent_path, auth_override=auth_override)
                                        if parent_id and parent_id.isdigit() and parent_id != parent_path:
                                            source_fields['primaryParentId'] = parent_id
                                    except Exception as e:
                                        logger.warning(f"Error resolving parent path '{parent_path}': {e}")
                        
                        for key, value in source_fields.items():
                            if key not in merged_args and key not in fields:
                                merged_args[key] = value
                        
                    except Exception as e:
                        logger.error(f"Error copying from source object: {e}", exc_info=True)
                        return {
                            "result": [
                                {"type": "text", "text": f"Error copying from source object '{copy_from}': {str(e)}"}
                            ],
                            "_isError": True
                        }
                
                result = await tool.upsert_object(merged_args, auth_override=auth_override, ai_context=ai_context)
                
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_ok(span, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name=self.generic_upsert_tool_name,
                        status="success"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name=self.generic_upsert_tool_name
                    ).observe(duration_ms / 1000.0)
                
                logger.debug(f"Generic upsert operation completed successfully for {object_type}")
                return {
                    "result": [{"type": "text", "text": item.text} for item in result]
                }
                
            except Exception as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_error(span, e, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name=self.generic_upsert_tool_name,
                        status="error"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name=self.generic_upsert_tool_name
                    ).observe(duration_ms / 1000.0)
                    metrics_module.tool_execution_errors_total.labels(
                        tool_name=self.generic_upsert_tool_name,
                        error_type=type(e).__name__
                    ).inc()
                
                logger.error(f"Error handling upsert_object for {object_type}: {e}", exc_info=True, extra_fields={
                    "object_type": object_type,
                    "error_type": type(e).__name__
                })
                return {
                    "result": [
                        {"type": "text", "text": f"Error upserting {object_type}: {str(e)}"}
                    ],
                    "_isError": True
                }

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_generic_associate_tool(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle the generic associate_objects tool that works for all configured object types
        """
        cleaned_args, context = extract_context_from_arguments(arguments)
        logger.debug(f"Associate tool context: {context}")

        auth_override, auth_result = await self._resolve_auth_and_user(context)

        object_type_input = cleaned_args.get("object_type", "")

        if not object_type_input:
            logger.error("object_type not provided in associate_objects request")
            return {
                "result": [
                    {"type": "text", "text": "Error: object_type is required"}
                ],
                "_isError": True
            }
        
        resolved = self._resolve_object_type(object_type_input)
        if isinstance(resolved, dict):
            return resolved
        object_type, type_id = resolved
        tool = self.object_tools[object_type]
        logger.info(f"Executing generic associate operation for {object_type}")

        span_attrs: Dict[str, Any] = {}
        if is_tracing_enabled():
            span_attrs = {
                "tool.operation": "associate",
                "tool.object_type": object_type,
            }
        t_start = time.monotonic()
        async with start_async_span("mcp.tool.associate_objects", attributes=span_attrs) as span:
            try:
                result = await tool.associate_objects(cleaned_args, auth_override=auth_override)
                
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_ok(span, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name=self.generic_associate_tool_name,
                        status="success"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name=self.generic_associate_tool_name
                    ).observe(duration_ms / 1000.0)
                
                logger.debug(f"Generic associate operation completed successfully for {object_type}")
                return {
                    "result": [{"type": "text", "text": item.text} for item in result]
                }
                
            except Exception as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_error(span, e, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name=self.generic_associate_tool_name,
                        status="error"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name=self.generic_associate_tool_name
                    ).observe(duration_ms / 1000.0)
                    metrics_module.tool_execution_errors_total.labels(
                        tool_name=self.generic_associate_tool_name,
                        error_type=type(e).__name__
                    ).inc()
                
                logger.error(f"Error handling associate_objects for {object_type}: {e}", exc_info=True, extra_fields={
                    "object_type": object_type,
                    "error_type": type(e).__name__
                })
                return {
                    "result": [
                        {"type": "text", "text": f"Error associating {object_type}: {str(e)}"}
                    ],
                    "_isError": True
                }
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_generic_dissociate_tool(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle the generic dissociate_objects tool that works for all configured object types
        """
        cleaned_args, context = extract_context_from_arguments(arguments)
        logger.debug(f"Dissociate tool context: {context}")

        auth_override, auth_result = await self._resolve_auth_and_user(context)

        object_type_input = cleaned_args.get("object_type", "")

        if not object_type_input:
            logger.error("object_type not provided in dissociate_objects request")
            return {
                "result": [
                    {"type": "text", "text": "Error: object_type is required"}
                ],
                "_isError": True
            }
        
        resolved = self._resolve_object_type(object_type_input)
        if isinstance(resolved, dict):
            return resolved
        object_type, type_id = resolved
        tool = self.object_tools[object_type]
        logger.info(f"Executing generic dissociate operation for {object_type}")

        span_attrs: Dict[str, Any] = {}
        if is_tracing_enabled():
            span_attrs = {
                "tool.operation": "dissociate",
                "tool.object_type": object_type,
            }
        t_start = time.monotonic()
        async with start_async_span("mcp.tool.dissociate_objects", attributes=span_attrs) as span:
            try:
                result = await tool.dissociate_objects(cleaned_args, auth_override=auth_override)
                
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_ok(span, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name=self.generic_dissociate_tool_name,
                        status="success"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name=self.generic_dissociate_tool_name
                    ).observe(duration_ms / 1000.0)
                
                logger.debug(f"Generic dissociate operation completed successfully for {object_type}")
                return {
                    "result": [{"type": "text", "text": item.text} for item in result]
                }
                
            except Exception as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_error(span, e, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name=self.generic_dissociate_tool_name,
                        status="error"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name=self.generic_dissociate_tool_name
                    ).observe(duration_ms / 1000.0)
                    metrics_module.tool_execution_errors_total.labels(
                        tool_name=self.generic_dissociate_tool_name,
                        error_type=type(e).__name__
                    ).inc()
                
                logger.error(f"Error handling dissociate_objects for {object_type}: {e}", exc_info=True, extra_fields={
                    "object_type": object_type,
                    "error_type": type(e).__name__
                })
                return {
                    "result": [
                        {"type": "text", "text": f"Error dissociating {object_type}: {str(e)}"}
                    ],
                    "_isError": True
                }
    
    async def handle_openpages_query_tool(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Handle the OpenPages query tool."""
        cleaned_args, context = extract_context_from_arguments(arguments)
        logger.debug(f"Query tool context: {context}")
        
        auth_override, auth_result = await self._resolve_auth_and_user(context)
        
        if not self.query_tool:
            logger.error("OpenPages query tool not initialized")
            return {
                "result": [
                    {"type": "text", "text": "Error: OpenPages query tool not initialized"}
                ],
                "_isError": True
            }
        
        query = cleaned_args.get("query")
        if not query:
            logger.error("Query parameter is required")
            return {
                "result": [
                    {"type": "text", "text": "Error: Query parameter is required"}
                ],
                "_isError": True
            }
        
        offset = cleaned_args.get("offset", 0)
        limit = cleaned_args.get("limit", 20)
        format_type = cleaned_args.get("format", "table")
        
        logger.info(f"Executing OpenPages query (offset: {offset}, limit: {limit}, format: {format_type}): {query[:100]}...")
        
        span_attrs: Dict[str, Any] = {}
        if is_tracing_enabled():
            span_attrs = {
                "query.format": format_type,
                "query.limit": limit,
                "query.offset": offset,
            }
        t_start = time.monotonic()
        async with start_async_span("mcp.tool.execute_openpages_query", attributes=span_attrs) as span:
            try:
                result = await self.query_tool.execute_query(
                    query=query,
                    offset=offset,
                    limit=limit,
                    format_type=format_type,
                    auth_override=auth_override
                )
                
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_ok(span, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name="execute_openpages_query",
                        status="success"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name="execute_openpages_query"
                    ).observe(duration_ms / 1000.0)
                
                logger.debug("OpenPages query executed successfully")
                return {
                    "result": [{"type": "text", "text": item.text} for item in result]
                }
                
            except Exception as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_error(span, e, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name="execute_openpages_query",
                        status="error"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name="execute_openpages_query"
                    ).observe(duration_ms / 1000.0)
                    metrics_module.tool_execution_errors_total.labels(
                        tool_name="execute_openpages_query",
                        error_type=type(e).__name__
                    ).inc()
                
                logger.error(f"Error executing OpenPages query: {e}", exc_info=True, extra_fields={
                    "error_type": type(e).__name__
                })
                return {
                    "result": [
                        {"type": "text", "text": f"Error executing query: {str(e)}"}
                    ],
                    "_isError": True
                }
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_generic_tool(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle dynamic tools using GenericObjectTools
        """
        cleaned_args, context = extract_context_from_arguments(arguments)
        logger.debug(f"Dynamic tool '{tool_name}' context: {context}")
        
        auth_override, auth_result = await self._resolve_auth_and_user(context)
        
        parts = tool_name.split('_')
        
        namespace = None
        operation_index = 0
        
        for obj_config in self.settings.OPENPAGES_OBJECT_TYPES:
            config_namespace = obj_config.get("namespace", "")
            if config_namespace and parts[0] == config_namespace:
                namespace = config_namespace
                operation_index = 1
                break
        
        if len(parts) < operation_index + 2:
            return {
                "result": [
                    {"type": "text", "text": f"Invalid tool name format: {tool_name}"}
                ],
                "_isError": True
            }
            
        operation = parts[operation_index]  # upsert, query, delete
        obj_type = '_'.join(parts[operation_index + 1:])  # control, issue, etc.
        
        if obj_type.endswith('s') and operation == 'query':
            obj_type = obj_type[:-1]
            
        if obj_type not in self.object_tools:
            logger.warning(f"No tool available for object type: {obj_type}")
            return {
                "result": [
                    {"type": "text", "text": f"Error: No tool available for object type: {obj_type}"}
                ],
                "_isError": True
            }
            
        tool = self.object_tools[obj_type]
        logger.debug(f"Routing to {operation} operation for {obj_type}")

        span_attrs: Dict[str, Any] = {}
        if is_tracing_enabled():
            span_attrs = {
                "tool.name": tool_name,
                "tool.operation": operation,
                "tool.object_type": obj_type,
            }
        t_start = time.monotonic()
        async with start_async_span(f"mcp.tool.{tool_name}", attributes=span_attrs) as span:
            try:
                if operation == 'upsert':
                    logger.info(f"Executing upsert operation for {obj_type}")
                    cleaned_args, ai_audit_args = extract_ai_audit_from_arguments(cleaned_args)
                    ai_context, ai_audit_error = self._resolve_ai_context(ai_audit_args, tool_name)
                    if ai_audit_error:
                        return ai_audit_error
                    result = await self._execute_tool(
                        tool.upsert_object,
                        arguments=cleaned_args, auth_override=auth_override,
                        ai_context=ai_context
                    )
                elif operation == 'query':
                    logger.info(f"Executing query operation for {obj_type}")
                    result = await self._execute_tool(
                        tool.query_objects,
                        arguments=cleaned_args, auth_override=auth_override
                    )
                elif operation == 'delete':
                    logger.info(f"Executing delete operation for {obj_type}")
                    cleaned_args, ai_audit_args = extract_ai_audit_from_arguments(cleaned_args)
                    ai_context, ai_audit_error = self._resolve_ai_context(ai_audit_args, tool_name)
                    if ai_audit_error:
                        return ai_audit_error
                    result = await self._execute_tool(
                        tool.delete_object,
                        arguments=cleaned_args, auth_override=auth_override,
                        ai_context=ai_context
                    )
                else:
                    logger.warning(f"Unknown operation: {operation}")
                    return {
                        "result": [
                            {"type": "text", "text": f"Unknown operation: {operation}"}
                        ],
                        "_isError": True
                    }
                    
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_ok(span, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name=tool_name,
                        status="success"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name=tool_name
                    ).observe(duration_ms / 1000.0)
                
                logger.debug(f"Tool execution completed successfully for {tool_name}")
                return {
                    "result": [{"type": "text", "text": item.text} for item in result]
                }
                
            except Exception as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_error(span, e, duration_ms=duration_ms)
                
                if metrics_module.is_metrics_enabled():
                    metrics_module.tool_executions_total.labels(
                        tool_name=tool_name,
                        status="error"
                    ).inc()
                    metrics_module.tool_execution_duration_seconds.labels(
                        tool_name=tool_name
                    ).observe(duration_ms / 1000.0)
                    metrics_module.tool_execution_errors_total.labels(
                        tool_name=tool_name,
                        error_type=type(e).__name__
                    ).inc()
                
                logger.error(f"Error handling {tool_name}: {e}", exc_info=True, extra_fields={
                    "tool_name": tool_name,
                    "operation": operation,
                    "object_type": obj_type,
                    "error_type": type(e).__name__
                })
                return {
                    "result": [
                        {"type": "text", "text": f"Error handling {tool_name}: {str(e)}"}
                    ],
                    "_isError": True
                }
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_list_resources_tool(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Handle the list_resources tool."""
        cleaned_args, context = extract_context_from_arguments(arguments)
        logger.debug(f"List resources tool context: {context}")
        
        if not self.resource_handlers:
            logger.error("Resource handlers not initialized")
            return {
                "result": [
                    {"type": "text", "text": "Error: Resource handlers not initialized"}
                ],
                "_isError": True
            }
        
        logger.info("Executing list_resources tool")
        try:
            result = await self.resource_handlers.handle_list_resources({})
            resources = result.get("resources", [])
            
            lines = []
            lines.append("Available OpenPages Resources")
            lines.append("=" * 80)
            lines.append("")
            
            for resource in resources:
                name = resource.get("name", "")
                uri = resource.get("uri", "")
                description = resource.get("description", "")
                
                lines.append(f"Name: {name}")
                lines.append(f"URI: {uri}")
                lines.append(f"Description: {description}")
                lines.append("")
            
            lines.append("=" * 80)
            lines.append(f"Total resources: {len(resources)}")
            lines.append("")
            lines.append("Use the get_resource tool with a URI to retrieve the full content of a resource.")
            
            summary_text = "\n".join(lines)
            
            return {
                "result": [
                    {"type": "text", "text": summary_text}
                ]
            }
        except Exception as e:
            logger.error(f"Error listing resources: {e}", exc_info=True)
            return {
                "result": [
                    {"type": "text", "text": f"Error listing resources: {str(e)}"}
                ],
                "_isError": True
            }
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_get_resource_tool(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Handle the get_resource tool."""
        cleaned_args, context = extract_context_from_arguments(arguments)
        logger.debug(f"Get resource tool context: {context}")
        
        if not self.resource_handlers:
            logger.error("Resource handlers not initialized")
            return {
                "result": [
                    {"type": "text", "text": "Error: Resource handlers not initialized"}
                ],
                "_isError": True
            }
        
        uri = cleaned_args.get("uri")
        if not uri:
            logger.error("Missing 'uri' parameter in get_resource tool")
            return {
                "result": [
                    {"type": "text", "text": "Error: Missing required parameter 'uri'"}
                ],
                "_isError": True
            }
        
        logger.info(f"Executing get_resource tool for URI: {uri}")
        try:
            result = await self.resource_handlers.handle_read_resource({"uri": uri})
            
            if "contents" in result and len(result["contents"]) > 0:
                content = result["contents"][0]
                text_content = content.get("text", "")
                
                return {
                    "result": [
                        {"type": "text", "text": text_content}
                    ]
                }
            else:
                logger.warning(f"No content found for URI: {uri}")
                return {
                    "result": [
                        {"type": "text", "text": f"No content found for URI: {uri}"}
                    ]
                }
        except ValueError as e:
            logger.error(f"Invalid URI or resource not found: {e}")
            return {
                "result": [
                    {"type": "text", "text": f"Error: {str(e)}"}
                ],
                "_isError": True
            }
        except Exception as e:
            logger.error(f"Error getting resource: {e}", exc_info=True)
            return {
                "result": [
                    {"type": "text", "text": f"Error getting resource: {str(e)}"}
                ],
                "_isError": True
            }
    
    @log_method_call(log_args=False, level=logging.DEBUG)
    async def handle_call_tool(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle call_tool request from the client
        
        Executes the requested tool with the provided arguments.
        Ensures dynamic schemas are loaded before execution to handle server restart scenarios.
        
        Args:
            params: Parameters from the call_tool request, including tool name and arguments
            
        Returns:
            Dict containing the tool execution result
        """
        name = params.get("name", "")
        arguments = params.get("arguments", {})
        
        if not name:
            logger.error("Tool name not provided in call_tool request")
            return {
                "result": [
                    {"type": "text", "text": "Error: Tool name not provided"}
                ],
                "_isError": True,
            }
        
        logger.info(f"Handling call_tool request for tool: {name}")
        logger.debug(
            "call_tool arguments",
            extra_fields={"tool": name, "argument_keys": sorted(arguments) if isinstance(arguments, dict) else []},
        )
        
        # Best-effort pre-dispatch identity seed
        try:
            from src.app.auth.token_utils import extract_user_id_from_token
            op_auth_header = arguments.get("op_auth_header")
            if op_auth_header:
                user_id = await extract_user_id_from_token(op_auth_header)
                if user_id:
                    set_request_context(user_id=user_id)
                    logger.debug("Pre-dispatch user ID seeded from op_auth_header token")
        except Exception as e:
            logger.warning(f"Failed to seed user identity for logging: {e}")
        
        # Ensure dynamic schemas are loaded before executing tool
        if self.mcp_server and not self.mcp_server.dynamic_schemas_loaded:
            logger.warning(f"Dynamic schemas not loaded before tool call '{name}', loading now...")
            try:
                schema_auth_override = None
                try:
                    _, ctx = extract_context_from_arguments(arguments)
                    auth_override, _ = await self._resolve_auth_and_user(ctx)
                    schema_auth_override = auth_override
                except Exception as auth_err:
                    logger.warning(f"Could not resolve auth for schema load: {auth_err}")

                await self.mcp_server.load_dynamic_schemas(auth_override=schema_auth_override)
                logger.info("Dynamic schemas loaded successfully before tool execution")
            except Exception as e:
                logger.error(f"Failed to load dynamic schemas before tool execution: {e}", exc_info=True)
                return {
                    "result": [
                        {"type": "text", "text": f"Error: Failed to initialize tool schemas. Please try again or contact support. Details: {str(e)}"}
                    ],
                    "_isError": True,
                }

        span_attrs: Dict[str, Any] = {}
        if is_tracing_enabled():
            span_attrs = {
                "tool.name": name,
                "tool.has_arguments": bool(arguments),
            }
        t_start = time.monotonic()
        async with start_async_span(f"mcp.tool_call.{name}", attributes=span_attrs) as span:
            try:
                special_tool_handlers = {
                    "echo": self.handle_echo_tool,
                    "get_context": self.handle_get_context_tool,
                    "list_skills": self.handle_list_skills,
                    "get_skill": self.handle_get_skill,
                    self.workflow_definitions_tool_name: self.handle_get_workflow_definitions,
                    self.workflow_instances_tool_name: self.handle_get_workflow_instances,
                    self.trigger_rules_tool_name: self.handle_trigger_rules_tool,
                    "trigger_rules": self.handle_trigger_rules_tool,
                    self.generic_delete_tool_name: self.handle_generic_delete_tool,
                    self.generic_associate_tool_name: self.handle_generic_associate_tool,
                    self.generic_dissociate_tool_name: self.handle_generic_dissociate_tool,
                    self.generic_upsert_tool_name: self.handle_generic_upsert_tool,
                    "execute_openpages_query": self.handle_openpages_query_tool,
                    "list_resources": self.handle_list_resources_tool,
                    "get_resource": self.handle_get_resource_tool,
                }
                
                if name in special_tool_handlers:
                    logger.debug(f"Routing to special tool handler: {name}")
                    result = await special_tool_handlers[name](arguments)
                else:
                    logger.debug(f"Routing to generic tool handler: {name}")
                    result = await self.handle_generic_tool(name, arguments)

                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_ok(span, duration_ms=duration_ms)
                return _flag_error_text(result)

            except (PassthroughAuthError, TokenValidationError) as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_error(span, e, duration_ms=duration_ms)
                logger.warning(f"Authentication failed for tool {name}: {e}", extra_fields={
                    "tool_name": name,
                    "error_type": type(e).__name__,
                })
                return {
                    "result": [
                        {"type": "text", "text": f"Authentication failed: {str(e)}"}
                    ],
                    "_isError": True,
                }
            except Exception as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_error(span, e, duration_ms=duration_ms)
                logger.error(f"Error calling tool {name}: {e}", exc_info=True, extra_fields={
                    "tool_name": name,
                    "error_type": type(e).__name__,
                    "has_arguments": bool(arguments)
                })
                return {
                    "result": [
                        {"type": "text", "text": f"Error calling tool {name}: {str(e)}"}
                    ],
                    "_isError": True,
                }


# Made with Bob
