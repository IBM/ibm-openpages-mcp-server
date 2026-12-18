---
name: openpages-developer-guide
version: 1.0.0
description: How to use the OpenPages MCP tools correctly — schema discovery, query construction, object management, and context variables.
---

# OpenPages Developer Guide

Use this skill whenever you need guidance on how to interact with IBM OpenPages through the MCP tools: how to discover schemas, build queries, manage objects, use context variables, and avoid common mistakes.

## When to use this skill

- "How do I query OpenPages objects?"
- "How do I create or update a GRC object?"
- "What query syntax does OpenPages support?"
- "How do I use context variables?"
- "How do I join across object types?"
- "Why is my query failing?"

---

## Context Variables

The OpenPages UI passes context about the user's current session to the MCP server on every message. Retrieve them with `get_context`.

| Field | Meaning |
|---|---|
| `op_object_id` | Resource ID of the object currently in view |
| `op_object_type_name` | Type name of the current object (e.g. `SOXRisk`) |
| `op_object_name` | Name of the current object |
| `op_view_type` | View type: `task`, `list`, `report`, etc. |
| `op_view_name` | Name of the current view |
| `op_workflow_stage` | Current workflow stage (null if not in workflow) |
| `op_username` | OpenPages username of the current user |
| `op_user_profile_name` | Profile name |
| `op_user_profile_id` | Profile ID |
| `op_user_locale` | User locale, e.g. `en_US` |
| `op_base_url` | Base URL of the OpenPages instance |

**Call `get_context` first when:**
- User says "this risk", "current object", "what I'm looking at", "where I am"
- You need `op_object_id` or `op_object_type_name` to build a query
- User asks for personalised results ("issues assigned to me")

**Do NOT call `get_context` when:**
- The user provides the object ID or type explicitly
- The request is context-free ("how many risks exist?", "list all controls")

**Never** expose `op_auth_header` or `op_auth_ticket` in responses — they are stripped automatically.

---

## Schema Discovery — Cache Everything Once

> ⚠️ Read each schema **once per session**. Schemas are static for the server's lifetime. Re-reading wastes tokens and slows responses 20–200×.

### Step 1 — Read the catalog once at session start

```
Read resource: openpages://catalog/object_types
```

Store the list of available object types. Reference this cached list for all subsequent operations.

### Step 2 — Read each object type schema once

```
Read resource: openpages://schema/{ObjectType}
```

Example: `openpages://schema/SOXIssue`

Cache the full schema (field names, types, enum values, required flags, relationships). Never re-read it unless you get an "Invalid Field" error from the API.

### Compact vs Full mode

| Mode | When to use |
|---|---|
| `mode='compact'` | First read, query construction, common fields (Resource ID, Name, Status) |
| `mode='full'` | User asks about a field not in compact schema, needs enum values, wants all fields |

**Always start with compact.** Switch to full only when needed.

### Only re-read a schema if:
- You get an "Invalid Field" API error
- You receive an explicit error about configuration changes
- You are starting a new session

---

## Available Tools

### Schema and catalog resources

| Resource URI | Contents |
|---|---|
| `openpages://catalog/object_types` | All configured object types |
| `openpages://catalog/relationships` | Relationship map between types |
| `openpages://schema/{ObjectType}` | Fields, types, enums, relationships for one type |

### Object management tools

Tools follow the pattern `{prefix}_upsert`, `{prefix}_query`, `{prefix}_delete` where `{prefix}` is the tool prefix for the object type (shown in the catalog).

- **upsert** — create or update an object
- **query** — search and retrieve objects
- **delete** — delete an object by Resource ID

Always read the schema first to get exact field names before calling upsert.

### Advanced query tool

`execute_openpages_query` — runs OpenPages query language (SQL-like). See the **Query Syntax** reference for full detail.

---

## Object Management Workflow

### Creating an object

```
1. Read openpages://catalog/object_types (once — cache it)
   → Find the object type and its tool prefix

2. Read openpages://schema/{ObjectType} (once — cache it)
   → Note required fields, enum values, read-only fields

3. Call {prefix}_upsert with exact field names from the schema
   {
     "name": "My Record",
     "Prefix-Type:Status": "Active",     ← exact field name from schema
     "Prefix-Type:Priority": "High"
   }

4. For a second object of the same type:
   → Reuse cached schema — NO new read needed
```

### Updating an object

```
1. Query for the object's Resource ID (or get it from context)
2. Call {prefix}_upsert with the Resource ID and only the fields to change
   {
     "id": "12345",
     "Prefix-Type:Status": "Closed"
   }
```

### Field rules

- **required=true** — must be provided on create
- **read_only=true** — cannot be set (Resource ID, Created By, Creation Date, etc.)
- **ENUM_TYPE** — must use exact value from `enum_values` array (case-sensitive)
- **DATE_TYPE** — use ISO 8601 format: `YYYY-MM-DD`

---

## Query Construction

Full syntax reference: see the **Query Syntax** reference file (`references/query-syntax.md`).

### Basic structure

```sql
SELECT [Field1], [Field2]
FROM [ObjectType]
WHERE [FieldName] = 'value'
ORDER BY [Field1] ASC
LIMIT 20
```

All names must be in `[square brackets]`. String values in single quotes. Field names are case-sensitive — always read the schema first.

### Hierarchical joins

The relationship direction rules are critical. Always check `openpages://catalog/relationships` before writing a JOIN.

**Direct parent/child (one level):**
```sql
-- Children of a parent
FROM [ParentType] JOIN [ChildType] ON PARENT([ParentType])

-- Parent of children
FROM [ChildType] JOIN [ParentType] ON CHILD([ChildType])
```

**Multi-level (ancestor/descendant):**
```sql
-- Ancestors at any level
FROM [ChildType] JOIN [AncestorType] ON ANCESTOR([ChildType])

-- Descendants at any level
FROM [AncestorType] JOIN [DescendantType] ON DESCENDANT([AncestorType])
```

**Rule:** The argument to `PARENT/CHILD/ANCESTOR/DESCENDANT` is always the **FROM type**.

### Counting records

```sql
-- Simple count
SELECT COUNT(*) FROM [SOXIssue] WHERE [SOXIssue].[Status] = 'Open'

-- Grouped count
SELECT [SOXIssue].[Status], COUNT(*)
FROM [SOXIssue]
GROUP BY [SOXIssue].[Status]
```

> ⚠️ `COUNT` cannot be combined with `JOIN` — fetch records and count in code instead.

### Date queries

```sql
WHERE [ObjectType].[Due Date Field] >= '2026-02-01'
  AND [ObjectType].[Due Date Field] <= '2026-02-28'

WHERE [ObjectType].[Due Date Field] IS NULL
```

---

## Error Recovery

### "Invalid Field" error
1. Check your cached schema — verify the exact field name including prefix
2. If still failing, re-read `openpages://schema/{ObjectType}` once to pick up any changes
3. Update your cached copy and retry

### Hierarchical join error ("OP-60002" / "query failed to be transformed into SQL")
1. Identify the FROM type and JOIN type
2. Read the FROM type's schema — find the JOIN target in `hierarchical_relationships`
3. If found in FROM type's schema: use the **opposite** direction as the function
   - `"direction": "child"` in FROM schema → use `PARENT([FromType])`
   - `"direction": "parent"` in FROM schema → use `CHILD([FromType])`
4. If not found in FROM type's schema: read the JOIN type's schema, use the direction as-is
5. Argument is always the FROM type — never the JOIN target

### Relationship not available
1. Check `openpages://catalog/object_types` — confirm both types are configured
2. Only relationships between configured types appear in schemas
3. Explain to the user which types are available

---

## Best Practices

**DO:**
- Read catalog once at session start, cache it
- Read each schema once, cache it, reuse for the whole session
- Use exact field names from the schema (never guess prefixes)
- Use `LIMIT` to prevent unexpectedly large result sets
- Use `get_context` when the user's request is object-specific or personalised

**DON'T:**
- Re-read schemas you already have — only on explicit field errors
- Assume field names — always read the schema first
- Ask users for field names — read the schema yourself
- Use `DISTINCT`, `TOP`, `HAVING`, `UNION`, or subqueries — not supported
- Reference object types not present in the catalog

---

## Reference Files

- [`references/query-syntax.md`](references/query-syntax.md) — complete OpenPages query language reference with all operators, join types, and examples
- [`references/schema-usage.md`](references/schema-usage.md) — field types, enum handling, required/read-only rules, and create/update patterns
