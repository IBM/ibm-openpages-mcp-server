# OpenPages Schema Usage Reference

How to read, interpret, and use OpenPages object schemas when building queries and managing objects.

---

## What a Schema Contains

When you read `openpages://schema/{ObjectType}`, you get:

```json
{
  "type_id": "SOXIssue",
  "fields": [
    {"name": "Resource ID", "required": false, "read_only": true},
    {"name": "Name", "required": true},
    {"name": "OPSS-AI:Status", "required": true, "data_type": "ENUM_TYPE", "enum_values": ["Draft", "Active", "Closed"]},
    {"name": "OPSS-AI:Priority", "required": false, "data_type": "ENUM_TYPE", "enum_values": ["Low", "Medium", "High", "Critical"]}
  ],
  "relationship_fields": [
    {"name": "Related SOXControl", "target_type": "SOXControl", "relationship_type": "multiple"}
  ],
  "hierarchical_relationships": [
    {"direction": "parent", "type": "SOXControl"},
    {"direction": "child", "type": "SOXRisk"}
  ]
}
```

---

## Field Types

| `data_type` | What it holds | Notes |
|---|---|---|
| `STRING_TYPE` | Text | Free-form string |
| `INTEGER_TYPE` | Whole number | No decimal |
| `DECIMAL_TYPE` | Decimal number | |
| `BOOLEAN_TYPE` | `true` or `false` | |
| `DATE_TYPE` | Date | ISO 8601: `YYYY-MM-DD` |
| `ENUM_TYPE` | One value from a fixed list | Must be exact (case-sensitive) |
| `MULTI_VALUE_ENUM` | Array of values from a fixed list | Array of exact values |
| `ID_TYPE` | Reference to another object | Use Resource ID |
| `MULTI_VALUE_ID_TYPE` | References to multiple objects | Array of Resource IDs |
| `CURRENCY_TYPE` | Currency amount | Use `local_amount` + `local_currency` structure |

---

## Field Rules

### Required fields (`required: true`)
Must be provided when creating a new object. If omitted, the upsert call will fail.

```
"name": "OPSS-AI:Status", "required": true
→ You must include Status in every create call
```

### Read-only fields (`read_only: true`)
Cannot be set by the caller — the system manages these automatically.

Common read-only fields:
- `Resource ID`
- `Created By`
- `Creation Date`
- `Last Modified By`
- `Last Modification Date`

### Enum fields (`ENUM_TYPE`)
Must use an exact value from the `enum_values` array. Values are **case-sensitive**.

```
"enum_values": ["Draft", "Active", "Closed"]
✅ "OPSS-AI:Status": "Active"
❌ "OPSS-AI:Status": "active"
❌ "OPSS-AI:Status": "ACTIVE"
```

### Multi-value enum fields (`MULTI_VALUE_ENUM`)
Provide an array of exact values.

```
✅ "OPSS-AI:Categories": ["Financial", "Operational"]
```

### Currency fields (`CURRENCY_TYPE`)
Use the `local_amount` and `local_currency` structure.

```json
"OPSS-AI:EstimatedLoss": {
  "local_amount": 50000,
  "local_currency": "USD"
}
```

---

## Field Names and Prefixes

Field names vary by OpenPages instance and configuration. They often include a bundle prefix:

```
Prefix-Type:FieldName
OPSS-AI:Status
OPSS-SOX:Priority
```

**Never guess prefixes.** Always read the schema and use the exact `name` value shown.

Field names in queries must be in square brackets and match the schema exactly:
```sql
SELECT [OPSS-AI:Status] FROM [SOXIssue]
```

---

## System Fields

These are always present on every object type regardless of configuration:

| Field | Type | Notes |
|---|---|---|
| `Resource ID` | Read-only | Unique identifier — use for all references |
| `Name` | Usually required | Object name |
| `Description` | Optional | Object description |
| `Title` | Optional | Object title |
| `Location` | Read-only | Hierarchical path |
| `Created By` | Read-only | Username |
| `Creation Date` | Read-only | ISO 8601 |
| `Last Modified By` | Read-only | Username |
| `Last Modification Date` | Read-only | ISO 8601 |

---

## Relationship Fields

### Relationship fields (`ID_TYPE`, `MULTI_VALUE_ID_TYPE`)

These appear in `relationship_fields`. They link to other object types by Resource ID. They are only shown in the schema if the target type is configured.

```json
{"name": "Related SOXControl", "target_type": "SOXControl", "relationship_type": "multiple"}
```

- `relationship_type: "single"` — one related object
- `relationship_type: "multiple"` — many related objects

### Hierarchical relationships

These appear in `hierarchical_relationships` and define the parent/child tree structure.

```json
{"direction": "parent", "type": "SOXControl"}   ← SOXControl is a parent of this type
{"direction": "child",  "type": "SOXRisk"}       ← SOXRisk is a child of this type
```

Use these to determine the correct `PARENT()` / `CHILD()` function in JOIN queries — see `references/query-syntax.md`.

### Schema only shows configured types

Relationships to object types that are not configured on this server are filtered out. If a relationship is missing from the schema, confirm the target type is in `openpages://catalog/object_types`.

---

## Create vs Update

### Creating a new object

Include all `required: true` fields. Omit `read_only: true` fields. Use exact enum values.

```json
{
  "name": "Security Issue Q3",
  "OPSS-AI:Status": "Draft",
  "OPSS-AI:Priority": "High"
}
```

### Updating an existing object

Provide the `Resource ID` (or `id`) plus only the fields to change.

```json
{
  "id": "12345",
  "OPSS-AI:Status": "Active"
}
```

Do not re-send fields you are not changing — they will keep their current values.

---

## Schema Caching Rules

| Situation | Action |
|---|---|
| First time seeing this object type | Read schema once, cache it |
| Second operation on same type | Use cached schema — do NOT re-read |
| Different object type | Read its schema once, cache it separately |
| Got "Invalid Field" API error | Re-read the schema once, update cache |
| Starting a new session | Read schemas fresh — previous cache is invalid |

**Never** read the same schema twice in a session unless you get an explicit field error. Redundant reads waste tokens and slow every response.

---

## Common Mistakes

| Mistake | Wrong | Correct |
|---|---|---|
| Field name without brackets | `SELECT Name FROM SOXIssue` | `SELECT [Name] FROM [SOXIssue]` |
| Wrong enum case | `"Status": "active"` | `"Status": "Active"` |
| Setting read-only field | `"Created By": "user"` | Omit it — system sets this |
| Guessing field prefix | `"Status": "Open"` | Read schema first: `"OPSS-AI:Status": "Open"` |
| Using Resource ID with quotes in ANCESTOR | `= '8228'` | `= 8228` (bare number) |
| Re-reading a schema you already have | reading twice in same session | Use cached copy |
