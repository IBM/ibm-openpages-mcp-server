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
Authentication Framework for GRC MCP Server

Provides two authentication flows:
- Passthrough (WXO/OP-embedded chat): Pass-through token from context variables
- Fallback (Server credentials): Server-configured credentials
"""

from src.app.auth.errors import PassthroughAuthError
from src.app.auth.service import (
    AuthService,
    AuthResult,
    is_basic_auth_scheme,
)
from src.app.auth.providers import (
    AuthProvider,
    PassthroughTokenProvider,
    ServerCredentialProvider,
)
from src.app.auth.token_validator import PassthroughTokenValidator, TokenValidationError

__all__ = [
    "AuthService",
    "AuthResult",
    "PassthroughAuthError",
    "is_basic_auth_scheme",
    "AuthProvider",
    "PassthroughTokenProvider",
    "ServerCredentialProvider",
    "PassthroughTokenValidator",
    "TokenValidationError",
]
