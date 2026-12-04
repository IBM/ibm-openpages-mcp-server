# OpenPages Query Syntax Reference

Complete reference for the OpenPages query language used with `execute_openpages_query`.

---

## Basic Structure

```sql
SELECT [Field1], [Field2]
FROM [ObjectType]
WHERE [conditions]
ORDER BY [Field1] ASC, [Field2] DESC
LIMIT number
```

**Mandatory rules:**
- Enclose all type and field names in `[square brackets]`
- Field names are case-sensitive — always read the schema before writing a query
- String values in single quotes: `'Active'`
- Multiple conditions with `AND` / `OR`

---

## SELECT Clause

```sql
-- Specific fields
SELECT [Resource ID], [Name], [Status] FROM [SOXIssue]

-- All fields
SELECT * FROM [SOXRisk]

-- Fields from multiple types (join query)
SELECT [SOXIssue].[Name], [SOXControl].[Name]
FROM [SOXIssue] JOIN [SOXControl] ON PARENT([SOXIssue])
```

---

## WHERE Clause

### Comparison operators

| Operator | Meaning |
|---|---|
| `=` | Equal to |
| `<>` | Not equal to |
| `<` | Less than |
| `>` | Greater than |
| `<=` | Less than or equal |
| `>=` | Greater than or equal |
| `LIKE` | Pattern match (use `%` as wildcard) |
| `IN` | Match any value in a list |
| `IS NULL` | Field has no value |
| `IS NOT NULL` | Field has a value |

### Examples

```sql
WHERE [Status] = 'Active'
WHERE [Priority] IN ('High', 'Critical')
WHERE [Name] LIKE '%Security%'
WHERE [Creation Date] >= '2024-01-01'
WHERE [Status] = 'Active' AND [Priority] = 'High'
WHERE [Due Date] IS NULL
```

---

## JOIN Clause — Hierarchical Relationships

OpenPages supports two join types:
- `JOIN` (same as `INNER JOIN`) — only records with matching relationships on both sides
- `LEFT OUTER JOIN` — all records from the FROM type, plus matching records from the JOIN type (NULL if no match)

### Relationship functions

| Function | Navigates |
|---|---|
| `PARENT([FromType])` | One level down (FROM type's children) |
| `CHILD([FromType])` | One level up (FROM type's parent) |
| `ANCESTOR([FromType])` | Any level up (multi-level) |
| `DESCENDANT([FromType])` | Any level down (multi-level) |

**The argument is always the FROM type — never the JOIN target.**

### How to determine which function to use

Always check `openpages://catalog/relationships` first.

**Case 1 — Relationship is in the FROM type's schema:**

Read `openpages://schema/{FromType}`. Find the JOIN target in `hierarchical_relationships`. Use the **opposite** of the `direction` value:

| Schema shows (`direction` in FROM type) | Function to use |
|---|---|
| `"direction": "child"` | `PARENT([FromType])` |
| `"direction": "parent"` | `CHILD([FromType])` |

**Case 2 — Relationship is in the JOIN type's schema:**

Read `openpages://schema/{JoinType}`. Find the FROM type in `hierarchical_relationships`. Use the direction value **as-is**:

| Schema shows (`direction` in JOIN type) | Function to use |
|---|---|
| `"direction": "child"` | `CHILD([FromType])` |
| `"direction": "parent"` | `PARENT([FromType])` |

### Join examples

```sql
-- Direct parent/child (ParentType has ChildType as child)
SELECT [ParentType].[Name], [ChildType].[Name]
FROM [ParentType]
JOIN [ChildType] ON PARENT([ParentType])

-- Include ParentType rows with no children
FROM [ParentType]
LEFT OUTER JOIN [ChildType] ON PARENT([ParentType])

-- Navigate from child up to parent
FROM [ChildType]
JOIN [ParentType] ON CHILD([ChildType])

-- Multi-level ancestor (TypeA → TypeB → TypeC, find TypeC from TypeA)
FROM [TypeA]
JOIN [TypeC] ON DESCENDANT([TypeA])

-- Multi-level ancestor (find TypeA ancestors of TypeC)
FROM [TypeC]
JOIN [TypeA] ON ANCESTOR([TypeC])
WHERE [TypeA].[Resource ID] = 8228
```

> ⚠️ For ANCESTOR queries, the Resource ID must be a **bare number** — no quotes.
> ✅ `WHERE [TypeA].[Resource ID] = 8228`
> ❌ `WHERE [TypeA].[Resource ID] = '8228'`

---

## ORDER BY Clause

```sql
ORDER BY [Name] ASC
ORDER BY [Creation Date] DESC
ORDER BY [Priority] DESC, [Name] ASC
```

---

## LIMIT Clause

```sql
LIMIT 10
LIMIT 100
```

Maximum is typically 1000 rows. Always use `LIMIT` to avoid unexpectedly large result sets.

---

## COUNT Queries

```sql
-- Simple count
SELECT COUNT(*) FROM [SOXIssue] WHERE [SOXIssue].[Status] = 'Open'

-- Count non-null values in a field
SELECT COUNT([SOXIssue].[Priority]) FROM [SOXIssue]

-- Grouped count
SELECT [SOXIssue].[Status], COUNT(*)
FROM [SOXIssue]
GROUP BY [SOXIssue].[Status]
ORDER BY COUNT(*) DESC

-- Count with multiple conditions
SELECT COUNT(*)
FROM [SOXControl]
WHERE [SOXControl].[Status] = 'Active'
  AND [SOXControl].[Priority] = 'High'
```

> ⚠️ `COUNT` cannot be combined with `JOIN`. Fetch records and count in application code for join queries.

---

## Date Queries

Supported formats:
- `yyyy-MM-dd` — e.g. `'2026-02-08'`
- `yyyyMMdd'T'HHmmss'Z'` — e.g. `'20260208T000000Z'`

```sql
-- Exact date
WHERE [ObjectType].[Due Date Field] = '2026-02-08'

-- Date range
WHERE [ObjectType].[Due Date Field] >= '2026-02-01'
  AND [ObjectType].[Due Date Field] <= '2026-02-28'

-- Null date check
WHERE [ObjectType].[Due Date Field] IS NULL
WHERE [ObjectType].[Due Date Field] IS NOT NULL
```

Always use single quotes around date values. Always read the schema first — date field names vary by instance.

---

## Unsupported Keywords

The following are **not supported** in OpenPages query language:

- `DISTINCT`
- `TOP`
- `HAVING`
- `UNION`
- Subqueries
- `COUNT` with `JOIN`

---

## Common Patterns

```sql
-- All active objects
SELECT [Resource ID], [Name] FROM [SOXIssue] WHERE [Status] = 'Active'

-- Objects created in a date range
SELECT [Name], [Creation Date]
FROM [SOXRisk]
WHERE [Creation Date] >= '2024-01-01'
  AND [Creation Date] <= '2024-12-31'

-- Objects with a specific parent
SELECT [SOXIssue].[Name], [SOXControl].[Name]
FROM [SOXIssue]
JOIN [SOXControl] ON PARENT([SOXIssue])
WHERE [SOXControl].[Name] = 'Access Control'

-- High priority items sorted by date
SELECT [Name], [Priority], [Creation Date]
FROM [SOXIssue]
WHERE [Priority] = 'High'
ORDER BY [Creation Date] DESC
LIMIT 20

-- Search by name pattern
SELECT [Resource ID], [Name]
FROM [SOXControl]
WHERE [Name] LIKE '%Security%'
```

---

## Troubleshooting

**No results returned:**
- Check field name spelling and case
- Verify enum values are exact matches (case-sensitive)
- Ensure date format is `YYYY-MM-DD`
- Try broader WHERE conditions

**Syntax error:**
- Verify all names are in `[square brackets]`
- Check for missing single quotes around string values
- Ensure JOIN function argument is the FROM type
- Validate operator syntax (`=`, `<>`, `LIKE`, etc.)

**OP-60002 / "query failed to be transformed into SQL":**
- Wrong hierarchical function or wrong argument in a JOIN
- Re-read both schemas and apply the direction rules above
- Confirm the argument is the FROM type, not the JOIN target
