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
Metrics endpoint for Prometheus scraping

This module provides the HTTP endpoint for exposing Prometheus-compatible metrics.
The /metrics endpoint returns metrics in Prometheus text format for scraping by
monitoring systems like Prometheus, Grafana, or other observability tools.

Metrics include:
- HTTP request metrics (count, duration, in-progress)
- Tool execution metrics (count, duration, errors)
- OpenPages API call metrics (count, duration, errors)
- MCP protocol metrics (connections, messages)
"""

from fastapi import APIRouter, Response
from src.app.observability.metrics import get_metrics_output, is_metrics_enabled
from src.app.observability.logger import get_logger

logger = get_logger(__name__)

metrics_router = APIRouter(tags=["metrics"])


@metrics_router.get("/metrics")
async def metrics():
    """
    Prometheus metrics endpoint
    
    Returns metrics in Prometheus text format for scraping by monitoring systems.
    Includes HTTP request metrics, tool execution metrics, OpenPages API metrics,
    and MCP protocol metrics.
    
    Returns:
        Response with Prometheus-formatted metrics or error message
    """
    if not is_metrics_enabled():
        return Response(
            content="Metrics collection is disabled",
            media_type="text/plain",
            status_code=503
        )
    
    try:
        metrics_data, content_type = get_metrics_output()
        return Response(
            content=metrics_data,
            media_type=content_type
        )
    except Exception as e:
        logger.error(f"Failed to generate metrics: {e}", exc_info=True)
        return Response(
            content=f"Error generating metrics: {str(e)}",
            media_type="text/plain",
            status_code=500
        )