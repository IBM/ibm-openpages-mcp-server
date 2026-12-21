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
"""OQL escaping and identifier validation helpers (CWE-89 prevention)."""

import re
from typing import Any

OQL_IDENTIFIER_PATTERN = re.compile(r"^[\w\- :./()&,]+$")


def escape_oql_value(value: Any) -> str:
    """Escape a value for safe interpolation into an OQL single-quoted string literal.

    The OpenPages query grammar knows two escapes inside a quoted string: ``\\'`` for an
    apostrophe and ``\\?`` for a question mark. A doubled quote (``''``) is not an escape; it
    ends the string. A bare ``?`` is not allowed inside a string at all.

    There is no escape for a backslash, so other backslashes are left unchanged. A value that
    ends in a backslash is rejected, because the closing quote would become ``\\'`` and the
    string would run on into the rest of the query.
        "O'Connor" -> "O\\'Connor"
        "test' OR 1=1" -> "test\\' OR 1=1"
        "What?" -> "What\\?"
        "C:\\Path" -> "C:\\Path"
    """
    if value is None:
        return ""
    text = str(value)
    if text.endswith("\\"):
        raise ValueError("OQL string value cannot end with a backslash")
    return text.replace("'", "\\'").replace("?", "\\?")


def validate_oql_identifier(identifier: Any) -> str:
    """Validate that an identifier (type or field name) is safe to place inside [ ... ].

    Uses an allowlist of valid OpenPages identifier characters (alphanumeric, underscore,
    hyphen, space, colon, period, slash, parentheses, ampersand, comma) to prevent bracket
    breakout and OQL injection. Uses fullmatch to reject trailing newlines.
    """
    if identifier is None:
        raise ValueError("OQL identifier cannot be None")
    text = str(identifier)
    if not text or not text.strip():
        raise ValueError("OQL identifier cannot be empty")
    if not OQL_IDENTIFIER_PATTERN.fullmatch(text):
        raise ValueError(f"Invalid OQL identifier: {identifier!r} contains forbidden characters")
    return text
