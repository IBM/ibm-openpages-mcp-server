"""
Test simplified resource reading (full mode only, minified JSON)
"""
import asyncio
import sys
import os
import json

# Add the project root to the path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.app.mcp.resource_handlers import ResourceHandlers
from src.app.mcp.schema_builder import SchemaBuilder
from src.app.core.openpages_client import OpenPagesClient
from src.app.config.settings import settings


async def test_simple_resource_reading():
    """Test that resources are read correctly in full mode with minified JSON"""
    
    # Initialize client and schema builder with mocks
    from unittest.mock import AsyncMock
    mock_client = AsyncMock()
    mock_type_def_issue = {
        "type_id": "SOXIssue",
        "label": "Issue",
        "localizedLabel": "Issue",
        "description": "SOX Issue schema",
        "field_definitions": [
            {"name": "Resource ID", "data_type": "ID_TYPE", "required": True, "read_only": True},
            {"name": "Name", "data_type": "STRING_TYPE", "required": True, "read_only": False},
            {"name": "Description", "data_type": "STRING_TYPE", "required": False, "read_only": False},
            {"name": "OPSS-Iss:Status", "data_type": "ENUM_TYPE", "required": False, "read_only": False, "enum_values": [{"name": "Open"}, {"name": "Closed"}]},
        ],
        "associations": []
    }
    mock_type_def_control = {
        "type_id": "SOXControl",
        "label": "Control",
        "localizedLabel": "Control",
        "description": "SOX Control schema",
        "field_definitions": [
            {"name": "Resource ID", "data_type": "ID_TYPE", "required": True, "read_only": True},
            {"name": "Name", "data_type": "STRING_TYPE", "required": True, "read_only": False},
        ],
        "associations": []
    }
    schema_builder = SchemaBuilder(mock_client)
    async def mock_get_def(type_name, *args, **kwargs):
        if type_name == "SOXControl":
            return mock_type_def_control
        return mock_type_def_issue
    schema_builder.get_type_definition = AsyncMock(side_effect=mock_get_def)
    resource_handlers = ResourceHandlers(schema_builder, settings)
    
    print("Testing simplified resource reading (full mode, minified JSON)...")
    print("=" * 70)
    
    # Test 1: Read SOXIssue schema
    print("\nTest 1: Reading SOXIssue schema")
    result1 = await resource_handlers.handle_read_resource({
        "uri": "openpages://schema/SOXIssue"
    })
    content1 = result1['contents'][0]['text']
    schema1 = json.loads(content1)
    
    print(f"  Size: {len(content1)} characters")
    print(f"  Type ID: {schema1.get('type_id')}")
    print(f"  Display Name: {schema1.get('display_name')}")
    print(f"  Field Count: {schema1.get('field_count')}")
    print(f"  Relationship Count: {schema1.get('relationship_count')}")
    
    # Check if JSON is minified (no unnecessary whitespace)
    has_newlines = '\n' in content1
    has_double_spaces = '  ' in content1
    print(f"  Minified: {not has_newlines and not has_double_spaces}")
    
    # Test 2: Verify schema structure
    print("\nTest 2: Verifying schema structure")
    required_keys = ['type_id', 'display_name', 'fields', 'relationship_fields']
    missing_keys = [key for key in required_keys if key not in schema1]
    
    if missing_keys:
        print(f"  MISSING KEYS: {missing_keys}")
    else:
        print(f"  All required keys present: {required_keys}")
    
    # Test 3: Check field details
    print("\nTest 3: Checking field details")
    if schema1.get('fields'):
        first_field = schema1['fields'][0]
        print(f"  First field name: {first_field.get('name')}")
        print(f"  First field type: {first_field.get('data_type')}")
        print(f"  First field has description: {bool(first_field.get('description'))}")
        
        # Check for enum values if field is ENUM_TYPE
        enum_fields = [f for f in schema1['fields'] if f.get('data_type') == 'ENUM_TYPE']
        if enum_fields:
            print(f"  Found {len(enum_fields)} enum fields")
            first_enum = enum_fields[0]
            print(f"  First enum field: {first_enum.get('name')}")
            print(f"  Has enum_values: {bool(first_enum.get('enum_values'))}")
            if first_enum.get('enum_values'):
                print(f"  Enum value count: {len(first_enum['enum_values'])}")
    
    # Test 4: Check relationships
    print("\nTest 4: Checking relationships")
    if schema1.get('relationship_fields'):
        print(f"  Relationship fields: {len(schema1['relationship_fields'])}")
        if schema1['relationship_fields']:
            first_rel = schema1['relationship_fields'][0]
            print(f"  First relationship: {first_rel.get('name')}")
            print(f"  Target type: {first_rel.get('target_type')}")
    
    if schema1.get('hierarchical_relationships'):
        hierarchical_rels = schema1['hierarchical_relationships']
        total_rels = sum(len(types) for types in hierarchical_rels.values()) if isinstance(hierarchical_rels, dict) else 0
        print(f"  Hierarchical relationships: {total_rels}")
        if hierarchical_rels:
            # Print first relationship from grouped format
            for direction, types in hierarchical_rels.items():
                if types:
                    print(f"  First hierarchical: {direction} -> {types[0]}")
                    break
    
    # Test 5: Read another type
    print("\nTest 5: Reading SOXControl schema")
    result2 = await resource_handlers.handle_read_resource({
        "uri": "openpages://schema/SOXControl"
    })
    content2 = result2['contents'][0]['text']
    schema2 = json.loads(content2)
    
    print(f"  Size: {len(content2)} characters")
    print(f"  Type ID: {schema2.get('type_id')}")
    print(f"  Field Count: {schema2.get('field_count')}")
    
    print("\n" + "=" * 70)
    print("All tests completed!")
    print(f"\nCache stats: {await resource_handlers.get_schema_cache_stats()}")


if __name__ == "__main__":
    asyncio.run(test_simple_resource_reading())