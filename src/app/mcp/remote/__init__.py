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
Remote MCP Mode Package

This package contains components specific to running the MCP server in remote (HTTP) mode.
Remote mode exposes the MCP server via HTTP endpoints using FastAPI, allowing clients
to connect over the network using JSON-RPC over HTTP.
"""

from .http_router import router
from .server_instance import initialize_server_async, get_server

__all__ = ['router', 'initialize_server_async', 'get_server']