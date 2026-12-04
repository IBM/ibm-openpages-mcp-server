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
Request Processor Module

This module handles JSON-RPC request processing for the MCP server.
It routes incoming JSON-RPC method calls to the appropriate handlers and
manages the request/response lifecycle.

The RequestProcessor class provides:
- JSON-RPC 2.0 protocol handling
- Method routing (initialize, list_tools, call_tool, shutdown)
- Error handling and response formatting
- Support for notifications (requests without IDs)
- Dynamic schema loading integration
- Tool execution delegation
- MCP resources/subscribe and resources/unsubscribe (explicit subscription model)
"""

import json
import logging
import time
from typing import Dict, Any, Tuple, Callable, Optional

from src.app.config.settings import settings
from src.app.mcp.client_info import remember_client_info
from src.app.observability.logger import get_logger, log_method_call
from src.app.observability.tracing import start_async_span, set_span_ok, set_span_error, is_tracing_enabled
from src.app.observability import metrics as metrics_module

logger = get_logger(__name__)

_LATEST_PROTOCOL_VERSION = "2025-03-26"
_SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26"}


class RequestProcessor:
    """
    Processes JSON-RPC requests for the MCP server
    
    This class handles the routing of JSON-RPC methods to appropriate handlers
    and manages the request/response lifecycle.
    """
    
    def __init__(
        self,
        server_version: str,
        tools: list,
        tool_handlers,
        resource_handlers=None,
        prompt_handlers=None,
        dynamic_schemas_loaded: bool = False,
        list_tools_callback: Optional[Callable] = None,
        subscribe_fn: Optional[Callable] = None,
        unsubscribe_fn: Optional[Callable] = None,
    ):
        """
        Initialize request processor

        Args:
            server_version: Version of the MCP server
            tools: List of available tools
            tool_handlers: ToolHandlers instance for executing tools
            resource_handlers: ResourceHandlers instance for managing resources
            prompt_handlers: PromptHandlers instance for managing prompts
            dynamic_schemas_loaded: Flag indicating if dynamic schemas are loaded
            list_tools_callback: Optional callback for list_tools to trigger schema loading
            subscribe_fn: Optional callable(session_id, uri) to register a resource
                subscription.  Injected from http_router.subscribe_session to avoid a
                circular import (http_router → mcp_server → request_processor would
                cycle back).  When None, subscribe requests succeed but are no-ops.
            unsubscribe_fn: Optional callable(session_id, uri) to remove a resource
                subscription.  Injected from http_router.unsubscribe_session.
                When None, unsubscribe requests succeed but are no-ops.
        """
        self.server_version = server_version
        self.tools = tools
        self.tool_handlers = tool_handlers
        self.resource_handlers = resource_handlers
        self.prompt_handlers = prompt_handlers
        self.dynamic_schemas_loaded = dynamic_schemas_loaded
        self.list_tools_callback = list_tools_callback
        # Subscription helpers injected at construction time (dependency injection).
        # Kept as plain callables so this module never imports http_router directly.
        self.subscribe_fn = subscribe_fn
        self.unsubscribe_fn = unsubscribe_fn
    
    def update_tools(self, tools: list):
        """
        Update the tools list
        
        Args:
            tools: New list of available tools with their schemas
        """
        self.tools = tools
    
    def set_dynamic_schemas_loaded(self, loaded: bool):
        """
        Update the dynamic schemas loaded flag
        
        Args:
            loaded: Boolean indicating whether dynamic schemas have been loaded
        """
        self.dynamic_schemas_loaded = loaded
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def handle_initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle initialize request from the client
        
        Args:
            params: Parameters from the initialize request
            
        Returns:
            Dict containing server information and capabilities
        """
        logger.info("Handling initialize request")
        logger.debug(f"Initialize params: {params}")

        # Record who is calling. In local/stdio mode this is the only place the
        # handshake is seen, and there is exactly one client per process, so it
        # also becomes the process-wide default. In remote mode the HTTP ingress
        # stores it per session instead — a shared default would let the most
        # recent client's identity leak into another client's audit records.
        is_local_mode = getattr(settings, "SERVER_MODE", "remote") == "local"
        remember_client_info(
            session_id=None,
            client_info=params.get("clientInfo"),
            set_default=is_local_mode,
        )

        # Capability flags must reflect what is actually wired, not a static True.
        # subscribe_fn / unsubscribe_fn are None in local/stdio mode and when
        # RabbitMQ is disabled (no notification pipeline to back the claim).
        _subscriptions_wired = bool(self.subscribe_fn and self.unsubscribe_fn)

        client_version = params.get("protocolVersion") if isinstance(params, dict) else None
        if client_version in _SUPPORTED_PROTOCOL_VERSIONS:
            negotiated_version = client_version
        else:
            negotiated_version = _LATEST_PROTOCOL_VERSION

        result = {
            "protocolVersion": negotiated_version,
            "serverInfo": {
                "name": "local-mcp-server",
                "version": self.server_version,
                "description": "A local MCP server for IBM OpenPages integration"
            },
            "capabilities": {
                "ping": {},
                "logging": {
                    "setLevel": True
                },
                "tools": {
                    "list": {
                        "enabled": True
                    },
                    "call": {
                        "enabled": True
                    },
                    "invoke": {
                        "enabled": True
                    }
                },
                "resources": {
                    "list": {
                        "enabled": True
                    },
                    "read": {
                        "enabled": True
                    },
                    "subscribe": _subscriptions_wired,
                    "listChanged": _subscriptions_wired
                },
                "prompts": {
                    "listChanged": False,  # Not implemented - prompts are static during session
                    "get": {
                        "enabled": True
                    },
                    "list": {
                        "enabled": True
                    }
                },
                "completion": {
                    "enabled": True
                }
            },
            "tools": self.tools
        }
        
        logger.debug("handle_initialize() completed successfully")
        return result
    
    async def handle_list_tools(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle list_tools request from the client
        
        Args:
            params: Parameters from the list_tools request
            
        Returns:
            Dict containing the list of tools
        """
        logger.info("Handling list_tools request")
        
        # If callback is provided, use it to trigger schema loading
        if self.list_tools_callback:
            logger.debug("Calling list_tools callback to load dynamic schemas")
            return await self.list_tools_callback(params)
        
        # Otherwise, return tools directly
        logger.info(f"Returning {len(self.tools)} tools in schema")
        return {
            "tools": self.tools
        }
    
    async def handle_subscribe(
        self, session_id: Optional[str], params: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Handle resources/subscribe request.

        Registers the requested URI as a subscription for the session so the
        server can push notifications/resources/updated when the schema changes.

        Per MCP spec 2025-03-26 the server MUST return an empty object {} on
        success.  If the URI is missing, blank, or not a valid OpenPages URI
        the server returns a JSON-RPC error instead.

        Args:
            session_id: The session that issued the request, or None for
                        SSE-transport clients that carry no session header.
            params: Must contain "uri" (str) — the bare resource URI to subscribe to.
                    The URI must start with "openpages://".

        Returns:
            Empty dict {} on success.
        """
        uri = params.get("uri", "").strip() if params else ""
        if not uri:
            return None, "resources/subscribe: 'uri' parameter is required"
        if not uri.startswith("openpages://"):
            return None, (
                f"resources/subscribe: 'uri' must start with 'openpages://' (got: {uri!r})"
            )
        if self.subscribe_fn:
            try:
                self.subscribe_fn(session_id, uri)
            except ValueError as exc:
                # subscribe_fn raises ValueError when the per-session cap is
                # exceeded — that is an invalid-params condition (-32602), not
                # an internal server error (-32603).
                return None, str(exc)
        logger.debug(f"resources/subscribe handled (session={session_id}, uri={uri})")
        return {}, None

    async def handle_unsubscribe(
        self, session_id: Optional[str], params: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Handle resources/unsubscribe request.

        Removes the URI from the session's subscription set.  No-op if the URI
        was not subscribed.  Per MCP spec 2025-03-26 returns empty object {}.

        Args:
            session_id: The session that issued the request, or None.
            params: Must contain "uri" (str) — the bare resource URI to unsubscribe from.
                    The URI must start with "openpages://".

        Returns:
            Empty dict {} on success.
        """
        uri = params.get("uri", "").strip() if params else ""
        if not uri:
            return None, "resources/unsubscribe: 'uri' parameter is required"
        if not uri.startswith("openpages://"):
            return None, (
                f"resources/unsubscribe: 'uri' must start with 'openpages://' (got: {uri!r})"
            )
        if self.unsubscribe_fn:
            self.unsubscribe_fn(session_id, uri)
        logger.debug(f"resources/unsubscribe handled (session={session_id}, uri={uri})")
        return {}, None

    async def handle_shutdown(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle shutdown request from the client
        
        Args:
            params: Parameters from the shutdown request
            
        Returns:
            Empty dict
        """
        logger.info("Handling shutdown request")
        return {}
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def process_request(
        self,
        request_data: Dict[str, Any],
        session_id: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], bool]:
        """
        Process a JSON-RPC request

        Handles different JSON-RPC methods and routes them to the appropriate handlers.

        Args:
            request_data: The JSON-RPC request data
            session_id: Optional session identifier forwarded from the HTTP layer.
                        Required for resources/subscribe and resources/unsubscribe to
                        scope the subscription to the correct session.  Defaults to
                        None so all existing callers remain backward-compatible.

        Returns:
            Tuple containing (response_data, should_exit)
        """
        method = request_data.get("method", "")
        params = request_data.get("params", {})
        request_id = request_data.get("id")
        
        if not method:
            logger.error("Missing method in JSON-RPC request", extra_fields={
                "request_id": request_id,
                "has_params": bool(params)
            })
            return {
                "jsonrpc": "2.0",
                "error": {
                    "code": -32600,
                    "message": "Invalid Request: missing method"
                },
                "id": request_id
            }, False
        
        logger.debug(f"Processing JSON-RPC request: {method} (ID: {request_id})")

        # Record MCP message metric (only when metrics are enabled)
        if metrics_module.is_metrics_enabled():
            metrics_module.mcp_messages_total.labels(
                message_type=method,
                direction="inbound"
            ).inc()

        # Build span attributes for this MCP request (only populated when tracing is on)
        span_attrs: Dict[str, Any] = {}
        if is_tracing_enabled():
            span_attrs = {
                "mcp.method": method,
                "mcp.request_id": str(request_id) if request_id is not None else "",
            }

        t_start = time.monotonic()
        async with start_async_span(f"mcp.request.{method}", attributes=span_attrs) as span:
            try:
                # Handle different methods
                if method == "initialize":
                    result = await self.handle_initialize(params)
                elif method == "ping":
                    result = {}
                elif method in ["list_tools", "tools/list"]:
                    result = await self.handle_list_tools(params)
                elif method in ["call_tool", "tools/call", "tools/invoke"]:
                    logger.debug("Calling tool API")
                    response = await self.tool_handlers.handle_call_tool(params)

                    # Extract _isError flag if present, default to False
                    is_error = False
                    if isinstance(response, dict):
                        is_error = bool(response.pop("_isError", False) or response.get("isError", False) or response.get("is_error", False))

                    if isinstance(response, dict) and "content" in response and isinstance(response["content"], list):
                        formatted_response = {
                            "content": response["content"],
                            "isError": is_error
                        }
                    elif isinstance(response, dict) and "result" in response and isinstance(response["result"], list):
                        formatted_response = {
                            "content": response["result"],
                            "isError": is_error
                        }
                    else:
                        formatted_response = {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(response) if isinstance(response, (dict, list)) else str(response)
                                }
                            ],
                            "isError": is_error
                        }
                    result = formatted_response
                    logger.debug("Tool API call completed")
                elif method in ["list_resources", "resources/list"]:
                    if not self.resource_handlers:
                        logger.error("Resources not enabled - resource_handlers not initialized")
                        return {
                            "jsonrpc": "2.0",
                            "error": {
                                "code": -32601,
                                "message": "Resources not enabled"
                            },
                            "id": request_id
                        }, False
                    logger.debug("Listing resources")
                    result = await self.resource_handlers.handle_list_resources(params)
                    logger.debug("List resources completed")
                elif method in ["resources/subscribe"]:
                    result, param_err = await self.handle_subscribe(session_id, params)
                    if param_err:
                        return {
                            "jsonrpc": "2.0",
                            "error": {"code": -32602, "message": param_err},
                            "id": request_id,
                        }, False
                elif method in ["resources/unsubscribe"]:
                    result, param_err = await self.handle_unsubscribe(session_id, params)
                    if param_err:
                        return {
                            "jsonrpc": "2.0",
                            "error": {"code": -32602, "message": param_err},
                            "id": request_id,
                        }, False
                elif method in ["read_resource", "resources/read"]:
                    if not self.resource_handlers:
                        logger.error("Resources not enabled - resource_handlers not initialized")
                        return {
                            "jsonrpc": "2.0",
                            "error": {
                                "code": -32601,
                                "message": "Resources not enabled"
                            },
                            "id": request_id
                        }, False
                    logger.debug("Reading resource")
                    result = await self.resource_handlers.handle_read_resource(params)
                    logger.debug("Read resource completed")
                elif method in ["list_prompts", "prompts/list"]:
                    if not self.prompt_handlers:
                        logger.error("Prompts not enabled - prompt_handlers not initialized")
                        return {
                            "jsonrpc": "2.0",
                            "error": {
                                "code": -32601,
                                "message": "Prompts not enabled"
                            },
                            "id": request_id
                        }, False
                    logger.debug("Listing prompts")
                    result = await self.prompt_handlers.handle_list_prompts(params)
                    logger.debug("List prompts completed")
                elif method in ["get_prompt", "prompts/get"]:
                    if not self.prompt_handlers:
                        logger.error("Prompts not enabled - prompt_handlers not initialized")
                        return {
                            "jsonrpc": "2.0",
                            "error": {
                                "code": -32601,
                                "message": "Prompts not enabled"
                            },
                            "id": request_id
                        }, False
                    logger.debug("Getting prompt")
                    result = await self.prompt_handlers.handle_get_prompt(params)
                    logger.debug("Get prompt completed")
                elif method == "shutdown":
                    result = await self.handle_shutdown(params)
                    duration_ms = (time.monotonic() - t_start) * 1000
                    set_span_ok(span, duration_ms=duration_ms)
                    response = {
                        "jsonrpc": "2.0",
                        "result": result,
                        "id": request_id
                    }
                    return response, True
                else:
                    # Check if this is a notification (no id)
                    if request_id is None:
                        # Notifications should not receive a response per JSON-RPC 2.0 spec
                        logger.warning(f"Unsupported method (notification, no response): {method}")
                        return None, False
                    
                    # Method not supported (regular request)
                    logger.warning(f"Unsupported method: {method}")
                    return {
                        "jsonrpc": "2.0",
                        "error": {
                            "code": -32601,
                            "message": f"Method not found: {method}"
                        },
                        "id": request_id
                    }, False
                
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_ok(span, duration_ms=duration_ms)

                # Send the response
                return {
                    "jsonrpc": "2.0",
                    "result": result,
                    "id": request_id
                }, False
                
            except Exception as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                set_span_error(span, e, duration_ms=duration_ms)
                logger.error(f"Error processing request: {e}", exc_info=True)
                return {
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32603,
                        "message": f"Internal error: {str(e)}"
                    },
                    "id": request_id
                }, False
    
    async def run_streamable_http(
        self,
        request_data: Dict[str, Any],
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Process an HTTP request for remote mode

        This method wraps process_request to provide compatibility with the HTTP API router.

        Args:
            request_data: The JSON-RPC request data
            session_id: Optional session identifier forwarded from the HTTP layer so
                        subscribe/unsubscribe can address the correct session.
                        Defaults to None; all existing callers remain compatible.

        Returns:
            The JSON-RPC response data
        """
        response, _ = await self.process_request(request_data, session_id=session_id)
        return response

# Made with Bob