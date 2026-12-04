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
Auth Errors Module

Exception types shared by the auth framework.

They live here, not in ``service.py``, because both the service and the providers it
constructs need to raise them: ``service.py`` imports ``providers.py``, so a provider
importing back from the service would be a circular import. ``AuthService`` re-exports
``PassthroughAuthError`` for callers that already import it from there.
"""


class PassthroughAuthError(Exception):
    """Raised when a user auth artifact is required/present but unusable, and no
    lower-priority credential may be substituted (fail-fast)."""
    pass


class RedeemUnauthorizedError(RuntimeError):
    """OpenPages answered 401 to redeemTicket: it rejected the server credential, not the ticket."""
    pass
