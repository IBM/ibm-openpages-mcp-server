# (C) Copyright IBM Corp. 2025.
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
Context Variables Module

This module handles context variables for MCP tools in the OpenPages MCP Server.
Context variables provide additional information about the user, environment, and
current view/object being worked with.

Supported context variables:
- op_username: OpenPages username
- op_user_profile_id: User profile ID
- op_user_locale: User locale (e.g., "en_US")
- op_user_profile_name: User profile name
- op_base_url: OpenPages base URL
- op_view_type: Current view type (e.g., "task", "list")
- op_view_name: Current view name
- op_object_type_name: Current object type name
- op_object_id: Current object ID
- op_object_name: Current object name
- op_workflow_stage: Current workflow stage
- op_errors: Errors from the current OpenPages UI context
"""

import json
import logging
from typing import Dict, Any, List, Optional, Set, Union

logger = logging.getLogger(__name__)

# Limits applied to client-supplied values before they reach logs.
_MAX_LOGGED_ITEMS = 5
_MAX_LOGGED_ITEM_LENGTH = 64

# Canonical registry: every context variable with its JSON-schema description.
# This is the single source of truth — ALLOWED_CONTEXT_VARIABLES and
# build_full_context_schema() are both derived from it, so they can never
# silently diverge when a new variable is added.
_CONTEXT_VARIABLE_DESCRIPTIONS: Dict[str, str] = {
    "op_username":          "OpenPages username of the current user",
    "op_user_profile_id":   "User profile ID of the current user",
    "op_user_locale":       "User locale (e.g., 'en_US', 'fr_FR')",
    "op_user_profile_name": "User profile name of the current user",
    "op_base_url":          "OpenPages base URL",
    "op_view_type":         "Current view type (e.g., 'task', 'list', 'report')",
    "op_view_name":         "Current view name",
    "op_object_type_name":  "Current object type name (e.g., 'ObjectTypeA', 'ObjectTypeB')",
    "op_object_id":         "Current object ID",
    "op_object_name":       "Current object name",
    "op_workflow_stage":    "Current workflow stage",
    "op_auth_header":       "Authentication header for API requests",
    "op_auth_ticket":       "Opaque single-use embedded-chat authentication ticket, redeemed server-side for a user-scoped token",
    "op_errors":            "Errors from the current OpenPages UI context: an array of alert objects (or a JSON-encoded string of that array)",
}

# op_errors is the only non-string context variable: the widget may send either
# a real array of alert objects or a JSON-encoded string of that array.
_OP_ERRORS_SCHEMA_TYPE: Dict[str, Any] = {
    "anyOf": [
        {"type": "string"},
        {"type": "array", "items": {"type": "object"}},
    ]
}

# Derived from the registry — adding a var to the dict above automatically
# makes it accepted by ContextVariables and included in build_full_context_schema().
ALLOWED_CONTEXT_VARIABLES: Set[str] = set(_CONTEXT_VARIABLE_DESCRIPTIONS.keys())

# Single definition of the auth-credential boundary.
# Used by ContextVariables._get_sanitized_data() (log masking) and
# handle_get_context_tool (response stripping) so both stay in sync when a
# new auth type is introduced.
AUTH_CONTEXT_VARIABLES: frozenset = frozenset({"op_auth_header", "op_auth_ticket"})

# Identity a client may send; OAuth sessions drop these and use the login instead.
CLIENT_IDENTITY_VARIABLES: frozenset = AUTH_CONTEXT_VARIABLES | frozenset(
    {"op_username", "op_user_profile_id", "op_user_profile_name", "op_base_url"}
)


class ContextVariables:
    """
    Container for context variables with validation
    
    This class provides a type-safe way to work with context variables,
    ensuring only allowed variables are accepted and providing convenient
    access methods.
    """
    
    def __init__(self, context_data: Optional[Dict[str, Any]] = None):
        """
        Initialize context variables
        
        Args:
            context_data: Dictionary of context variable names to values
        """
        self._data: Dict[str, Any] = {}
        
        if context_data:
            self._validate_and_set(context_data)
    
    def _validate_and_set(self, context_data: Dict[str, Any]) -> None:
        """
        Validate and set context variables
        
        Args:
            context_data: Dictionary of context variable names to values
        """
        for key, value in context_data.items():
            if key in ALLOWED_CONTEXT_VARIABLES:
                self._data[key] = value
            else:
                logger.warning(f"Ignoring invalid context variable: {key}")
    
    def get(self, key: str, default: Any = None) -> Any:
        """
        Get a context variable value
        
        Args:
            key: Context variable name
            default: Default value if key not found
            
        Returns:
            Context variable value or default
        """
        return self._data.get(key, default)
    
    def set(self, key: str, value: Any) -> None:
        """
        Set a context variable value
        
        Args:
            key: Context variable name
            value: Context variable value
            
        Raises:
            ValueError: If key is not an allowed context variable
        """
        if key not in ALLOWED_CONTEXT_VARIABLES:
            raise ValueError(f"Invalid context variable: {key}. Allowed variables: {', '.join(sorted(ALLOWED_CONTEXT_VARIABLES))}")
        self._data[key] = value
    
    def to_dict(self) -> Dict[str, Any]:
        """
        Convert context variables to dictionary
        
        Returns:
            Dictionary of context variable names to values
        """
        return self._data.copy()
    
    def __repr__(self) -> str:
        """String representation of context variables with sensitive data obfuscated"""
        sanitized_data = self._get_sanitized_data()
        return f"ContextVariables({sanitized_data})"
    
    def _get_sanitized_data(self) -> Dict[str, Any]:
        """
        Get sanitized copy of context data with sensitive values obfuscated
        
        Returns:
            Dictionary with op_auth_header obfuscated
        """
        sanitized = self._data.copy()
        # Mask all sensitive auth artifacts: show None if value is None, else *******
        for sensitive_key in AUTH_CONTEXT_VARIABLES:
            if sensitive_key in sanitized:
                value = sanitized[sensitive_key]
                sanitized[sensitive_key] = None if value is None else "*******"
        return sanitized
    
    @property
    def op_username(self) -> Optional[str]:
        """Get OpenPages username"""
        return self._data.get("op_username")
    
    @property
    def op_user_profile_id(self) -> Optional[str]:
        """Get user profile ID"""
        return self._data.get("op_user_profile_id")
    
    @property
    def op_user_locale(self) -> Optional[str]:
        """Get user locale"""
        return self._data.get("op_user_locale")
    
    @property
    def op_user_profile_name(self) -> Optional[str]:
        """Get user profile name"""
        return self._data.get("op_user_profile_name")
    
    @property
    def op_base_url(self) -> Optional[str]:
        """Get OpenPages base URL"""
        return self._data.get("op_base_url")
    
    @property
    def op_view_type(self) -> Optional[str]:
        """Get current view type"""
        return self._data.get("op_view_type")
    
    @property
    def op_view_name(self) -> Optional[str]:
        """Get current view name"""
        return self._data.get("op_view_name")
    
    @property
    def op_object_type_name(self) -> Optional[str]:
        """Get current object type name"""
        return self._data.get("op_object_type_name")
    
    @property
    def op_object_id(self) -> Optional[str]:
        """Get current object ID"""
        return self._data.get("op_object_id")
    
    @property
    def op_object_name(self) -> Optional[str]:
        """Get current object name"""
        return self._data.get("op_object_name")
    
    @property
    def op_workflow_stage(self) -> Optional[str]:
        """Get current workflow stage"""
        return self._data.get("op_workflow_stage")
    
    @property
    def op_auth_header(self) -> Optional[str]:
        """Get authentication header"""
        return self._data.get("op_auth_header")

    @property
    def has_op_auth_header(self) -> bool:
        """Check if op_auth_header key was present in the original arguments."""
        return "op_auth_header" in self._data

    @property
    def op_auth_ticket(self) -> Optional[str]:
        """Get the opaque embedded-chat auth ticket (type 4)."""
        return self._data.get("op_auth_ticket")

    @property
    def has_op_auth_ticket(self) -> bool:
        """Check if op_auth_ticket key was present in the original arguments."""
        return "op_auth_ticket" in self._data

    @property
    def op_errors(self) -> Optional[Union[str, List[Dict[str, Any]]]]:
        """Get errors from the current OpenPages UI context (JSON string or list of alert dicts)"""
        return self._data.get("op_errors")


def parse_op_errors(raw: Any) -> Optional[List[Any]]:
    """
    Normalise the op_errors context value into a list of alert objects.

    Args:
        raw: A list, a JSON-encoded string of a list, or None/empty.

    Returns:
        The list of alerts (which may be empty, e.g. for ``"[]"``), or None when
        ``raw`` is empty/absent or malformed (not a list, not a JSON list).
        Callers distinguish "absent" from "malformed" by checking ``raw`` for
        truthiness first, and treat an empty list as "no errors".
    """
    if not raw:
        return None
    parsed = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None

    return parsed if isinstance(parsed, list) else None


def _bounded_strings(values: List[Any]) -> List[str]:
    """Cap list length and cast/truncate items so client input cannot bloat logs."""
    return [str(v)[:_MAX_LOGGED_ITEM_LENGTH] for v in values[:_MAX_LOGGED_ITEMS]]


def summarize_op_errors(errors: List[Any]) -> Dict[str, Any]:
    """
    Build a bounded, log-safe summary of parsed op_errors alerts.

    Only ``type``, ``code`` and ``httpStatusCode`` are summarized; ``title``, ``message``
    and ``httpStatusText`` are not included. Each list is capped to the first
    ``_MAX_LOGGED_ITEMS`` items and each item is cast to ``str`` and truncated to
    ``_MAX_LOGGED_ITEM_LENGTH`` characters.
    """
    alerts = [e for e in errors if isinstance(e, dict)]
    fields = {
        "error_codes": [e.get("code") for e in alerts],
        "http_status_codes": [e.get("httpStatusCode") for e in alerts],
        "alert_types": [e.get("type") for e in alerts],
    }

    summary: Dict[str, Any] = {"op_errors_count": len(errors)}

    for key, values in fields.items():
        present = [v for v in values if v is not None and v != ""]
        if present:
            summary[key] = _bounded_strings(present)

    return summary


def extract_context_from_arguments(arguments: Dict[str, Any]) -> tuple[Dict[str, Any], ContextVariables]:
    """
    Extract context variables from tool arguments
    
    This function separates context variables from regular tool arguments,
    returning both the cleaned arguments and the context variables.
    
    Args:
        arguments: Tool arguments dictionary
        
    Returns:
        Tuple of (cleaned_arguments, context_variables)
    """
    context_data = {}
    cleaned_arguments = {}
    
    for key, value in arguments.items():
        if key in ALLOWED_CONTEXT_VARIABLES:
            context_data[key] = value
        else:
            cleaned_arguments[key] = value
    
    context = ContextVariables(context_data)
    
    if context_data:
        logger.debug(f"Extracted context variables: {list(context_data.keys())}")
    
    return cleaned_arguments, context


def build_context_schema() -> Dict[str, Any]:
    """
    Build JSON schema for auth-only context variables.

    These two properties are included on every tool's inputSchema so that
    authentication credentials are always forwarded by the WxO widget on
    every tools/call request.  All other context variables (user identity,
    view state, object info) are declared only on the dedicated get_context
    tool via build_full_context_schema() to avoid repeating ~232 tokens of
    schema on every tool in the list.

    Returns:
        Dictionary containing the JSON schema properties for auth context variables
    """
    return {
        "op_auth_header": {
            "type": "string",
            "description": "Authentication header for API requests"
        },
        "op_auth_ticket": {
            "type": "string",
            "description": "Opaque single-use embedded-chat authentication ticket, redeemed server-side for a user-scoped token"
        }
    }


def build_full_context_schema() -> Dict[str, Any]:
    """
    Build JSON schema for all context variables.

    Used exclusively by the get_context tool so the agent can retrieve the
    full OpenPages UI context (user identity, view state, current object,
    workflow stage) on demand.  Keeping this off all other tool schemas
    saves ~232 tokens per tool on every tools/list response.

    Derived at runtime from _CONTEXT_VARIABLE_DESCRIPTIONS so it stays in
    sync with ALLOWED_CONTEXT_VARIABLES automatically — adding a new variable
    to the registry is the only change required.

    Returns:
        Dictionary containing the JSON schema properties for all context variables
    """
    return {
        # Override op_errors with its _OP_ERRORS_SCHEMA_TYPE
        var: {
            **(_OP_ERRORS_SCHEMA_TYPE if var == "op_errors" else {"type": "string"}),
            "description": desc,
        }
        for var, desc in _CONTEXT_VARIABLE_DESCRIPTIONS.items()
    }


# Made with Bob
