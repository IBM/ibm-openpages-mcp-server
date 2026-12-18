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
Workflow Tools for OpenPages MCP Server

Provides two tools that cover the complete v2 workflow REST API surface:
  - get_workflow_definitions:  list all definitions or fetch one by ID
  - get_workflow_instances:    search active instances or fetch one by ID;
                               single-instance fetches support show_available_transitions,
                               show_history, and show_events enrichment in one call

Payload reduction strategy
---------------------------
Raw OpenPages workflow API responses can be large on complex workflows — deeply
nested action expression trees (field_setters, value objects, target_objects)
are the dominant contributor, not structural fields.  Three techniques reduce
payload size while keeping every structurally meaningful field intact:

  1. Null/empty stripping  (_strip_nulls)
     Recursively removes None values, empty lists, and empty dicts.
     Safe everywhere: absent keys and null keys carry identical meaning.

  2. Minified JSON serialisation (_emit)
     Uses separators=(',',':') — no whitespace.  Same technique used by
     compact schema mode in resource_handlers.py.

  3. Progressive disclosure via activity_detail enum (get_workflow_definitions only)
     Controls how much action detail is included when include_activities=True.
     Three levels — each maps to a distinct agent use case:

       activity_detail   What is included                          Typical size
       ───────────────   ──────────────────────────────────────    ────────────
       "structure"       Stage names+labels, types, access_type,   small
       (default)         transition names+labels, targets,
                         has_condition, comment_requirement,
                         is_default, is_automatic, eval_expr.
                         Actions reduced to type name only.
                         pre_actions/post_actions omitted.

       "actions"         Everything in structure PLUS:             medium
                         field names touched by each action
                         (fields[], target_type), pre_actions
                         and post_actions with field names.
                         Validate actions include validation_condition
                         and validation_error_message.

       "full"            Complete raw response — full              large
                         field_setter value expression trees,
                         notify/bulk/text_override transition
                         flags, all pre/post action detail.

     NOTE: activity.name and activity.label are ALWAYS kept at every level.
     They are NOT duplicates — name is the system identifier used in
     transition.target references and eval_expr; label is the localised
     UI display string and CAN differ from name (e.g. two end-node
     activities may share label='End' while having distinct name values).

  Definition listing mode (include_activities=False, no id):
     Each definition is slimmed to identity fields only (id, name, label,
     state, version, object_type) — matches the "lightweight listing"
     contract documented in the workflow guide.  activity_detail is ignored
     in this mode.

  get_workflow_instances: null-strip + minify only.
     Instance responses are dominated by paging/field data, not action trees.
     The existing show_history / show_events / show_available_transitions
     flags already provide progressive disclosure for instance enrichment.
"""

import json
import logging
from typing import Any, Dict, List, Optional

from mcp.types import TextContent  # type: ignore

from src.app.core.openpages_client import OpenPagesClient
from src.app.tools.base_tool import BaseTool
from src.app.observability.logger import get_logger, log_method_call

logger = get_logger(__name__)

# Fields kept per definition in lightweight listing mode.
_DEF_LIST_FIELDS = frozenset({"id", "name", "label", "state", "version", "object_type"})

# Transition execution/UI flags — only included at activity_detail="full".
_TRANSITION_FLAG_KEYS = frozenset({
    "run_in_background", "notify_assignees", "notify_subscribers",
    "bulk_enabled", "text_override_enabled", "text_override",
})

# Valid activity_detail values.
_DETAIL_STRUCTURE = "structure"
_DETAIL_ACTIONS   = "actions"
_DETAIL_FULL      = "full"
_DETAIL_VALUES    = frozenset({_DETAIL_STRUCTURE, _DETAIL_ACTIONS, _DETAIL_FULL})


# ──────────────────────────────────────────────────────────────────────────────
# Projection helpers (pure functions, no class state)
# ──────────────────────────────────────────────────────────────────────────────

def _strip_nulls(obj: Any) -> Any:
    """
    Recursively remove None values, empty lists, and empty dicts.
    Preserves boolean False and numeric zero — those are semantically meaningful.
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            cleaned = _strip_nulls(v)
            if isinstance(cleaned, (bool, int, float)):
                out[k] = cleaned
            elif cleaned:
                out[k] = cleaned
        return out
    if isinstance(obj, list):
        return [_strip_nulls(item) for item in obj if item is not None]
    return obj


def _project_action(action: Dict[str, Any], detail: str) -> Dict[str, Any]:
    """
    Project a single action dict according to activity_detail level.

    full      → full fidelity (field_setters + value trees); caller null-strips
    actions   → field names + target_type only; value expressions dropped
    structure → action type name only
    """
    action_type = action.get("type", "")

    if detail == _DETAIL_FULL:
        return action  # caller null-strips later

    if detail == _DETAIL_ACTIONS:
        out: Dict[str, Any] = {"type": action_type}
        if action_type == "validate":
            # Required to explain why a workflow transition is blocked.
            if action.get("validation_condition") is not None:
                out["validation_condition"] = action["validation_condition"]
            if action.get("validation_error_message") is not None:
                out["validation_error_message"] = action["validation_error_message"]
        elif action_type in ("set_fields", "create_objects"):
            fs = action.get("field_setters", [])
            fields = [
                s.get("field", {}).get("field")
                for s in fs
                if s.get("field", {}).get("field")
            ]
            if fields:
                out["fields"] = fields
            target_type = (
                action.get("create_object_type")
                or action.get("target_objects", {}).get("object_type")
            )
            if target_type:
                out["target_type"] = target_type
        elif action_type == "set_process_status":
            if action.get("process_status"):
                out["process_status"] = action["process_status"]
        elif action_type == "set_assignees":
            items = action.get("assignees", {}).get("items", [])
            from_fields = [i.get("field") for i in items if i.get("field")]
            if from_fields:
                out["from_fields"] = from_fields
        elif action_type == "set_activity_due_date":
            offset = action.get("due_date", {}).get("days_offset", {}).get("value")
            if offset:
                out["days_offset"] = offset
        elif action_type == "launch_new_process":
            wf = action.get("workflow_definition_name") or action.get("workflow")
            if wf:
                out["workflow"] = wf
        return {k: v for k, v in out.items() if v is not None and v != []}

    # structure — type only
    return {"type": action_type}


def _project_transition(transition: Dict[str, Any], detail: str) -> Dict[str, Any]:
    """
    Project a single transition dict.

    name and label are always kept — they can differ when the workflow
    designer sets a custom display label distinct from the system name.
    Execution/UI flags (notify_*, bulk_enabled, text_override) are only
    included at detail=full.
    """
    out = dict(transition)
    if detail != _DETAIL_FULL:
        out = {k: v for k, v in out.items() if k not in _TRANSITION_FLAG_KEYS}
    if "actions" in out:
        out["actions"] = [_project_action(a, detail) for a in out["actions"]]
    return out


def _project_activity(activity: Dict[str, Any], detail: str) -> Dict[str, Any]:
    """
    Project a single activity (stage) dict.

    name and label are ALWAYS preserved at every detail level — they are not
    duplicates.  name is the system identifier used in transition.target and
    eval_expr references; label is the localised UI display string and can
    differ from name (e.g. two end-node activities may share label='End'
    while having distinct name values).

    pre_actions and post_actions are included at detail=actions and detail=full.
    At detail=structure they are omitted entirely.
    """
    out = dict(activity)
    out["transitions"] = [
        _project_transition(t, detail) for t in activity.get("transitions", [])
    ]
    if detail in (_DETAIL_ACTIONS, _DETAIL_FULL):
        out["pre_actions"]  = [_project_action(a, detail) for a in activity.get("pre_actions",  [])]
        out["post_actions"] = [_project_action(a, detail) for a in activity.get("post_actions", [])]
    else:
        out.pop("pre_actions",  None)
        out.pop("post_actions", None)
    return out


def _project_definition(defn: Any, detail: str) -> Any:
    """Project one workflow definition dict. Root fields are always preserved."""
    if not isinstance(defn, dict):
        return defn
    result = {k: v for k, v in defn.items() if k != "activities"}
    result["activities"] = [
        _project_activity(act, detail) for act in defn.get("activities", [])
    ]
    return result


# ──────────────────────────────────────────────────────────────────────────────
# WorkflowTools
# ──────────────────────────────────────────────────────────────────────────────

class WorkflowTools(BaseTool):
    """
    Tools for querying OpenPages workflow definitions and active instances.

    REST APIs backed:
      GET /v2/workflows/definitions                                     (list all)
      GET /v2/workflows/definitions/{id}                                (single by ID)
      GET /v2/workflows/instances/search                                (search active instances)
      GET /v2/workflows/instances/{id}                                  (single active instance)
      GET /v2/workflows/instances/{id}?show_history=true                (predecessor stages)
      GET /v2/workflows/instances/{id}?show_events=true                 (audit event log)
      GET /v2/workflows/instances/{id}?show_available_transitions=true  (condition-evaluated transitions)

    NOTE: Both endpoints operate on active (open) workflow instances only.
    All enrichment (history, events, transitions) is available via query params
    on the single-instance fetch — no separate tool calls required.
    """

    def __init__(self, client: OpenPagesClient):
        super().__init__(client)

    # ──────────────────────────────────────────────────────────────────────────
    # Serialisation helpers
    # ──────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _to_minified_json(data: Any) -> str:
        """Serialise to minified JSON (no whitespace)."""
        return json.dumps(data, separators=(",", ":"), ensure_ascii=False)

    def _emit(self, data: Any) -> List[TextContent]:
        """Return *data* as a single minified TextContent item."""
        try:
            return [TextContent(type="text", text=self._to_minified_json(data))]
        except Exception as exc:
            logger.error(
                f"Error serialising workflow response: {exc}",
                extra_fields={"operation": "workflow_emit"},
            )
            return [TextContent(type="text", text=json.dumps({"error": "Failed to serialise response"}))]

    # ──────────────────────────────────────────────────────────────────────────
    # Response reduction
    # ──────────────────────────────────────────────────────────────────────────

    def _reduce_definitions_response(
        self,
        raw: Any,
        include_activities: bool,
        is_single: bool,
        detail: str,
    ) -> Any:
        """
        Reduce a definitions API response before sending to the agent.

        Listing mode (include_activities=False, no id):
          Slim each definition to _DEF_LIST_FIELDS.  activity_detail ignored.

        Activity detail mode (include_activities=True or id given):
          Project each definition according to detail level, then null-strip.
          detail=structure → ~10% of raw; detail=actions → ~30%; detail=full → ~100%.
        """
        if not isinstance(raw, dict):
            return raw

        if not include_activities and not is_single:
            # Lightweight listing — identity fields only
            defs = raw.get("definitions") or []
            slimmed = [
                {k: v for k, v in _strip_nulls(d).items() if k in _DEF_LIST_FIELDS}
                for d in defs
                if isinstance(d, dict)
            ]
            result: Dict[str, Any] = {"definitions": slimmed}
            for meta_key in ("paging", "total_count", "count"):
                if raw.get(meta_key) is not None:
                    result[meta_key] = raw[meta_key]
            return result

        # Activity detail mode
        if is_single:
            return _strip_nulls(_project_definition(raw, detail))

        defs = raw.get("definitions") or []
        result = {
            "definitions": [
                _strip_nulls(_project_definition(d, detail))
                for d in defs
                if isinstance(d, dict)
            ]
        }
        for meta_key in ("paging", "total_count", "count"):
            if raw.get(meta_key) is not None:
                result[meta_key] = raw[meta_key]
        return result

    def _reduce_instances_response(self, raw: Any, is_single: bool) -> Any:
        """
        Reduce an instances API response — null-strip + minify only.

        All fields documented in openpages://workflow/schema/instances are
        preserved.  Enrichment blocks (available_transitions, history, events)
        on single-instance fetches are kept fully intact.

        For search responses that include a top-level available_transitions map
        (keyed by activity_instance_id), the transitions are merged directly into
        the corresponding activity_instances[] element so the LLM sees a unified
        per-instance shape — identical to the single-instance enriched response.
        """
        if not isinstance(raw, dict):
            return raw
        if is_single:
            return _strip_nulls(raw)
        instances = raw.get("activity_instances") or []
        transitions_map: Dict[str, Any] = raw.get("available_transitions") or {}
        if not transitions_map:
            reduced_instances = [_strip_nulls(i) for i in instances]
        else:
            reduced_instances = []
            for inst in instances:
                inst_copy = dict(inst)
                inst_id = inst_copy.get("id")
                if inst_id and inst_id in transitions_map:
                    inst_copy["available_transitions"] = transitions_map[inst_id]
                reduced_instances.append(_strip_nulls(inst_copy))
        result: Dict[str, Any] = {
            "activity_instances": reduced_instances
        }
        for meta_key in ("paging", "total_count", "count", "filter_warnings"):
            if raw.get(meta_key) is not None:
                result[meta_key] = raw[meta_key]
        return result

    async def _retry_search_with_resolved_labels(
        self,
        arguments: Dict[str, Any],
        params: Dict[str, Any],
        result: Dict[str, Any],
        auth_override: Optional[str],
    ) -> Dict[str, Any]:
        """Resolve display labels and retry an empty workflow instance search."""
        workflow_value = arguments.get("workflow_definition")
        stage_value = arguments.get("stage")
        if not workflow_value and not stage_value:
            return result

        if workflow_value and str(workflow_value).isdigit():
            definition = await self.client.get_workflow_definition_by_id(
                str(workflow_value), auth_override=auth_override
            )
            definitions = [definition]
        else:
            definitions_response = await self.client.get_workflow_definitions(
                object_type=arguments.get("object_type"),
                include_activities=bool(stage_value),
                name=workflow_value,
                auth_override=auth_override,
            )
            definitions = definitions_response.get("definitions") or []

        retry_params = dict(params)
        warnings: List[str] = []

        if workflow_value and not str(workflow_value).isdigit():
            workflow_names = {
                definition.get("name")
                for definition in definitions
                if definition.get("name")
            }
            if len(workflow_names) == 1:
                retry_params["workflow"] = workflow_names.pop()
            elif not workflow_names:
                warnings.append(
                    f"No workflow definition matched name or label '{workflow_value}'."
                )
            else:
                warnings.append(
                    f"Workflow label '{workflow_value}' matched multiple definitions."
                )

        if stage_value:
            activities = [
                activity
                for definition in definitions
                for activity in definition.get("activities", [])
                if activity.get("name")
            ]
            exact_stage_names = {
                activity["name"]
                for activity in activities
                if activity["name"] == stage_value
            }
            stage_names = exact_stage_names or {
                activity["name"]
                for activity in activities
                if str(activity.get("label", "")).casefold()
                == str(stage_value).casefold()
            }
            if len(stage_names) == 1:
                retry_params["activity"] = stage_names.pop()
            elif not stage_names:
                warnings.append(
                    f"No workflow stage matched system name or label '{stage_value}'."
                )
            else:
                warnings.append(
                    f"Stage label '{stage_value}' matched multiple system names; add a workflow filter."
                )

        if retry_params != params:
            logger.info("Retrying workflow instance search with resolved display labels")
            result = await self.client.search_workflow_instances(
                params=retry_params, auth_override=auth_override
            )

        if warnings:
            result = {**result, "filter_warnings": warnings}
        return result

    # ──────────────────────────────────────────────────────────────────────────
    # Tool 1: get_workflow_definitions
    # ──────────────────────────────────────────────────────────────────────────

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def get_workflow_definitions(
        self,
        arguments: Dict[str, Any],
        auth_override: Optional[str] = None,
    ) -> List[TextContent]:
        """
        Get workflow process definitions.

        Without 'id': lists all published definitions (optionally filtered by
        object_type or name).  With 'id': fetches that single definition.

        When include_activities=True, activity_detail controls how much action
        detail is returned per stage.  Defaults to 'structure' to keep the
        response small — escalate only when the question requires it.

        Args:
            arguments: Tool arguments — id, object_type, name,
                       include_activities, activity_detail
            auth_override: Optional per-request auth header

        Returns:
            List of TextContent with reduced minified JSON response
        """
        definition_id      = arguments.get("id")
        object_type        = arguments.get("object_type")
        include_activities = arguments.get("include_activities", False)
        name               = arguments.get("name")
        raw_detail         = arguments.get("activity_detail", _DETAIL_STRUCTURE)
        # Normalise and validate — unknown values fall back to structure
        detail = raw_detail if raw_detail in _DETAIL_VALUES else _DETAIL_STRUCTURE
        if detail != raw_detail:
            logger.warning(
                f"Unknown activity_detail value '{raw_detail}', falling back to 'structure'"
            )

        try:
            if definition_id:
                logger.info(f"Fetching single workflow definition id={definition_id}")
                result = await self.client.get_workflow_definition_by_id(
                    definition_id, auth_override=auth_override
                )
            else:
                logger.info(
                    f"Listing workflow definitions name={name} object_type={object_type} "
                    f"include_activities={include_activities} activity_detail={detail}"
                )
                result = await self.client.get_workflow_definitions(
                    object_type=object_type,
                    include_activities=include_activities,
                    name=name,
                    auth_override=auth_override,
                )

            reduced = self._reduce_definitions_response(
                result,
                include_activities=include_activities,
                is_single=bool(definition_id),
                detail=detail,
            )
            logger.debug(
                f"Definitions payload: raw={len(json.dumps(result))} "
                f"reduced={len(self._to_minified_json(reduced))} bytes "
                f"(detail={detail})"
            )
            return self._emit(reduced)

        except Exception as e:
            logger.error(f"Error fetching workflow definitions: {e}", exc_info=True)
            return [TextContent(type="text", text=f"Error fetching workflow definitions: {str(e)}")]

    # ──────────────────────────────────────────────────────────────────────────
    # Tool 2: get_workflow_instances
    # ──────────────────────────────────────────────────────────────────────────

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def get_workflow_instances(
        self,
        arguments: Dict[str, Any],
        auth_override: Optional[str] = None,
    ) -> List[TextContent]:
        """
        Get workflow instances.

        Without 'id': searches active (open) instances using optional filters.
        With 'id': fetches one specific active instance; use
        show_available_transitions, show_history, and/or show_events to include
        enrichment data in the same call.

        Args:
            arguments: Tool arguments
            auth_override: Optional per-request auth header

        Returns:
            List of TextContent with reduced minified JSON response
        """
        instance_id      = arguments.get("id")
        show_transitions = arguments.get("show_available_transitions", False)
        show_history     = arguments.get("show_history", False)
        show_events      = arguments.get("show_events", False)
        events_limit     = arguments.get("events_limit", 50)

        if show_transitions and arguments.get("grc_object_id") is None and not instance_id:
            return [TextContent(type="text", text=
                "Error: show_available_transitions requires grc_object_id in search mode.")]

        try:
            if instance_id:
                logger.info(
                    f"Fetching single workflow instance id={instance_id} "
                    f"show_transitions={show_transitions} show_history={show_history} "
                    f"show_events={show_events}"
                )
                result = await self.client.get_workflow_instance_by_id(
                    instance_id,
                    show_available_transitions=show_transitions,
                    show_history=show_history,
                    show_events=show_events,
                    events_limit=events_limit,
                    auth_override=auth_override,
                )
            else:
                # Map tool-facing param names to REST API names:
                #   object_type              → type_definition
                #   workflow_definition      → workflow
                #   stage                    → activity
                #   grc_object_id            → grc_object_id (pass-through)
                #   show_available_transitions → show_available_transitions (pass-through)
                # sort_field value "stage" → "activity"
                params = {}
                for tool_key, rest_key in (
                    ("user",                       "user"),
                    ("user_role",                  "user_role"),
                    ("object_type",                "type_definition"),
                    ("workflow_definition",         "workflow"),
                    ("stage",                      "activity"),
                    ("grc_object_id",              "grc_object_id"),
                    ("show_available_transitions", "show_available_transitions"),
                    ("sort_field",                 "sort_field"),
                    ("sort_direction",             "sort_direction"),
                    ("offset",                     "offset"),
                    ("limit",                      "limit"),
                ):
                    if tool_key in arguments and arguments[tool_key] is not None:
                        params[rest_key] = arguments[tool_key]
                if params.get("sort_field") == "stage":
                    params["sort_field"] = "activity"
                logger.info(f"Searching workflow instances params={params}")
                result = await self.client.search_workflow_instances(
                    params=params, auth_override=auth_override
                )
                if not result.get("activity_instances"):
                    result = await self._retry_search_with_resolved_labels(
                        arguments, params, result, auth_override
                    )
                if params.get("show_available_transitions") and not result.get("available_transitions") and result.get("activity_instances"):
                    logger.warning(
                        "show_available_transitions=true but REST response had no "
                        "available_transitions map; API contract may have changed"
                    )

            reduced = self._reduce_instances_response(result, is_single=bool(instance_id))
            logger.debug(
                f"Instances payload: raw={len(json.dumps(result))} "
                f"reduced={len(self._to_minified_json(reduced))} bytes"
            )
            return self._emit(reduced)

        except Exception as e:
            logger.error(f"Error fetching workflow instances: {e}", exc_info=True)
            return [TextContent(type="text", text=f"Error fetching workflow instances: {str(e)}")]
