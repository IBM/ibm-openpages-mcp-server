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
AI Auditing Module

Builds the ``ai_context`` object that OpenPages write endpoints accept so that
changes made by an AI agent or model are recorded in ``AI_AUDIT_ACTIVITY`` and
surfaced with an AI indicator in the Audit Activity tab.

Backlog: #61918 (MCP tools) under epic #51207, depends on #61914 (REST params).

The REST contract (``AiContextType`` in the OpenPages GRC REST model) is a
nested body object on create/update payloads::

    {
      "name": "Risk-001",
      "type_definition_id": "6",
      "ai_context": {
        "ai_source_type":   "AGENT",
        "ai_source_name":   "risk-assessment-agent",
        "ai_version":       "2.0.1",
        "update_rationale": "Risk score updated based on latest control assessment."
      }
    }

Two platform behaviours drive the design of this module:

1. **All four fields or none.** ``AIAuditManager.createAiAuditActivity`` validates
   every field as non-blank, and it runs *after* the resource has been written
   inside the same transaction. A partial ``ai_context`` therefore does not
   simply skip the audit row -- it rolls back the caller's object write. So we
   validate all-or-nothing here and raise :class:`AiAuditValidationError` before
   any REST call is made.

2. **One audit row per object write.** The row is keyed on
   ``(RESOURCE_ID, RESOURCE_VER_ID)``, not on individual fields, so a single
   rationale describes the whole create/update.

Where the four values come from (see DESIGN-ai-auditing-mcp-tools.md §4): only
``update_rationale`` is genuinely known to the model, so it is the only value we
ask the caller for on every write, and the write tool schemas mark it required.
The AI's own identity comes from the MCP ``initialize`` handshake's
``clientInfo``, because a model cannot reliably state its own name and version --
and those are exactly the values an auditor relies on.

There is deliberately no server-side fallback for that identity. A client that
sends no ``clientInfo`` has a configuration bug, and stamping every write with a
shared deployment-level name would put an identity in the audit trail that names
nothing in particular. The error says what to fix instead.
"""

import re
from typing import Any, Dict, Optional, Set, Tuple, TypedDict

from src.app.observability.logger import get_logger

logger = get_logger(__name__)

# Canonical registry: every AI auditing argument with its JSON-schema description.
# This is the single source of truth -- AI_AUDIT_ARGUMENTS and
# build_ai_audit_schema() are both derived from it, so they cannot silently
# diverge when an argument is added.
_AI_AUDIT_ARGUMENT_DESCRIPTIONS: Dict[str, str] = {
    "update_rationale": (
        "Audit trail only -- do NOT use this for the object's description or content. "
        "One or two plain sentences explaining why you are making this specific write "
        "(e.g. 'Risk score raised to High because the latest control test failed'). "
        "It is recorded in the OpenPages AI audit log and shown to compliance auditors; "
        "it never appears on the object itself. Send it on every write you make on a "
        "user's behalf -- without it the change is not marked as AI-made."
    ),
    "ai_source_type": "Optional override: category of the AI making the change, 'AGENT' or 'MODEL'.",
    "ai_source_name": "Optional override: name of the AI agent or model making the change.",
    "ai_version": "Optional override: version of the AI agent or model making the change.",
}

# Derived from the registry -- adding an argument above automatically makes it
# extracted from tool arguments and advertised in the tool schema.
AI_AUDIT_ARGUMENTS: Set[str] = set(_AI_AUDIT_ARGUMENT_DESCRIPTIONS.keys())

# Constraints mirrored from the OpenPages REST contract (AiContextType @Schema
# annotations). Enforced here so an invalid value fails fast with a clear message
# instead of rolling back the caller's object write inside OpenPages.
VALID_AI_SOURCE_TYPES: frozenset = frozenset({"AGENT", "MODEL"})
# The only source type the MCP server can infer on its own: something connected
# over MCP and called a write tool is an agent. A tool call may override it --
# the risk-assessment write-backs pass "MODEL", because a field value produced
# straight out of an LLM is a model change, not an agent one.
DEFAULT_AI_SOURCE_TYPE = "AGENT"
AI_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_.\-]+$")
MAX_AI_SOURCE_NAME_LENGTH = 256
MAX_AI_VERSION_LENGTH = 128
# REST declares update_rationale as max 4096 even though the column is an 8 KB
# CLOB. We honour the tighter REST bound so the request never bounces at the
# JSON-schema layer.
MAX_UPDATE_RATIONALE_LENGTH = 4096

_TRUNCATION_MARKER = "..."


class AiContext(TypedDict):
    """
    The ``ai_context`` body object exactly as the OpenPages REST API accepts it.

    Named so the four-field contract is stated once and checked by the type
    checker, rather than travelling through every write path as a bare dict.
    """

    ai_source_type: str
    ai_source_name: str
    ai_version: str
    update_rationale: str


class AiAuditValidationError(ValueError):
    """
    Raised when AI auditing information is present but unusable.

    Callers must let this surface as a tool error rather than dropping the
    ``ai_context`` and writing anyway: sending a partial context to OpenPages
    would roll back the object write, and sending none would silently lose the
    audit record the caller asked for.
    """


def build_ai_audit_schema() -> Dict[str, Any]:
    """
    Build JSON schema properties for the AI auditing arguments.

    Injected into the inputSchema of write tools that reach a REST endpoint
    supporting ``ai_context`` -- the upsert tools, ``delete_object`` and
    ``create_object_with_risks``. Deliberately *not* added to the
    associate/dissociate tools: those endpoints are excluded from AI auditing on
    the OpenPages side (backlog #61914), and advertising a parameter that is
    silently dropped is worse than not advertising it at all.

    Returns:
        Dictionary of JSON-schema properties for the AI auditing arguments
    """
    return {
        arg: {"type": "string", "description": desc}
        for arg, desc in _AI_AUDIT_ARGUMENT_DESCRIPTIONS.items()
    }


def extract_ai_audit_from_arguments(
    arguments: Dict[str, Any]
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Separate AI auditing arguments from regular tool arguments.

    Mirrors :func:`src.app.mcp.context.extract_context_from_arguments` so the two
    compose cleanly on the same argument dictionary.

    This separation is load-bearing, not cosmetic: the upsert tools map every
    unrecognised argument onto an OpenPages field, so an ``update_rationale``
    left in the argument dict would be looked up as a field name on the object
    type and fail.

    Args:
        arguments: Tool arguments dictionary

    Returns:
        Tuple of (cleaned_arguments, ai_audit_arguments)
    """
    ai_audit_args: Dict[str, Any] = {}
    cleaned_arguments: Dict[str, Any] = {}

    for key, value in arguments.items():
        if key in AI_AUDIT_ARGUMENTS:
            ai_audit_args[key] = value
        else:
            cleaned_arguments[key] = value

    if ai_audit_args:
        logger.debug(f"Extracted AI auditing arguments: {sorted(ai_audit_args.keys())}")

    return cleaned_arguments, ai_audit_args


def build_ai_context(
    ai_audit_args: Optional[Dict[str, Any]] = None,
    client_info: Optional[Dict[str, Any]] = None,
) -> Optional[AiContext]:
    """
    Resolve the four AI provenance values into an ``ai_context`` payload object.

    Resolution order per field:

    * ``ai_source_type``   -- explicit argument, then ``DEFAULT_AI_SOURCE_TYPE``
    * ``ai_source_name``   -- explicit argument, then ``clientInfo.name``
    * ``ai_version``       -- explicit argument, then ``clientInfo.version``
    * ``update_rationale`` -- explicit argument only; nothing else can know it

    Explicitly supplied identifiers are validated strictly, because an invalid
    value is a caller mistake the caller can fix and a silent rewrite would put
    a name in the audit trail that the caller never chose. Values derived from
    ``clientInfo`` are sanitised instead: a client legitimately named "IBM Bob"
    must not make every audited write fail.

    Args:
        ai_audit_args: AI auditing arguments as extracted from the tool call
        client_info: ``clientInfo`` from the MCP ``initialize`` handshake

    Returns:
        The ``ai_context`` dictionary to place in the REST payload, or ``None``
        when no rationale was supplied.

    Raises:
        AiAuditValidationError: if auditing information is present but cannot be
            resolved into a complete, valid context
    """
    ai_audit_args = ai_audit_args or {}

    rationale = _coerce_str(ai_audit_args.get("update_rationale"))
    if not rationale:
        # No rationale means no auditable statement of intent, so the write goes
        # through unaudited. The place the model is told to send one is the tool
        # schema, where 'update_rationale' is marked required -- not a runtime
        # rejection of an otherwise valid business write.
        if any(_coerce_str(ai_audit_args.get(arg)) for arg in AI_AUDIT_ARGUMENTS):
            logger.warning(
                "AI auditing identity supplied without 'update_rationale'; "
                "no AI audit record will be created for this write",
                extra_fields={
                    "operation": "build_ai_context",
                    "supplied_arguments": sorted(
                        arg
                        for arg in AI_AUDIT_ARGUMENTS
                        if _coerce_str(ai_audit_args.get(arg))
                    ),
                },
            )
        return None

    if len(rationale) > MAX_UPDATE_RATIONALE_LENGTH:
        logger.warning(
            "update_rationale exceeds the OpenPages REST limit, truncating",
            extra_fields={
                "operation": "build_ai_context",
                "original_length": len(rationale),
                "truncated_to": MAX_UPDATE_RATIONALE_LENGTH,
            },
        )
        keep = MAX_UPDATE_RATIONALE_LENGTH - len(_TRUNCATION_MARKER)
        rationale = rationale[:keep] + _TRUNCATION_MARKER

    client_info = client_info or {}

    source_type = _resolve_source_type(ai_audit_args)
    source_name = _resolve_identifier(
        field="ai_source_name",
        explicit=ai_audit_args.get("ai_source_name"),
        derived=client_info.get("name"),
        max_length=MAX_AI_SOURCE_NAME_LENGTH,
    )
    version = _resolve_identifier(
        field="ai_version",
        explicit=ai_audit_args.get("ai_version"),
        derived=client_info.get("version"),
        max_length=MAX_AI_VERSION_LENGTH,
    )

    return {
        "ai_source_type": source_type,
        "ai_source_name": source_name,
        "ai_version": version,
        "update_rationale": rationale,
    }


def describe_ai_context(ai_context: Optional[AiContext]) -> str:
    """
    Render an ``ai_context`` for logging without its rationale.

    The rationale can quote customer risk and control data, so it never reaches
    INFO-level logs; only the AI's identity does.

    Args:
        ai_context: Resolved AI context, or None

    Returns:
        Short log-safe description
    """
    if not ai_context:
        return "none"
    return (
        f"{ai_context['ai_source_type']}:{ai_context['ai_source_name']}"
        f"@{ai_context['ai_version']} "
        f"(rationale: {len(ai_context['update_rationale'])} chars)"
    )


def _coerce_str(value: Any) -> str:
    """Normalise a possibly-missing argument to a stripped string."""
    if value is None:
        return ""
    return str(value).strip()


def _resolve_source_type(ai_audit_args: Dict[str, Any]) -> str:
    """
    Resolve and validate ``ai_source_type``.

    Case is normalised because 'agent' from a model is the same intent as
    'AGENT'; anything outside the allowed set is rejected rather than guessed.
    """
    explicit = _coerce_str(ai_audit_args.get("ai_source_type"))
    source_type = (explicit or DEFAULT_AI_SOURCE_TYPE).upper()

    if source_type not in VALID_AI_SOURCE_TYPES:
        raise AiAuditValidationError(
            f"Invalid ai_source_type '{source_type}'. "
            f"Expected one of: {', '.join(sorted(VALID_AI_SOURCE_TYPES))}."
        )
    return source_type


def _resolve_identifier(
    field: str,
    explicit: Any,
    derived: Any,
    max_length: int,
) -> str:
    """
    Resolve one AI identifier, validating the explicit value and sanitising the
    value derived from the handshake.

    Args:
        field: Argument name, used in error messages
        explicit: Value supplied on the tool call, if any
        derived: Corresponding value from the MCP ``clientInfo`` handshake
        max_length: REST length bound for this field

    Returns:
        A value satisfying the REST identifier pattern and length bound

    Raises:
        AiAuditValidationError: if the explicit value is invalid, or if nothing
            resolves to a usable value
    """
    explicit = _coerce_str(explicit)
    if explicit:
        if not AI_IDENTIFIER_PATTERN.match(explicit):
            raise AiAuditValidationError(
                f"Invalid {field} '{explicit}'. Use only letters, digits, "
                f"underscore, dot and hyphen."
            )
        if len(explicit) > max_length:
            raise AiAuditValidationError(
                f"{field} is {len(explicit)} characters, which exceeds the "
                f"OpenPages limit of {max_length}."
            )
        return explicit

    sanitised = _sanitise_identifier(_coerce_str(derived), max_length)
    if sanitised:
        return sanitised

    raise AiAuditValidationError(
        f"AI auditing could not determine '{field}'. OpenPages rejects a partial "
        f"AI context and would roll back this write. Send clientInfo on the MCP "
        f"initialize handshake, or pass '{field}' on the tool call."
    )


def _sanitise_identifier(value: str, max_length: int) -> str:
    """
    Coerce a server-derived value into the REST identifier pattern.

    MCP clients name themselves freely ("IBM Bob", "Risk Advisor Agent"), so runs
    of disallowed characters collapse to a single hyphen rather than failing the
    write.

    Args:
        value: Raw value from the clientInfo handshake
        max_length: REST length bound for the target field

    Returns:
        A pattern-safe identifier, or "" if nothing usable remains
    """
    if not value:
        return ""
    sanitised = re.sub(r"[^A-Za-z0-9_.\-]+", "-", value).strip("-")
    if not sanitised:
        return ""
    if len(sanitised) > max_length:
        sanitised = sanitised[:max_length].rstrip("-")
    return sanitised
