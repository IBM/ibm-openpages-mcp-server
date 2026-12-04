# (C) Copyright IBM Corp. 2025.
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
OpenPages API Client
Provides functionality to interact with IBM OpenPages REST API
"""

import asyncio
import logging
import base64
import os
import pathlib
import gzip
import time
import json
from typing import Any, Dict, List, Optional, Union
import httpx  # type: ignore
from src.app.auth.providers import OP_TOKEN_TYPE_HEADER
from src.app.config.settings import Settings, settings
from src.app.observability.logger import StructuredLogger, get_logger, log_method_call
from src.app.observability.tracing import (
    start_async_span, set_span_ok, set_span_error, is_tracing_enabled
)
from src.app.observability import metrics as metrics_module
from src.app.mcp.schema_builder import SchemaBuilder
from urllib.parse import urlencode

# Type annotation for better error handling
HTTPXError = httpx.HTTPError

# Rate limiting retry configuration
# GRC_RATE_LIMIT_WINDOW_SECONDS is the fixed window used by the OpenPages GRC
# rate limiter.  The retry logic uses exponential backoff (15 s → 30 s → …)
# but caps the final sleep so that cumulative elapsed time just reaches the
# window boundary — no more.  Sequence: 15 s → 30 s → 15 s = 60 s total.
MAX_RATE_LIMIT_RETRIES = 3
INITIAL_BACKOFF_SECONDS = 15.0
MAX_BACKOFF_SECONDS = 60.0
GRC_RATE_LIMIT_WINDOW_SECONDS = 60.0

def is_ssl_error(error: Exception) -> bool:
    """
    Check if an error is SSL/certificate related
    
    Args:
        error: Exception to check
        
    Returns:
        True if error is SSL-related
    """
    error_str = str(error).lower()
    ssl_indicators = [
        'certificate',
        'ssl',
        'tls',
        'verify failed',
        'certificate_verify_failed',
        'self-signed',
        'hostname mismatch',
        'unable to get local issuer certificate'
    ]
    return any(indicator in error_str for indicator in ssl_indicators)

def get_ssl_error_message(error: Exception, base_url: str) -> str:
    """
    Generate a helpful error message for SSL certificate errors
    
    Args:
        error: The SSL error
        base_url: The OpenPages base URL
        
    Returns:
        Formatted error message with solution
    """
    return (
        f"\n{'='*80}\n"
        f"SSL CERTIFICATE ERROR\n"
        f"{'='*80}\n"
        f"Failed to connect to OpenPages at: {base_url}\n"
        f"Error: {error}\n"
        f"\n"
        f"This typically occurs when:\n"
        f"  1. The server uses a self-signed certificate\n"
        f"  2. The certificate is expired or invalid\n"
        f"  3. The certificate hostname doesn't match the URL\n"
        f"\n"
        f"SOLUTION:\n"
        f"  For development/test environments, you can disable SSL verification:\n"
        f"  1. Add to your .env file: SSL_VERIFY=false\n"
        f"  2. Restart the server\n"
        f"\n"
        f"  WARNING: Only disable SSL verification in non-production environments!\n"
        f"  For production, obtain a valid SSL certificate for your OpenPages server.\n"
        f"{'='*80}\n"
    )

# Configure logging
logger: StructuredLogger = get_logger(__name__)

class OpenPagesClient:
    """Client for interacting with IBM OpenPages API"""
    
    def __init__(self, base_url: str, auth_type: str = "basic", username: Optional[str] = None,
                 password: Optional[str] = None, api_key: Optional[str] = None, authentication_url: Optional[str] = None,
                 custom_settings: Optional[Settings] = None, instance_name: Optional[str] = None):
        """
        Initialize the OpenPages client
        
        Args:
            base_url: Base URL of the OpenPages API
            auth_type: Authentication type, either "basic" or "bearer"
            username: OpenPages username (required if auth_type is "basic" or for CP4D)
            password: OpenPages password (required if auth_type is "basic" or for CP4D)
            api_key: API key for bearer authentication (required if auth_type is "bearer" for IBM Cloud/MCSP)
            authentication_url: Authentication URL for bearer authentication
            custom_settings: Optional custom settings object to use instead of global settings
            instance_name: OpenPages instance name for CP4D deployments (e.g., 'openpagesinstance-with-25')
        """
        # Use provided settings or fall back to global settings
        self.settings = custom_settings if custom_settings else settings
        
        # Validate authentication parameters
        if auth_type.lower() == "basic":
            if not username or not password:
                raise ValueError("Username and password are required for basic authentication")
        elif auth_type.lower() == "bearer":
            if not authentication_url:
                raise ValueError("Authentication URL is required for bearer authentication")
            _settings_obj = custom_settings if custom_settings else self.settings
            if getattr(_settings_obj, "is_cpd_deployment", lambda: False)() is True:
                # CPD service token takes precedence; username/password only needed as fallback.
                from src.app.auth.cpd_service_token import cpd_service_token_available
                if not cpd_service_token_available(_settings_obj) and (not username or not password):
                    raise ValueError("Username and password are required for CPD authentication")
            else:
                # IBM Cloud IAM and MCSP use API key
                if not api_key:
                    raise ValueError("API key is required for bearer authentication (IBM Cloud/MCSP)")
        else:
            raise ValueError("Authentication type must be either 'basic' or 'bearer'")
            
        # Ensure the base URL has the correct protocol
        if base_url and not (base_url.startswith('http://') or base_url.startswith('https://')):
            base_url = 'https://' + base_url
            logger.info(f"Added https:// protocol to base URL: {base_url}")
            
        self.base_url = base_url.rstrip('/')
        logger.info(f"OpenPagesClient initialized with base URL: {self.base_url}")
        
        # Store authentication parameters for later use
        self.auth_type = auth_type.lower()
        self.username = username
        self.password = password
        self.api_key = api_key
        self.authentication_url = authentication_url
        
        # Set initial headers without Authorization
        self.headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        }
        
        # Determine if this is a CPD deployment from the explicit setting
        self.is_cp4d = getattr(self.settings, "is_cpd_deployment", lambda: False)() is True
        
        # Set instance name for CP4D
        self.instance_name = None
        if self.is_cp4d:
            # Use provided instance name, or try to extract from base URL, or use from settings
            if instance_name:
                self.instance_name = instance_name
            elif self.settings.OPENPAGES_INSTANCE_NAME:
                self.instance_name = self.settings.OPENPAGES_INSTANCE_NAME
            else:
                self.instance_name = self._extract_instance_name(base_url)
            logger.info(f"Detected CP4D deployment with instance name: {self.instance_name}")
        
        # Async lock for bearer token operations (prevents concurrent token fetches/refreshes)
        self._auth_lock = asyncio.Lock()

        # Shared httpx client for connection pooling (lazily initialized)
        self._http_client: Optional[httpx.AsyncClient] = None
        self._http_client_lock = asyncio.Lock()

        # For basic auth, we can set the auth header immediately
        if self.auth_type == "basic":
            self.auth_header = self._create_basic_auth_header(username, password)
            self.headers['Authorization'] = self.auth_header
        # For bearer auth, we'll set it later in an async method
    
    def _extract_instance_name(self, base_url: str) -> str:
        """
        Extract OpenPages instance name from the base URL for CP4D deployments.
        
        For CP4D, the base URL typically contains the instance name.
        Example: https://cpd-cpd-instance.apps.example.com
        
        Args:
            base_url: Base URL of the OpenPages API
            
        Returns:
            Instance name extracted from URL, or 'instance' as default
        """
        try:
            # Remove protocol
            url_without_protocol = base_url.replace('https://', '').replace('http://', '')
            
            # Split by dots and hyphens to find instance identifier
            # For CP4D URLs like cpd-cpd-instance.apps.example.com
            # We look for patterns after 'cpd-'
            parts = url_without_protocol.split('.')
            if parts:
                first_part = parts[0]  # e.g., 'cpd-cpd-instance'
                # Remove 'cpd-' prefix if present
                if first_part.startswith('cpd-'):
                    instance_part = first_part[4:]  # Remove 'cpd-' prefix
                    # If it starts with 'cpd-' again, remove that too
                    if instance_part.startswith('cpd-'):
                        instance_part = instance_part[4:]
                    if instance_part:
                        logger.info(f"Extracted instance name: {instance_part}")
                        return instance_part
            
            # Default fallback
            logger.warning(f"Could not extract instance name from URL: {base_url}, using 'instance' as default")
            return 'instance'
        except Exception as e:
            logger.error(f"Error extracting instance name: {e}, using 'instance' as default")
            return 'instance'
    
    def _get_api_path(self, endpoint: str) -> str:
        """
        Get the correct API path based on deployment type (CP4D vs standard).
        
        Args:
            endpoint: The API endpoint (e.g., '/api/v2/query')
            
        Returns:
            Full API path with correct prefix
        """
        if self.is_cp4d:
            # CP4D: Just append -opgrc to base URL, then add the endpoint
            # Base URL already contains the instance path (e.g., /openpages-xxx)
            return f"-opgrc{endpoint}"
        else:
            # Standard OpenPages uses: /opgrc/api/v2/...
            return f"/opgrc{endpoint}"
    
    def _create_basic_auth_header(self, username: Optional[str], password: Optional[str]) -> str:
        """
        Create Basic Auth header
        
        Args:
            username: OpenPages username
            password: OpenPages password
            
        Returns:
            Basic auth header string
        """
        if username is None or password is None:
            raise ValueError("Username and password cannot be None for basic authentication")
        credentials = f"{username}:{password}"
        encoded = base64.b64encode(credentials.encode()).decode()
        return f"Basic {encoded}"
        
    async def _create_bearer_auth_header(self, api_key: Optional[str], authentication_url: Optional[str]) -> str:
        """
        Create Bearer Auth header by fetching a token from IBM Cloud IAM, MCSP, or CP4D
        
        Args:
            api_key: API key for bearer authentication (not used for CP4D)
            authentication_url: URL to use for authentication

        Returns:
            Bearer auth header string
        """
        if authentication_url is None:
            raise ValueError("Authentication URL cannot be None for bearer authentication")

        if getattr(self.settings, "is_cpd_deployment", lambda: False)() is True:
            # CPD service token supplies auth per-request via auth_override;
            # no startup token fetch needed — return "" so initialize_auth() is a no-op.
            from src.app.auth.cpd_service_token import cpd_service_token_available
            if cpd_service_token_available(self.settings):
                logger.info("CPD Zen service token path active — skipping startup token fetch")
                return ""
            # Zen not available: fall back to username/password
            if not self.username or not self.password:
                raise ValueError("Username and password are required for CPD authentication")
            # Pass empty string as api_key for CPD (not used)
            token = await self.fetch_token("", authentication_url)
        else:
            # For IBM Cloud and MCSP, we need an API key
            if api_key is None:
                raise ValueError("API key cannot be None for bearer authentication")
            token = await self.fetch_token(api_key, authentication_url)
            
        if token is None:
            raise ValueError("Failed to obtain token from authentication service")
        return f"Bearer {token}"
    
    def _detect_auth_type(self, authentication_url: str) -> str:
        """
        Detect authentication type based on the authentication URL.
        Delegates to standalone function in token_exchange module.

        Args:
            authentication_url (str): The authentication URL

        Returns:
            str: Either 'ibm_cloud', 'mcsp', or 'cp4d'
        """
        from src.app.auth.token_exchange import detect_auth_type
        return detect_auth_type(authentication_url)
    
    async def fetch_token(self, api_key: str, authentication_url: str) -> Optional[str]:
        """
        Fetch authentication token from IBM Cloud IAM, MCSP, or CP4D service.
        Automatically detects the authentication type based on the URL.
        Delegates to standalone functions in token_exchange module.

        Args:
            api_key (str): The API key to use for authentication (or username:password for CP4D)
            authentication_url (str): The URL to use for authentication

        Returns:
            Optional[str]: The access token if successful, None otherwise
        """
        from src.app.auth.token_exchange import (
            detect_auth_type, fetch_ibm_cloud_token, fetch_mcsp_token, fetch_cp4d_token
        )

        try:
            if getattr(self.settings, "is_cpd_deployment", lambda: False)() is True:
                return await fetch_cp4d_token(
                    self.username, self.password, authentication_url, self.settings.SSL_VERIFY
                )
            else:
                auth_type = detect_auth_type(authentication_url)
                if auth_type == 'ibm_cloud':
                    return await fetch_ibm_cloud_token(api_key, authentication_url)
                else:  # mcsp
                    return await fetch_mcsp_token(api_key, authentication_url)
        except (RuntimeError, Exception) as e:
            logger.error(f"Error fetching token: {e}")
            return None
    
    @log_method_call(level=logging.DEBUG)
    async def initialize_auth(self):
        """
        Initialize authentication asynchronously.
        This must be called before making any API requests when using bearer authentication.
        Uses double-checked locking to prevent concurrent token fetches.
        """
        if self.auth_type == "bearer" and 'Authorization' not in self.headers:
            async with self._auth_lock:
                # Re-check after acquiring lock — another coroutine may have already initialized
                if 'Authorization' not in self.headers:
                    logger.info("Initializing bearer authentication")
                    self.auth_header = await self._create_bearer_auth_header(self.api_key, self.authentication_url)
                    if self.auth_header:
                        self.headers['Authorization'] = self.auth_header
                        logger.info("Bearer authentication initialized successfully")
                    else:
                        logger.info("Bearer authentication deferred to CPD per-request provider")
                else:
                    logger.debug("Auth was initialized by another coroutine while waiting for lock")
        else:
            logger.debug(f"Auth already initialized or using basic auth (type: {self.auth_type})")

    async def _get_request_headers(self, auth_override: Optional[str] = None) -> Dict[str, str]:
        """
        Get headers for an API request, optionally overriding the Authorization header.

        Args:
            auth_override: If provided, replaces the Authorization header for this request.
                          If None, uses the server's configured credentials.
                          A ``LocalModeBearer`` additionally carries an ``op_token_type``
                          attribute, which is emitted as the ``X-OP-Token-Type`` header so
                          OpenPages routes the call to the consumer for that token kind.

        Returns:
            Headers dict for the request
        """
        if auth_override:
            headers = self.headers.copy()
            headers['Authorization'] = auth_override
            # Bearer-carried token kind (see auth.providers.LocalModeBearer). Plain str
            # bearers are IdP-issued, have no such attribute, and are unaffected. Note
            # redeem_ticket passes auth_override=None, so the redeem call never sets this
            # header — it must keep going through the deployment's server-credential path.
            token_type = getattr(auth_override, 'op_token_type', None)
            if token_type:
                headers[OP_TOKEN_TYPE_HEADER] = token_type
            return headers
        else:
            await self.initialize_auth()
            return self.headers.copy()

    def _clear_bearer_token(self):
        """
        Remove the cached bearer token from headers, forcing re-authentication
        on the next request via initialize_auth().
        """
        if 'Authorization' in self.headers and self.auth_type == "bearer":
            del self.headers['Authorization']
            logger.info("Cleared cached bearer token for re-authentication")

    async def _get_http_client(self) -> httpx.AsyncClient:
        """
        Get or lazily create a shared httpx.AsyncClient for connection pooling.
        Uses double-checked locking to avoid creating multiple clients.
        """
        if self._http_client is None:
            async with self._http_client_lock:
                if self._http_client is None:
                    max_connections = getattr(self.settings, 'HTTP_MAX_CONNECTIONS', 20)
                    pool_limits = httpx.Limits(
                        max_connections=max_connections,
                        max_keepalive_connections=max_connections,
                    )
                    self._http_client = httpx.AsyncClient(
                        verify=self.settings.SSL_VERIFY,
                        limits=pool_limits,
                    )
                    logger.debug(f"Created shared httpx.AsyncClient (max_connections={max_connections})")
        return self._http_client

    async def close(self):
        """
        Close the shared httpx client and release resources.
        Should be called during application shutdown.
        """
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
            logger.info("Closed shared httpx.AsyncClient")

    async def _request_with_auth_retry(self, method: str, url: str, auth_override: Optional[str] = None, **kwargs) -> httpx.Response:
        """
        Make an HTTP request with automatic 401 retry for server credentials.

        On a 401 HTTPStatusError when using server credentials (auth_override is None),
        clears the cached bearer token, re-authenticates, and retries once.
        Uses double-checked locking so concurrent 401s collapse into a single token refresh.
        Passthrough tokens (auth_override set) are NOT retried — the caller owns that token.

        Args:
            method: HTTP method (GET, POST, PUT, DELETE)
            url: Full request URL
            auth_override: Optional auth header override for per-request auth
            **kwargs: Additional arguments passed to httpx (json, timeout, params, etc.)

        Returns:
            httpx.Response object
        """
        # Extract operation name from URL for span naming
        # e.g., "/api/v2/query" -> "query", "/api/v2/contents/123" -> "contents"
        path_parts = url.split('/')
        operation = "api_call"
        for i, part in enumerate(path_parts):
            if part == "v2" and i + 1 < len(path_parts):
                operation = path_parts[i + 1].split('?')[0]  # Remove query params
                break
        
        # Build span attributes
        span_attrs: Dict[str, Any] = {}
        if is_tracing_enabled():
            span_attrs = {
                "http.method": method,
                "http.url": url,
                "openpages.operation": operation,
            }
            # Add request body size if present
            if "json" in kwargs:
                import json as json_module
                body_str = json_module.dumps(kwargs["json"])
                span_attrs["http.request.body.size"] = len(body_str)
        
        t_start = time.monotonic()
        async with start_async_span(f"openpages.api.{operation}", attributes=span_attrs) as span:
            try:
                request_headers = await self._get_request_headers(auth_override)
                client = await self._get_http_client()

                # Capture the token used for this attempt so we can detect if another
                # coroutine already refreshed it while we wait on the lock.
                token_before_request = self.headers.get('Authorization')

                try:
                    response = await client.request(method, url, headers=request_headers, **kwargs)
                    response.raise_for_status()
                    
                    # Add response attributes
                    duration_ms = (time.monotonic() - t_start) * 1000
                    if span and is_tracing_enabled():
                        span.set_attribute("http.status_code", response.status_code)
                        span.set_attribute("http.response.body.size", len(response.content))
                        # For query operations, try to extract row count
                        if operation == "query" and response.text:
                            try:
                                response_json = response.json()
                                row_count = len(response_json.get("rows", []))
                                span.set_attribute("openpages.row_count", row_count)
                            except Exception:
                                pass  # Ignore JSON parsing errors
                    
                    set_span_ok(span, duration_ms=duration_ms)
                    
                    # Record metrics
                    if metrics_module.is_metrics_enabled():
                        metrics_module.openpages_api_calls_total.labels(
                            method=method,
                            endpoint=operation,
                            status="success"
                        ).inc()
                        metrics_module.openpages_api_duration_seconds.labels(
                            method=method,
                            endpoint=operation
                        ).observe(duration_ms / 1000.0)
                    
                    return response
                    
                except httpx.HTTPStatusError as e:
                    # Handle 429 Rate Limit errors with exponential backoff
                    if e.response.status_code == 429:
                        retry_after = e.response.headers.get('Retry-After')
                        
                        # Try to parse Retry-After header (can be seconds or HTTP date)
                        backoff_time = INITIAL_BACKOFF_SECONDS
                        if retry_after:
                            try:
                                # Try as integer seconds first
                                backoff_time = float(retry_after)
                            except ValueError:
                                # If not a number, might be HTTP date - use default backoff
                                pass
                        
                        # Implement retry loop with exponential backoff.
                        # Cumulative elapsed time is tracked so the final sleep is
                        # only as long as needed to reach the GRC window boundary —
                        # not a full extra 60 s on top.  e.g. after waiting 45 s
                        # across retries 1 and 2, retry 3 waits only 15 s (60 − 45).
                        cumulative_waited = 0.0
                        for retry_attempt in range(1, MAX_RATE_LIMIT_RETRIES + 1):
                            # Exponential step, capped so we never exceed the window
                            raw_backoff = backoff_time * (2 ** (retry_attempt - 1))
                            # Only wait the remaining window time on the last retry
                            remaining_window = max(0.0, GRC_RATE_LIMIT_WINDOW_SECONDS - cumulative_waited)
                            current_backoff = min(raw_backoff, remaining_window, MAX_BACKOFF_SECONDS)
                            cumulative_waited += current_backoff

                            logger.warning(
                                f"Received 429 Rate Limit for {method} {url}, "
                                f"retry {retry_attempt}/{MAX_RATE_LIMIT_RETRIES} after {current_backoff:.2f}s"
                            )
                            
                            # Add retry event to span
                            if span and is_tracing_enabled():
                                span.add_event("rate_limit_retry", {
                                    "reason": "429_rate_limit",
                                    "retry_attempt": retry_attempt,
                                    "backoff_seconds": current_backoff
                                })
                            
                            # Wait before retrying
                            await asyncio.sleep(current_backoff)
                            
                            try:
                                # Retry the request
                                retry_headers = await self._get_request_headers(auth_override)
                                response = await client.request(method, url, headers=retry_headers, **kwargs)
                                response.raise_for_status()
                                
                                # Success after retry
                                duration_ms = (time.monotonic() - t_start) * 1000
                                logger.info(
                                    f"Successfully retried after 429 error on attempt {retry_attempt}, "
                                    f"total duration: {duration_ms:.2f}ms"
                                )
                                
                                if span and is_tracing_enabled():
                                    span.set_attribute("http.status_code", response.status_code)
                                    span.set_attribute("http.response.body.size", len(response.content))
                                    span.set_attribute("http.retry_count", retry_attempt)
                                    span.set_attribute("http.rate_limit_retries", retry_attempt)
                                
                                set_span_ok(span, duration_ms=duration_ms)
                                
                                # Record metrics after successful retry
                                if metrics_module.is_metrics_enabled():
                                    metrics_module.openpages_api_calls_total.labels(
                                        method=method,
                                        endpoint=operation,
                                        status="success"
                                    ).inc()
                                    metrics_module.openpages_api_duration_seconds.labels(
                                        method=method,
                                        endpoint=operation
                                    ).observe(duration_ms / 1000.0)
                                
                                return response
                                
                            except httpx.HTTPStatusError as retry_error:
                                if retry_error.response.status_code == 429:
                                    # Still getting 429, continue to next retry
                                    if retry_attempt == MAX_RATE_LIMIT_RETRIES:
                                        # Last attempt failed, log and re-raise
                                        logger.error(
                                            f"Rate limit retry exhausted after {MAX_RATE_LIMIT_RETRIES} attempts "
                                            f"for {method} {url}"
                                        )
                                        raise
                                    # Continue to next retry attempt
                                    continue
                                else:
                                    # Different error, re-raise immediately
                                    raise
                    
                    # Handle 401 Unauthorized errors (token refresh)
                    if e.response.status_code == 401 and auth_override is None and self.auth_type == "bearer":
                        logger.warning(f"Received 401 for {method} {url}, attempting token refresh and retry")
                        
                        # Add retry event to span
                        if span and is_tracing_enabled():
                            span.add_event("auth_retry", {
                                "reason": "401_unauthorized",
                                "retry_attempt": 1
                            })
                        
                        async with self._auth_lock:
                            # Double-check: only refresh if the token hasn't already been
                            # refreshed by another coroutine that held the lock before us.
                            if self.headers.get('Authorization') == token_before_request:
                                self._clear_bearer_token()
                                # Inline token fetch instead of calling initialize_auth() to
                                # avoid reentrant lock (asyncio.Lock is not reentrant).
                                self.auth_header = await self._create_bearer_auth_header(
                                    self.api_key, self.authentication_url
                                )
                                if not self.auth_header:
                                    # Empty means CPD service token mode — tokens come via
                                    # auth_override, not cached here. Propagate the 401.
                                    logger.warning("Bearer token refresh returned empty; propagating 401")
                                    raise
                                self.headers['Authorization'] = self.auth_header
                                logger.info("Bearer token refreshed after 401")
                            else:
                                logger.debug("Token already refreshed by another coroutine, skipping re-auth")
                        
                        retry_headers = await self._get_request_headers(auth_override)
                        response = await client.request(method, url, headers=retry_headers, **kwargs)
                        response.raise_for_status()
                        
                        # Add response attributes after retry
                        duration_ms = (time.monotonic() - t_start) * 1000
                        if span and is_tracing_enabled():
                            span.set_attribute("http.status_code", response.status_code)
                            span.set_attribute("http.response.body.size", len(response.content))
                            span.set_attribute("http.retry_count", 1)
                        
                        set_span_ok(span, duration_ms=duration_ms)
                        
                        # Record metrics after retry
                        if metrics_module.is_metrics_enabled():
                            metrics_module.openpages_api_calls_total.labels(
                                method=method,
                                endpoint=operation,
                                status="success"
                            ).inc()
                            metrics_module.openpages_api_duration_seconds.labels(
                                method=method,
                                endpoint=operation
                            ).observe(duration_ms / 1000.0)
                        
                        return response
                    raise
                    
            except Exception as e:
                duration_ms = (time.monotonic() - t_start) * 1000
                if span and is_tracing_enabled():
                    if isinstance(e, httpx.HTTPStatusError):
                        span.set_attribute("http.status_code", e.response.status_code)
                set_span_error(span, e, duration_ms=duration_ms)
                
                # Record error metrics
                if metrics_module.is_metrics_enabled():
                    metrics_module.openpages_api_calls_total.labels(
                        method=method,
                        endpoint=operation,
                        status="error"
                    ).inc()
                    metrics_module.openpages_api_duration_seconds.labels(
                        method=method,
                        endpoint=operation
                    ).observe(duration_ms / 1000.0)
                    error_type = type(e).__name__
                    metrics_module.openpages_api_errors_total.labels(
                        method=method,
                        endpoint=operation,
                        error_type=error_type
                    ).inc()
                
                # Check if this is an SSL certificate error and provide helpful guidance
                if is_ssl_error(e):
                    error_msg = get_ssl_error_message(e, self.base_url)
                    logger.error(error_msg)
                    # Re-raise with the helpful message
                    raise RuntimeError(error_msg) from e
                
                raise

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def query(self, statement: str, offset: int = 0, limit: int = 100, auth_override: Optional[str] = None) -> Dict[str, Any]:
        """
        Execute a query against OpenPages
        
        Args:
            statement: OpenPages query statement
            offset: Result offset
            limit: Maximum number of results
            
        Returns:
            Query results
        """
        logger.info(f"Executing OpenPages query (limit={limit}, offset={offset})")
        logger.debug(f"Query statement: {statement[:100]}..." if len(statement) > 100 else f"Query statement: {statement}")


        # Check if the base URL has a valid protocol
        if not (self.base_url.startswith('http://') or self.base_url.startswith('https://')):
            logger.error(f"Invalid base URL (missing protocol): {self.base_url}")
            # Return a mock empty result instead of raising an error
            return {"rows": []}

        request_body = {
            "statement": statement,
            "offset": offset,
            "max_rows": 500,
            "limit": limit,
            "case_insensitive": False,
            "honor_primary": False
        }

        api_path = self._get_api_path("/api/v2/query")
        full_url = f"{self.base_url}{api_path}"
        logger.info(f"OpenPages API Query Request: {full_url}")
        logger.info(msg=f"Request Body: {request_body}")

        # Use _request_with_auth_retry for reactive 401 handling and auth_override support
        try:
            response = await self._request_with_auth_retry(
                "POST", full_url, auth_override=auth_override, json=request_body, timeout=30.0
            )
            response_json = response.json()
            
            # Always log response type and structure for debugging
            logger.info(f"Query response type: {type(response_json)}")
            if isinstance(response_json, dict):
                logger.info(f"Query response keys: {list(response_json.keys())}")
            elif isinstance(response_json, list):
                logger.info(f"Query response is a list with {len(response_json)} items")
                if response_json:
                    logger.info(f"First item type: {type(response_json[0])}")

            # Log the response, but truncate if too large
            if settings.DEBUG:
                logger.info(f"OpenPages API Query Response Status: {response.status_code}")
                response_str = str(response_json)
                if len(response_str) > 1000:
                    logger.info(f"Response Body (truncated): {response_str[:1000]}...")
                else:
                    logger.info(f"Response Body: {response_json}")

            logger.debug(f"query() completed successfully, returned {len(response_json.get('rows', []))} rows")
            return response_json
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error during query: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            error_message = f"OpenPages API error ({e.response.status_code}): {e.response.text}"
            raise RuntimeError(error_message) from e
        except httpx.RequestError as e:
            logger.error(f"Request error during query: {e}")
            raise RuntimeError(f"Network error during query: {str(e)}") from e

    async def redeem_ticket(self, ticket: str) -> Dict[str, Any]:
        """
        Redeem an embedded-chat auth ticket against OpenPages (auth type 4, internal).

        This is the ONE sanctioned use of the MCP server's own OpenPages server
        credentials for an outbound call: it is an internal MCP→OP call, not a user
        tool call. The OP ``redeemTicket`` endpoint is admin-restricted and is
        **multi-use** — it returns the bound artifact without consuming the ticket,
        so each pod can redeem independently. The ticket stays valid until its bound
        IDP refresh artifact expires.

        The endpoint is served on the OpenPages REST API
        (``/opgrc/api/v2/token/redeemTicket``, via ``_get_api_path``), so it accepts the
        same bearer/basic server credentials the client uses for every other REST call.
        It is issued WITHOUT ``auth_override`` so ``_get_request_headers(None)`` uses
        ``self.headers`` (server credentials). The REST endpoint was chosen over the
        former ``/app/api/chat/redeemTicket`` app-context call (since removed), whose
        interactive SSO rejected the server bearer with a ``/singlesignon.do`` HTML redirect.

        Args:
            ticket: The opaque ticket presented by the embedded chat.

        Returns:
            Minimal redeem response
            ``{"mode": "local"|"access_token"|"isv"|"iam", "refreshArtifact": "..."}``.
            ``local`` is an OpenPages-minted, Liberty-signed user JWT (SaaS); the others
            are IDP-issued and predate it.

        Raises:
            RuntimeError: If the redeem call fails (expired/unknown ticket, network).
        """
        api_path = self._get_api_path("/api/v2/token/redeemTicket")
        full_url = f"{self.base_url}{api_path}"
        # Never log the ticket value itself.
        logger.debug(f"Redeeming embedded-chat ticket at {full_url}")

        try:
            response = await self._request_with_auth_retry(
                "POST", full_url, auth_override=None, json={"ticket": ticket}, timeout=30.0
            )
            response_json = self._parse_redeem_response(response)
            if not isinstance(response_json, dict) or "refreshArtifact" not in response_json:
                raise RuntimeError("redeemTicket response missing 'refreshArtifact'")
            logger.debug(f"Ticket redeemed successfully (mode={response_json.get('mode')})")
            return response_json
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error during redeemTicket: {e.response.status_code}")
            raise RuntimeError(
                f"OpenPages redeemTicket error ({e.response.status_code}): {e.response.text}"
            ) from e
        except httpx.RequestError as e:
            logger.error(f"Request error during redeemTicket: {e}")
            raise RuntimeError(f"Network error during redeemTicket: {str(e)}") from e

    @staticmethod
    def _parse_redeem_response(response: httpx.Response) -> Any:
        """Parse the redeemTicket JSON body, tolerating a gzip-encoded body httpx didn't decode.

        Some OpenPages deployments run a compression filter on the ``/app`` context that gzips the
        response (``Content-Encoding: gzip``, chunked). If the body wasn't transparently decoded,
        decode it here based on the gzip magic bytes. Never logs the token value.
        """
        raw = response.content
        body = raw
        if len(raw) >= 2 and raw[:2] == b"\x1f\x8b":  # gzip magic — httpx didn't decode it
            try:
                body = gzip.decompress(raw)
            except Exception as e:
                logger.warning("redeemTicket gzip decode failed: %s", e)
        try:
            return json.loads(body)
        except Exception as e:
            ce = response.headers.get("content-encoding", "")
            ct = response.headers.get("content-type", "")
            raise RuntimeError(
                f"redeemTicket returned a non-JSON body (status={response.status_code}, "
                f"content-type={ct}, content-encoding={ce}, bytes={len(raw)}): {body[:120]!r}"
            ) from e

    async def get_object_count(
        self,
        object_type: str,
        library_path: Optional[str] = None,
        auth_override: Optional[str] = None,
        filter_field: Optional[Union[str, List[str]]] = None,
        filter_value: Optional[Union[str, List[str]]] = None
    ) -> int:
        """
        Get the total count of objects of a specific type, optionally filtered.
        
        Args:
            object_type: The OpenPages object type (e.g., 'SOXRisk', 'Control', 'Issue')
            auth_override: Optional authentication token override
            filter_field: Optional field name(s) to filter by. Can be:
                - Single string: 'watsonx-risk:Type'
                - List of strings: ['watsonx-risk:Type', 'Status']
            filter_value: Optional value(s) to filter by. Can be:
                - Single string: 'Operational'
                - List of strings: ['Operational', 'Active']
                Must match the length of filter_field if both are lists.
            
        Returns:
            Total number of objects matching the criteria
            
        Raises:
            ValueError: If object_type is empty, or if filter_field and filter_value
                       lists have mismatched lengths
            
        Examples:
            # Count all SOXRisk objects
            count = await client.get_object_count('SOXRisk')
            
            # Count with single filter
            count = await client.get_object_count(
                'SOXRisk',
                filter_field='watsonx-risk:Type',
                filter_value='Operational'
            )
            
            # Count with multiple filters (AND condition)
            count = await client.get_object_count(
                'SOXRisk',
                filter_field=['watsonx-risk:Type', 'Status'],
                filter_value=['Operational', 'Active']
            )
        """
        # Validate object_type
        if not object_type or not object_type.strip():
            raise ValueError("object_type cannot be empty")
        
        # Normalize filter_field and filter_value to lists
        filter_fields: List[str] = []
        filter_values: List[str] = []
        
        if filter_field is not None and filter_value is not None:
            # Convert to lists if they're strings
            if isinstance(filter_field, str):
                filter_fields = [filter_field]
            else:
                filter_fields = list(filter_field)
            
            if isinstance(filter_value, str):
                filter_values = [filter_value]
            else:
                filter_values = list(filter_value)
            
            # Validate that both lists have the same length
            if len(filter_fields) != len(filter_values):
                raise ValueError(
                    f"filter_field and filter_value must have the same length. "
                    f"Got {len(filter_fields)} fields and {len(filter_values)} values."
                )
        
        try:
            logger.info(
                f"Getting count for {object_type}",
                extra={
                    "object_type": object_type,
                    "filter_fields": filter_fields,
                    "filter_values": filter_values,
                    "filter_count": len(filter_fields)
                }
            )
            
            # Build COUNT query
            statement = f"SELECT COUNT(*) FROM [{object_type}]"
            
            # Add filters if provided
            if (filter_fields and filter_values) or (library_path):
                conditions = []
                for field, value in zip(filter_fields, filter_values):
                    # Escape single quotes in value to prevent SQL injection
                    escaped_value = value.replace("'", "''")
                    conditions.append(f"[{field}] = '{escaped_value}'")
                
                if library_path:
                    conditions.append(f" [Location] LIKE '{library_path}%' ")
                
                statement += " WHERE " + " AND ".join(conditions)
            
            result = await self.query(
                statement,
                offset=0,
                limit=1,
                auth_override=auth_override
            )
            
            # Extract count from result
            rows = result.get("rows", [])
            if rows and len(rows) > 0:
                fields = rows[0].get('fields', [])
                if fields and len(fields) > 0:
                    count = fields[0].get('value', 0)
                    logger.info(
                        f"Found {count} {object_type} objects",
                        extra={
                            "object_type": object_type,
                            "count": count,
                            "filtered": bool(filter_fields),
                            "filter_count": len(filter_fields)
                        }
                    )
                    return int(count)
            
            logger.warning(
                f"Could not determine count for {object_type}, returning 0",
                extra={"object_type": object_type}
            )
            return 0
            
        except Exception as e:
            logger.error(
                f"Failed to get count for {object_type}: {e}",
                exc_info=True,
                extra={
                    "object_type": object_type,
                    "filter_fields": filter_fields if 'filter_fields' in locals() else None
                }
            )
            # Return 0 on error, caller can handle appropriately
            return 0

    async def fetch_all_business_entities(
        self,
        tenant_id: str,
        business_entity_type: str = "SOXBusEntity",
        page_size: int = 300,
        auth_override: Optional[str] = None
    ) -> List[Dict[str, str]]:
        """Fetch ALL business entities from OpenPages with automatic pagination.
        
        This method queries OpenPages for business entities (SOXBusEntity objects)
        that the user has access to, following pagination links until all pages
        are fetched. These business entity IDs are then used to filter similarity
        search results in Redis.
        
        Args:
            tenant_id: Tenant ID to filter by
            business_entity_type: OpenPages object type to query (default: "SOXBusEntity")
            page_size: Records per page (default: 300)
            auth_override: Optional auth header override
        
        Returns:
            List of dicts with 'id' and 'name' keys
            Example: [{"id": "2005", "name": "Library"}, {"id": "2007", "name": "RCM"}]
        """
        query = f"SELECT [Resource ID], [Name] FROM [{business_entity_type}]"
        # Note: tenant_id is part of the URL, not a queryable field in OpenPages
        # The connection is already scoped to the tenant via the base URL
        
        all_entities = []
        skip_count = 0
        
        logger.info(f"Fetching business entities (tenant scoped via URL: {tenant_id})")
        
        while True:
            # Fetch one page
            result = await self.query(
                statement=query,
                offset=skip_count,
                limit=page_size,
                auth_override=auth_override
            )
            
            # Debug: log the result type and structure
            logger.debug(f"Query result type: {type(result)}")
            if isinstance(result, dict):
                logger.debug(f"Query result keys: {result.keys()}")
            
            # Extract records from rows
            if not isinstance(result, dict):
                logger.error(f"Expected dict from query, got {type(result)}: {result}")
                raise ValueError(f"Query returned unexpected type: {type(result)}")
            
            rows = result.get("rows", [])
            logger.info(f"Found {len(rows)} rows in response")
            
            if rows:
                logger.debug(f"First row type: {type(rows[0])}")
                logger.debug(f"First row content: {rows[0]}")
            
            for idx, row in enumerate(rows):
                if not isinstance(row, dict):
                    logger.warning(f"Row {idx} is not a dict: {type(row)}, content: {row}")
                    continue
                
                logger.debug(f"Row {idx} keys: {row.keys()}")
                fields = row.get("fields", {})
                logger.debug(f"Fields type: {type(fields)}, content: {fields}")
                
                if isinstance(fields, dict):
                    field_list = fields.get("field", [])
                elif isinstance(fields, list):
                    field_list = fields
                else:
                    logger.warning(f"Unexpected fields type: {type(fields)}")
                    continue
                
                field_dict = {}
                for f in field_list:
                    if isinstance(f, dict):
                        field_dict[f.get("name", "")] = f.get("value", "")
                
                all_entities.append({
                    "id": str(field_dict.get("Resource ID", "")),
                    "name": str(field_dict.get("Name", ""))
                })
            
            # Check for next page
            links = result.get("links", [])
            next_link = next((l for l in links if l.get("rel") == "next"), None)
            
            if not next_link:
                break  # No more pages
            
            # Extract skip_count from next link URL
            import re
            match = re.search(r'skipCount=(\d+)', next_link["href"])
            if match:
                skip_count = int(match.group(1))
            else:
                # Fallback: increment by page_size
                skip_count += page_size
            
            logger.info(f"Pagination: fetched {len(rows)} rows, total so far: {len(all_entities)}")
        
        logger.info(f"Completed pagination: fetched {len(all_entities)} total business entities")
        return all_entities
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def get_content(self, resource_id: str, auth_override: Optional[str] = None) -> Dict[str, Any]:
        """
        Get content by resource ID

        Args:
            resource_id: Resource ID of the content
            auth_override: Optional auth header override for per-request auth

        Returns:
            Content data
        """
        logger.info(f"Getting content for resource ID: {resource_id}")


        api_path = self._get_api_path(f"/api/v2/contents/{resource_id}")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Get Content Request: {url}")

        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            response_json = response.json()

            # Log the response, but truncate if too large
            if settings.DEBUG:
                logger.info(f"OpenPages API Get Content Response Status: {response.status_code}")
                response_str = str(response_json)
                if len(response_str) > 1000:
                    logger.info(f"Response Body (truncated): {response_str[:1000]}...")
                else:
                    logger.info(f"Response Body: {response_json}")

            return response_json
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error getting content: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            raise
        except httpx.RequestError as e:
            logger.error(f"Request error getting content: {e}")
            raise
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def create_content(self, content_data: Dict[str, Any], auth_override: Optional[str] = None) -> Dict[str, Any]:
        """
        Create new content in OpenPages

        Args:
            content_data: Content data to create
            auth_override: Optional auth header override for per-request auth

        Returns:
            Created content data
        """
        logger.info(f"Creating content of type: {content_data.get('type_definition_id', 'unknown')}")

        api_path = self._get_api_path("/api/v2/contents")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Create Content Request: {url}")
        logger.debug(f"Request Body: {content_data}")
        try:
            response = await self._request_with_auth_retry(
                "POST", url, auth_override=auth_override, json=content_data, timeout=30.0
            )
            response_json = response.json()

            # Log the response, but truncate if too large
            if settings.DEBUG:
                logger.info(f"OpenPages API Create Content Response Status: {response.status_code}")
                response_str = str(response_json)
                if len(response_str) > 1000:
                    logger.info(f"Response Body (truncated): {response_str[:1000]}...")
                else:
                    logger.info(f"Response Body: {response_json}")

            return response_json
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error creating content: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            raise
        except httpx.RequestError as e:
            logger.error(f"Request error creating content: {e}")
            raise
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def update_content(self, resource_id: str, content_data: Dict[str, Any], auth_override: Optional[str] = None) -> Dict[str, Any]:
        """
        Update existing content in OpenPages

        Args:
            resource_id: Resource ID of the content to update
            content_data: Updated content data
            auth_override: Optional auth header override for per-request auth

        Returns:
            Updated content data
        """
        logger.info(f"Updating content: {resource_id} (type: {content_data.get('type_definition_id', 'unknown')})")


        api_path = self._get_api_path(f"/api/v2/contents/{resource_id}")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Update Content Request: {url}")
        logger.debug(f"Request Body: {content_data}")

        try:
            response = await self._request_with_auth_retry(
                "PUT", url, auth_override=auth_override, json=content_data, timeout=30.0
            )
            response_json = response.json()

            # Log the response, but truncate if too large
            if settings.DEBUG:
                logger.info(f"OpenPages API Update Content Response Status: {response.status_code}")
                response_str = str(response_json)
                if len(response_str) > 1000:
                    logger.info(f"Response Body (truncated): {response_str[:1000]}...")
                else:
                    logger.info(f"Response Body: {response_json}")

            return response_json
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error updating content: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            raise
        except httpx.RequestError as e:
            logger.error(f"Request error updating content: {e}")
            raise
    
    @log_method_call(log_args=False, level=logging.DEBUG)
    async def bulk_update_contents(
        self,
        objects: List[Dict[str, Any]],
        auth_override: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Update multiple content objects in a single API call.

        Uses POST /api/v2/contents/bulk with a ``create_objects`` payload.
        Update-by-ID is expressed by setting the ``path`` field of each entry
        to the existing object's resource ID — the API updates the object rather
        than creating a duplicate (keys: ``path``, ``type_definition_id``,
        ``description``, ``fields``).

        Args:
            objects: List of object dicts to update in bulk.
            auth_override: Optional auth header override for per-request auth.

        Returns:
            Response JSON from the bulk endpoint, or an empty dict on an
            empty response body.
        """
        logger.info(f"Bulk-updating {len(objects)} content object(s)")

        api_path = self._get_api_path("/api/v2/contents/bulk")
        url = f"{self.base_url}{api_path}"
        payload = {"create_objects": objects}

        logger.debug(f"OpenPages API Bulk Update Content Request: {url}")

        timeout = getattr(self.settings, "RISK_BULK_TIMEOUT", 300.0)

        try:
            response = await self._request_with_auth_retry(
                "POST", url, auth_override=auth_override, json=payload, timeout=timeout
            )
            response_json = response.json() if response.text else {}

            if settings.DEBUG:
                logger.debug(f"OpenPages API Bulk Update Content Response Status: {response.status_code}")
                response_str = str(response_json)
                if len(response_str) > 1000:
                    logger.debug(f"Response Body (truncated): {response_str[:1000]}...")
                else:
                    logger.debug(f"Response Body: {response_json}")

            return response_json
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error in bulk update: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            raise
        except httpx.RequestError as e:
            logger.error(f"Request error in bulk update: {e}")
            raise

    async def get_current_user(self, auth_override: Optional[str] = None) -> Optional[str]:
        """
        Get the current authenticated user's information

        Args:
            auth_override: Optional auth header override for per-request auth

        Returns:
            Username of the current user
        """
        logger.info("Getting current user from OpenPages")
        try:
            # Double-check that the base URL has the correct protocol
            if not (self.base_url.startswith('http://') or self.base_url.startswith('https://')):
                logger.error(f"Base URL missing protocol: {self.base_url}")
                return "admin"  # Return a default user if URL is invalid

            # Query for current user
            query = "SELECT [Name] FROM [User] WHERE [Name] IS NOT NULL LIMIT 1"
            logger.info(f"Current user query: {query}")

            result = await self.query(query, auth_override=auth_override)
            
            if result.get('rows'):
                username = result['rows'][0]['fields'][0]['value']
                logger.info(f"Current user: {username}")
                return username
            else:
                logger.warning("No user found in query result")
                return "admin"  # Return a default user if no user found
        except Exception as e:
            logger.error(f"Failed to get current user: {e}")
            if hasattr(e, '__traceback__'):
                import traceback
                logger.error(f"Traceback: {traceback.format_exc()}")
            return "admin"  # Return a default user on error
    async def check_effective_permissions(
        self,
        object_id: str,
        username: Optional[str] = None,
        auth_override: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Check effective permissions for a user on a specific object.
        
        This API takes into consideration both the permissions in the role template
        and the security rules. The API automatically uses the authenticated user from
        the bearer token, so no username parameter is needed.
        
        Args:
            object_id: The ID of the object to check permissions for
            username: DEPRECATED - Not used. The API uses the authenticated user from the bearer token.
            auth_override: Optional auth header override for per-request auth
        
        Returns:
            Dictionary containing permission information:
            {
                "folder_id": "<objectID>",
                "security_principal": "<user_id>",
                "can_read": bool,
                "can_write": bool,
                "can_delete": bool,
                "can_associate": bool
            }
        
        Raises:
            httpx.HTTPStatusError: If the API request fails
            httpx.RequestError: If there's a network error
        """
        # Build the API path - no user parameter needed, uses authenticated user from token
        api_path = self._get_api_path(f"/api/v2/contents/{object_id}/permissions/effective")
        url = f"{self.base_url}{api_path}"
        
        logger.info(f"Checking effective permissions for object {object_id} (using authenticated user from bearer token)")
        logger.debug(f"OpenPages API Check Permissions Request: {url}")
        
        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            response_json = response.json()
            
            # Log the response
            if settings.DEBUG:
                logger.info(f"OpenPages API Check Permissions Response Status: {response.status_code}")
                logger.info(f"Response Body: {response_json}")
            
            return response_json
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error checking permissions: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            raise
        except httpx.RequestError as e:
            logger.error(f"Request error checking permissions: {e}")
            raise
    
    
    
    async def check_allowed_to_create_types(
        self,
        types: Optional[str] = None,
        user: Optional[str] = None,
        auth_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Check whether the authenticated user (or the specified user) is allowed to
        create objects of the given GRC type(s).

        Calls:  GET /api/v2/contents/permissions/allowedtocreatetypes
                    ?user=<user>          (omitted when None → current user)
                    &types=<types>        (omitted when None → all types returned)

        Args:
            types: Comma-separated type names or IDs to check (e.g. ``"SOXRisk"``).
                   Defaults to ``None``, which returns all types the user can create.
            user:  Username to check. Defaults to ``None``, which checks the current
                   authenticated user (derived from the bearer token).
            auth_override: Optional per-request auth header.

        Returns:
            The raw JSON response from OpenPages::

                {
                    "allowedtocreatetypes": ["SOXTask", "Waiver", ...]
                }

            The value is a list of type name strings the user may create.
            If the user cannot create any of the requested type(s) the list
            will not contain them.

        Raises:
            httpx.HTTPStatusError: If the API request fails.
            httpx.RequestError:    If there is a network error.
        """
        params: Dict[str, str] = {}
        if user is not None:
            params["user"] = user
        if types is not None:
            params["types"] = types
        
        endpoint = "/api/v2/contents/permissions/allowedtocreatetypes"
        if params:
            endpoint = f"{endpoint}?{urlencode(params)}"

        api_path = self._get_api_path(endpoint)
        url = f"{self.base_url}{api_path}"

        logger.info(f"Checking allowed-to-create-types (types={types!r}, user={user!r})")
        logger.debug(f"OpenPages API Allowed-to-create-types Request: {url}")

        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            response_json = response.json()

            if settings.DEBUG:
                logger.debug(f"OpenPages API Allowed-to-create-types Response: {response_json}")

            return response_json
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error checking allowed-to-create-types: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            raise
        except httpx.RequestError as e:
            logger.error(f"Request error checking allowed-to-create-types: {e}")
            raise

    async def get_type_definition(self, type_name: str, auth_override: Optional[str] = None) -> Dict[str, Any]:
        """
        Get type definition information from OpenPages

        Args:
            type_name: Name of the type to retrieve (e.g., 'SOXIssue')
            auth_override: Optional auth header override for per-request auth

        Returns:
            Type definition data including field definitions
        """
        
        api_path = self._get_api_path(f"/api/v2/types/{type_name}")
        url = f"{self.base_url}{api_path}"
        logger.info(f"OpenPages API Get Type Definition Request: {url}")

        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            response_json = response.json()

            # Log the response, but truncate if too large
            if settings.DEBUG:
                logger.info(f"OpenPages API Get Type Definition Response Status: {response.status_code}")
                response_str = str(response_json)
                if len(response_str) > 1000:
                    logger.info(f"Response Body (truncated): {response_str[:1000]}...")
                else:
                    logger.info(f"Response Body: {response_json}")

            return response_json
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error getting type definition: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            raise
        except httpx.RequestError as e:
            logger.error(f"Request error getting type definition: {e}")
            raise

    async def verify_access(self, auth_override: Optional[str] = None) -> bool:
        """Connect-time authorization probe against OpenPages.

        Makes a real GET /api/v2/types and returns True on HTTP 2xx. Unlike
        get_all_object_types (which swallows errors and returns []), this re-raises
        so the caller can distinguish an auth rejection from an upstream failure.

        Args:
            auth_override: Full "Bearer <jwt>" header value, or None to use server creds.

        Returns:
            True if OpenPages returned 2xx.

        Raises:
            httpx.HTTPStatusError: non-2xx response (e.g. 401/403/5xx; has .response.status_code).
            httpx.RequestError: network/connection/timeout failure.
        """
        # Minimal payload: no field defs or localized labels — fastest possible probe.
        api_path = self._get_api_path(
            "/api/v2/types?include_field_definitions=false&include_localized_labels=false"
        )
        url = f"{self.base_url}{api_path}"
        # Log URL/status only — never the token, headers, or response body.
        logger.info(f"Connect-time access verification: GET {url}")
        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            return 200 <= response.status_code < 300
        except httpx.HTTPStatusError as e:
            logger.warning(
                f"Connect-time verification rejected by OpenPages (status {e.response.status_code})"
            )
            raise
        except httpx.RequestError as e:
            logger.warning(f"Connect-time verification network error: {type(e).__name__}")
            raise

    async def get_all_object_types(
        self,
        auth_override: Optional[str] = None,
        include_associations: bool = True
    ) -> List[str] | Dict[str, Any]:
        """
        Get all available object types from OpenPages using the REST API
        
        Args:
            auth_override: Optional auth header override for per-request auth
            include_associations: If True (default), attempts to fetch types with association metadata
                                 using the new OpenPages API feature. Falls back to type names only
                                 if the API doesn't support this feature.
            
        Returns:
            If include_associations=True and API supports it:
                Dict with 'types' array containing type objects with associations
            Otherwise:
                List of object type names (e.g., ['SOXIssue', 'SOXControl', ...])
        """
        try:
            # Build query parameters - try with associations first if requested
            params = "include_field_definitions=false&include_localized_labels=false"
            if include_associations:
                params += "&include_association=true"
            
            api_path = self._get_api_path(f"/api/v2/types?{params}")
            url = f"{self.base_url}{api_path}"
            logger.info(f"OpenPages API Get All Types Request: {url}")
            
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            response_json = response.json()
            
            # The API returns a dict with 'types' array containing type objects
            types_array = response_json.get('types', [])
            
            if include_associations and isinstance(types_array, list):
                # Check if any type has associations (indicates new API feature support)
                has_associations = any(
                    isinstance(t, dict) and 'associations' in t and t['associations']
                    for t in types_array
                )
                
                if has_associations:
                    logger.info(
                        f"Found {len(types_array)} object types with association metadata "
                        f"(new API feature supported)"
                    )
                    # Return full response with associations for optimization
                    return response_json
                else:
                    logger.info(
                        f"API does not support include_association parameter or no associations found, "
                        f"returning type names only"
                    )
            
            # Extract type names (default behavior or fallback when associations not supported)
            type_names = []
            if isinstance(types_array, list):
                for type_obj in types_array:
                    type_name = type_obj.get('name')
                    if type_name:
                        type_names.append(type_name)
            
            logger.info(f"Found {len(type_names)} object types in OpenPages")
            return sorted(type_names)  # Return sorted list for consistency
            
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error getting all object types: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            return []
        except httpx.RequestError as e:
            logger.error(f"Request error getting all object types: {e}")
            return []
        except Exception as e:
            logger.error(f"Failed to get all object types: {e}")
            if hasattr(e, '__traceback__'):
                import traceback
                logger.error(f"Traceback: {traceback.format_exc()}")
            return []
    
    async def get_type_associations(self, type_name: str, auth_override: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Get type association information from OpenPages, filtered to only enabled associations

        Args:
            type_name: Name of the type to retrieve associations for (e.g., 'SOXIssue')
            auth_override: Optional auth header override for per-request auth

        Returns:
            List of enabled association objects with name, localized_label, and relationship fields
        """
        
        api_path = self._get_api_path(f"/api/v2/types/{type_name}/associations?includeLocalizedLabels=false")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"Fetching type associations from: {url}")

        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            response_json = response.json()
            
            # Log the response in debug mode only
            if settings.DEBUG:
                logger.debug(f"Type associations response status: {response.status_code}")
                response_str = str(response_json)
                if len(response_str) > 1000:
                    logger.debug(f"Response body (truncated): {response_str[:1000]}...")
                else:
                    logger.debug(f"Response body: {response_json}")
            
            # Extract associations array from response
            # Current API returns: {"associations": [...]}
            if isinstance(response_json, dict) and 'associations' in response_json:
                all_associations = response_json['associations']
            elif isinstance(response_json, list):
                # Defensive fallback: handle direct array response (edge case)
                logger.warning(f"Unexpected direct array response for {type_name} associations")
                all_associations = response_json
            else:
                all_associations = []
            
            logger.info(f"Received {len(all_associations)} total associations for {type_name}")
            if all_associations and len(all_associations) > 0:
                # Log first association for debugging
                logger.debug(f"First association sample: {all_associations[0]}")
            
            # Filter to only enabled associations
            # Default to True for backward compatibility with APIs that don't return is_enabled field
            enabled_associations = [
                assoc for assoc in all_associations
                if isinstance(assoc, dict) and assoc.get('is_enabled', True)
            ]
            
            if len(all_associations) != len(enabled_associations):
                logger.debug(
                    f"Filtered associations for {type_name}: "
                    f"{len(enabled_associations)} enabled out of {len(all_associations)} total"
                )
            else:
                logger.debug(f"All {len(enabled_associations)} associations are enabled for {type_name}")
            
            return enabled_associations
        except httpx.HTTPStatusError as e:
            # This exception has response attribute
            logger.error(f"HTTP status error getting type associations: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            # Return empty list on error rather than raising
            return []
        except httpx.RequestError as e:
            # Network-related errors
            logger.error(f"Request error getting type associations: {e}")
            # Return empty list on error rather than raising
            return []
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def get_username_by_email(self, email: str, auth_override: Optional[str] = None) -> Optional[str]:
        """
        Get username by email using SCIM Users API

        Args:
            email: Email address of the user
            auth_override: Optional auth header override for per-request auth

        Returns:
            Username if found, None otherwise
        """
        logger.info(f"Getting username for email: {email}")


        # URL encode the filter parameter
        import urllib.parse
        filter_param = f'emails eq "{email}"'
        encoded_filter = urllib.parse.quote(filter_param)

        api_path = self._get_api_path(f"/api/v2/scim/Users?filter={encoded_filter}")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages SCIM Users API Request: {url}")

        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            response_json = response.json()

            # Log the response
            if settings.DEBUG:
                logger.info(f"OpenPages SCIM Users API Response Status: {response.status_code}")
                response_str = str(response_json)
                if len(response_str) > 1000:
                    logger.info(f"Response Body (truncated): {response_str[:1000]}...")
                else:
                    logger.info(f"Response Body: {response_json}")

            # Extract username from response
            resources = response_json.get('Resources', [])
            if resources and len(resources) > 0:
                user = resources[0]
                username = user.get('userName')
                logger.info(f"Resolved email {email} to username: {username}")
                return username
            else:
                logger.warning(f"No user found with email: {email}")
                return None
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error getting username by email: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            return None
        except httpx.RequestError as e:
            logger.error(f"Request error getting username by email: {e}")
            return None

    @log_method_call(log_args=True, level=logging.DEBUG)
    async def delete_content(
        self,
        resource_id: str,
        auth_override: Optional[str] = None,
        ai_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Delete content from OpenPages

        Args:
            resource_id: Resource ID of the content to delete
            auth_override: Optional auth header override for per-request auth
            ai_context: Optional resolved AI provenance object. Sent as the DELETE
                request body, which is how DELETE /v2/contents/{id} accepts it
                (see backlog #61914). Omitted entirely when None so an unaudited
                delete goes out with no body at all, exactly as before.

        Returns:
            Response data from the delete operation
        """
        logger.info(f"Deleting content: {resource_id}")
        
        api_path = self._get_api_path(f"/api/v2/contents/{resource_id}")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Delete Content Request: {url}")

        request_kwargs: Dict[str, Any] = {}
        if ai_context:
            request_kwargs["json"] = {"ai_context": ai_context}

        try:
            response = await self._request_with_auth_retry(
                "DELETE", url, auth_override=auth_override, timeout=30.0, **request_kwargs
            )

            # For DELETE operations, the response might be empty
            if response.text:
                response_json = response.json()
            else:
                response_json = {"status": "success", "message": "Content deleted successfully"}

            # Log the response
            if self.settings.DEBUG:
                logger.info(f"OpenPages API Delete Content Response Status: {response.status_code}")
                if response.text:
                    response_str = str(response_json)
                    if len(response_str) > 1000:
                        logger.info(f"Response Body (truncated): {response_str[:1000]}...")
                    else:
                        logger.info(f"Response Body: {response_json}")
                else:
                    logger.info("Response Body: Empty (successful deletion)")

            return response_json
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error deleting content: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            raise
        except httpx.RequestError as e:
            logger.error(f"Request error deleting content: {e}")
            raise
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def copy_content(
        self,
        parent_id: str,
        object_ids_to_copy: List[str],
        options: Optional[Dict[str, Any]] = None,
        auth_override: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Copy objects in OpenPages to a specified parent
        
        Uses: PUT /v2/contents/{parent_id}/action/copy
        
        Args:
            parent_id: Resource ID of the parent object where content will be copied
            object_ids_to_copy: List of resource IDs to copy
            options: Optional dictionary containing copy options:
                - include_children: Whether to include child objects (default: True)
                - conflict_behavior: How to handle conflicts - "createcopyof" or other values
                - type_definitions: List of type definitions to include (e.g., ["SOXRisk", "SOXControl"])
                - type_associations: List of type association mappings with parent_object_type and child_object_type
                - auto_name_children: Whether to automatically name children (default: True)
            auth_override: Optional auth header override for per-request auth
            
        Returns:
            Response data from the copy operation
            
        Raises:
            ValueError: If parent_id is None or empty, or if object_ids_to_copy is None or empty
        """
        # Validate required arguments
        if not parent_id:
            raise ValueError("parent_id cannot be None or empty")
        if not object_ids_to_copy:
            raise ValueError("object_ids_to_copy cannot be None or empty")
        
        logger.info(f"Copying {len(object_ids_to_copy)} object(s) to parent: {parent_id}")
        
        api_path = self._get_api_path(f"/api/v2/contents/{parent_id}/action/copy")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Copy Content Request: {url}")
        
        # Prepare the request payload
        payload: Dict[str, Any] = {
            "ids": object_ids_to_copy
        }
        
        # Add options if provided, otherwise use defaults
        if options:
            payload["options"] = options
        else:
            # Default options
            payload["options"] = {
                "include_children": True,
                "conflict_behavior": "createcopyof",
                "auto_name_children": True
            }
        
        logger.debug(f"Copy payload: {payload}")
        
        try:
            # Timeout is configurable via RISK_COPY_TIMEOUT (default 300s) to accommodate
            # single-shot payloads that may contain many risks.
            timeout = getattr(self.settings, "RISK_COPY_TIMEOUT", 300.0)
            response = await self._request_with_auth_retry(
                "PUT", url, auth_override=auth_override, json=payload, timeout=timeout
            )
            
            # Parse response
            if response.text:
                response_json = response.json()
            else:
                response_json = {
                    "status": "success",
                    "message": f"Successfully copied {len(object_ids_to_copy)} object(s) to parent {parent_id}"
                }
            
            # Log the response
            if self.settings.DEBUG:
                logger.info(f"OpenPages API Copy Content Response Status: {response.status_code}")
                if response.text:
                    response_str = str(response_json)
                    if len(response_str) > 1000:
                        logger.info(f"Response Body (truncated): {response_str[:1000]}...")
                    else:
                        logger.info(f"Response Body: {response_json}")
                else:
                    logger.info("Response Body: Empty (successful copy)")
            
            logger.info(f"Successfully copied {len(object_ids_to_copy)} object(s) to parent {parent_id}")
            return response_json
            
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error copying content: {e}")
            logger.error(f"Response status: {e.response.status_code}")
            logger.error(f"Response body: {e.response.text}")
            raise
        except httpx.RequestError as e:
            logger.error(f"Request error copying content: {e}")
            raise
    
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def add_associations(self, resource_id: str, associations: List[Dict[str, Any]], auth_override: Optional[str] = None) -> Dict[str, Any]:
        """
        Add associations to an object in OpenPages using the dedicated associations API
        
        Uses: POST /v2/contents/{id}/associations
        
        Args:
            resource_id: Resource ID of the source object
            associations: List of association dictionaries, each containing:
                - relationship_type: Type of relationship (e.g., "Parent", "Child", "Sibling", "Peer")
                - target_id: Resource ID of the target object
            auth_override: Optional authentication token to use instead of the default
                
        Returns:
            Response data from the association operation
        """
        logger.info(f"Adding {len(associations)} association(s) to resource: {resource_id}")
        
        
        api_path = self._get_api_path(f"/api/v2/contents/{resource_id}/associations")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Add Associations Request: {url}")
        
        # Validate associations
        valid_associations = []
        for assoc in associations:
            relationship_type = assoc.get("relationship_type", "")
            target_id = assoc.get("target_id", "")
            
            if not target_id:
                logger.warning(f"Skipping association without target_id: {assoc}")
                continue
            
            if not relationship_type:
                logger.warning(f"Skipping association without relationship_type: {assoc}")
                continue
            
            valid_associations.append({
                "relationship_type": relationship_type,
                "target_id": target_id
            })
        
        if not valid_associations:
            logger.warning("No valid associations to add")
            return {"status": "no_associations", "message": "No valid associations provided"}
        
        logger.info(f"Adding {len(valid_associations)} association(s) to object {resource_id}")
        
        # Use SSL verification setting from config
        if not self.settings.SSL_VERIFY:
            logger.warning("SSL verification is disabled. This is not recommended for production environments.")
        
        # Prepare all associations in a single payload
        # API accepts multiple associations in one request
        associations_array = []
        for assoc in valid_associations:
            relationship_type = assoc["relationship_type"]
            target_id = assoc["target_id"]
            associations_array.append({
                "id": target_id,
                "type": relationship_type.lower()  # Convert to lowercase (parent, child, etc.)
            })
            logger.debug(f"Preparing {relationship_type} association to {target_id}")
        
        # Create payload with all associations
        association_payload = {
            "associations": associations_array
        }
        
        if self.settings.DEBUG:
            logger.debug(f"Association payload: {association_payload}")
        
        # Send all associations in a single API call using retry mechanism
        try:
            response = await self._request_with_auth_retry(
                "POST", url, auth_override=auth_override, json=association_payload, timeout=30.0
            )
            
            # The response might be empty for successful association creation
            if response.text:
                response_json = response.json()
            else:
                response_json = {
                    "status": "success",
                    "message": f"Added {len(associations_array)} association(s)",
                    "associations": associations_array
                }
            
            logger.info(f"Successfully added {len(associations_array)} association(s) to {resource_id}")
            
            return {
                "status": "success",
                "total": len(associations_array),
                "successful": len(associations_array),
                "failed": 0,
                "result": response_json
            }
            
        except httpx.HTTPStatusError as e:
            error_msg = f"Failed to add associations: {e.response.text}"
            logger.error(error_msg)
            return {
                "status": "error",
                "total": len(associations_array),
                "successful": 0,
                "failed": len(associations_array),
                "error": e.response.text
            }
        except httpx.RequestError as e:
            error_msg = f"Request error adding associations: {e}"
            logger.error(error_msg)
            return {
                "status": "error",
                "total": len(associations_array),
                "successful": 0,
                "failed": len(associations_array),
                "error": str(e)
            }
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def remove_associations(self, resource_id: str, associations: List[Dict[str, Any]], auth_override: Optional[str] = None) -> Dict[str, Any]:
        """
        Remove associations from an object in OpenPages using the dedicated associations API
        
        Uses: DELETE /v2/contents/{id}/associations?parents=...&children=...
        
        The API uses query parameters to specify which associations to remove:
        - parents: Comma-separated list of parent object IDs
        - children: Comma-separated list of child object IDs
        - siblings: Comma-separated list of sibling object IDs
        - peers: Comma-separated list of peer object IDs
        
        Args:
            resource_id: Resource ID of the source object
            associations: List of association dictionaries, each containing:
                - relationship_type: Type of relationship (e.g., "Parent", "Child", "Sibling", "Peer")
                - target_id: Resource ID of the target object to remove
            auth_override: Optional authentication token to use instead of the default
                
        Returns:
            Response data from the association operation
        """
        logger.info(f"Removing {len(associations)} association(s) from resource: {resource_id}")
        
        # Group associations by relationship type
        grouped_associations = {}
        for assoc in associations:
            target_id = assoc.get("target_id", "")
            relationship_type = assoc.get("relationship_type", "").lower()  # Convert to lowercase
            
            if not target_id:
                logger.warning(f"Skipping association without target_id: {assoc}")
                continue
            
            if relationship_type not in grouped_associations:
                grouped_associations[relationship_type] = []
            grouped_associations[relationship_type].append(target_id)
        
        if not grouped_associations:
            logger.warning("No valid associations to remove")
            return {"status": "no_associations", "message": "No valid associations provided"}
        
        # Build query parameters
        # API expects: parents=id1,id2&children=id3,id4
        query_params = {}
        for rel_type, ids in grouped_associations.items():
            # Convert relationship type to plural form for query param
            # Parent -> parents, Child -> children, Sibling -> siblings, Peer -> peers
            if rel_type == "parent":
                param_name = "parents"
            elif rel_type == "child":
                param_name = "children"
            elif rel_type == "sibling":
                param_name = "siblings"
            elif rel_type == "peer":
                param_name = "peers"
            else:
                param_name = f"{rel_type}s"  # Generic pluralization
            
            query_params[param_name] = ",".join(ids)
            logger.debug(f"Removing {len(ids)} {rel_type} association(s): {ids}")
        
        api_path = self._get_api_path(f"/api/v2/contents/{resource_id}/associations")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Remove Associations Request: {url}")
        if self.settings.DEBUG:
            logger.debug(f"Query parameters: {query_params}")
        
        # Use SSL verification setting from config
        if not self.settings.SSL_VERIFY:
            logger.warning("SSL verification is disabled. This is not recommended for production environments.")
        
        # Use retry mechanism for DELETE request
        try:
            response = await self._request_with_auth_retry(
                "DELETE", url, auth_override=auth_override, params=query_params, timeout=30.0
            )
            
            # The response might be empty for successful removal
            if response.text:
                response_json = response.json()
            else:
                response_json = {
                    "status": "success",
                    "message": f"Removed {len(associations)} association(s)",
                    "removed": grouped_associations
                }
            
            logger.info(f"Successfully removed {len(associations)} association(s) from {resource_id}")
            
            return {
                "status": "success",
                "total": len(associations),
                "successful": len(associations),
                "failed": 0,
                "result": response_json
            }
            
        except httpx.HTTPStatusError as e:
            error_msg = f"Failed to remove associations: {e.response.text}"
            logger.error(error_msg)
            return {
                "status": "error",
                "total": len(associations),
                "successful": 0,
                "failed": len(associations),
                "error": e.response.text
            }
        except httpx.RequestError as e:
            error_msg = f"Request error removing associations: {e}"
            logger.error(error_msg)
            return {
                "status": "error",
                "total": len(associations),
                "successful": 0,
                "failed": len(associations),
                "error": str(e)
            }
    
    @log_method_call(log_args=True, level=logging.DEBUG)
    async def fetch_risks_with_fallback(
        self,
        name_filter: Optional[str] = None,
        library_path: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        auth_override: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Fetch risks with custom library support and SOXRisk fallback.
        
        Logic:
        1. Try to get custom risk library configuration
        2. If configured, query risks from custom library
        3. If custom library has risks, return them
        4. Otherwise, fallback to SOXRisk query
        
        Args:
            name_filter: Optional name filter to search for specific risks
            limit: Maximum number of results
            offset: Starting position for pagination (default: 0)
            auth_override: Optional auth header override for per-request auth
        
        Returns:
            List of risk objects (from custom library or SOXRisk)
        """
        
        # Step 2: If configured, try to query from custom library
        if library_path:
            custom_risks = await self.query_risks_from_custom_library(
                library_path=library_path,
                name_filter=name_filter,
                risk_type='Library',
                limit=limit,
                offset=offset,
                auth_override=auth_override
            )
            
            # Step 3: If custom library has risks, return them
            if custom_risks:
                logger.info(f"Using {len(custom_risks)} risks from custom library")
                return custom_risks
            else:
                logger.info("Custom library is empty, falling back to SOXRisk")
        else:
            logger.info("Custom library not configured, using SOXRisk")
        
        # Step 4: Fallback to SOXRisk
        logger.info("Fetching risks from SOXRisk (fallback)")
        sox_risks = await self.query_risks(
            name_filter=name_filter,
            risk_type='Library',
            limit=limit,
            offset=offset,
            auth_override=auth_override
        )
        
        # Mark these as from SOXRisk fallback
        for risk in sox_risks:
            risk['_source'] = 'SOXRisk'
        
        logger.info(f"Using {len(sox_risks)} risks from SOXRisk (fallback)")
        return sox_risks

    async def query_risks(
        self,
        name_filter: Optional[str] = None,
        risk_type: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        auth_override: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Query SOXRisk objects from OpenPages.
        Retrieves all fields and returns the complete risk objects.
        
        Args:
            name_filter: Optional name filter to search for specific risks
            risk_type: Optional risk type filter 
            limit: Maximum number of results
            offset: Starting position for pagination (default: 0)
            auth_override: Optional auth header override for per-request auth
        
        Returns:
            List of SOXRisk objects with all fields
        """
        
        # Use SELECT * to get all fields (avoids field name issues)
        statement = "SELECT [Resource ID],[Name],[Description],[OPSS-Risk:Reference URL],[watsonx-risk:Risk Category] FROM [SOXRisk]"
        
        # Build WHERE conditions
        conditions = []
        if name_filter:
            conditions.append(f"[Name] LIKE '%{name_filter}%'")
        if risk_type:
            conditions.append(f" [watsonx-risk:Type] = '{risk_type}' ")
        
        if conditions:
            statement += " WHERE " + " AND ".join(conditions)

        statement += " ORDER BY [Resource ID] "
        
        logger.info(f"Querying SOXRisk with statement: {statement}, offset: {offset}, limit: {limit}")
        result = await self.query(statement, offset=offset, limit=limit, auth_override=auth_override)
        risks = result.get('rows', [])
        
        # Add type information to each risk
        for risk in risks:
            risk['_object_type'] = 'SOXRisk'
        
        logger.info(f"Found {len(risks)} SOXRisk objects")
        return risks
    
    async def get_custom_risk_library_config(self, auth_override: Optional[str] = None) -> Optional[str]:
        """
        Fetch custom risk library location from OpenPages configuration settings.
        
        Args:
            auth_override: Optional auth header override for per-request auth
        
        Returns:
            Library path (e.g., '/Library/MRG/AI Risk Library') or None if not configured
        """
        
        from urllib.parse import quote
        
        # Get the setting path from settings
        setting_path = self.settings.RISK_LIBRARY_SETTING_PATH
        encoded_path = quote(setting_path, safe='')
        
        # Use _get_api_path to construct the correct API path
        api_path = self._get_api_path(f"/api/v2/configuration/settings/{encoded_path}")
        url = f"{self.base_url}{api_path}"
        
        try:
            logger.info(f"Fetching custom risk library configuration from: {setting_path}")
            # Use _request_with_auth_retry to properly handle auth_override
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            
            config_data = response.json()
            library_path = config_data.get('value')
            
            if library_path:
                logger.info(f"Custom risk library configured at: {library_path}")
            else:
                logger.info("Custom risk library not configured (value is None/empty)")
            
            return library_path
                
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                logger.info("Custom risk library configuration setting not found (404)")
            else:
                logger.error(f"HTTP error fetching custom library config: {e.response.status_code} - {e.response.text}")
            return None
        except Exception as e:
            logger.error(f"Error fetching custom risk library configuration: {e}")
            return None

    async def query_risks_from_custom_library(
        self,
        library_path: str,
        name_filter: Optional[str] = None,
        risk_type: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        auth_override: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Query risks from custom library with Location filter.
        
        Args:
            library_path: The folder path of the custom library (e.g., '/Library/MRG/AI Risk Library')
            name_filter: Optional name filter to search for specific risks
            risk_type: Optional risk type filter 
            limit: Maximum number of results
            offset: Starting position for pagination (default: 0)
            auth_override: Optional auth header override for per-request auth
        
        Returns:
            List of risk objects from the custom library
        """
        
        # Build query with Location LIKE filter
        # Note: Risks are stored with full path including risk name, so we use LIKE with %
        statement = f"SELECT [Resource ID],[Name],[Description],[OPSS-Risk:Reference URL],[watsonx-risk:Risk Category] FROM [SOXRisk] WHERE [Location] LIKE '{library_path}%' "
        
        # Add name filter if provided
        if name_filter:
            statement += f" AND [Name] LIKE '%{name_filter}%'"
        if risk_type:
            statement += f" AND [watsonx-risk:Type] = '{risk_type}' "
        
        statement += " ORDER BY [Resource ID] "
        
        logger.info(f"Querying risks from custom library: {library_path}, offset: {offset}, limit: {limit}")
        logger.debug(f"Query statement: {statement}")
        result = await self.query(statement, offset=offset, limit=limit, auth_override=auth_override)
        risks = result.get('rows', [])
        
        # Add type information to each risk
        for risk in risks:
            risk['_object_type'] = 'SOXRisk'
            risk['_source'] = 'CustomLibrary'
        
        logger.info(f"Found {len(risks)} risks in custom library")
        return risks

    async def check_risk_association_support(self, object_type: str, auth_override: Optional[str] = None, schema_builder: Optional[SchemaBuilder] = None) -> bool:
        """Check if an object type supports Risk associations.
        
        This method queries the OpenPages schema to determine if the specified
        object type has a parent or child association with SOXRisk objects.
        
        Args:
            object_type: The OpenPages type name (e.g., 'Register', 'SOXControl', 'SOXIssue')
            auth_override: Optional auth header override for per-request auth
            
        Returns:
            True if the object type supports Risk associations, False otherwise
            
        Example:
            >>> supports_risk = await self.check_risk_association_support('Register')
            >>> # Returns True if Register can be associated with SOXRisk
        """
        try:
            logger.info(f"Checking if {object_type} supports Risk associations")
            
            # Load the type definition for downstream validation logic that
            # expects the full schema (including fields such as 'id').
            if schema_builder:
                schema = await schema_builder.get_type_definition(
                    object_type,
                    auth_override=auth_override,
                )
            else:
                schema = await self.get_type_definition(
                    object_type,
                    auth_override=auth_override,
                )
            
            if not schema:
                logger.warning(f"Could not fetch schema for {object_type}")
                return False
            
            # Get associations from type definition (it's a flat array)
            associations = schema.get("associations", [])
            
            # Debug logging: Print full associations object
            logger.info(f"Full associations object for {object_type}:")
            logger.info(json.dumps(associations, indent=2))
            
            # If associations is a dict (shouldn't be, but handle it), try to get the array
            if isinstance(associations, dict):
                associations = associations.get("associations", [])
            
            if not associations:
                logger.info(f"{object_type} has no associations defined")
                return False
            
            # Check ONLY Child relationships where SOXRisk is the child
            # This means the object_type can have SOXRisk objects as children
            for assoc in associations:
                # Skip disabled associations
                if not assoc.get("enabled", True):
                    continue
                
                relationship_type = assoc.get("relationship", "")
                associated_type = assoc.get("name", "")
                
                # Only check Child relationships (object can have SOXRisk as children)
                if relationship_type == "Child" and associated_type == "SOXRisk":
                    logger.info(f"✓ {object_type} supports Risk associations (SOXRisk is a child)")
                    return True
            
            logger.info(f"{object_type} does not support Risk associations (no Child relationship to SOXRisk)")
            return False
            
        except Exception as e:
            logger.error(f"Error checking Risk association support for {object_type}: {e}", exc_info=True)
            return False

    # ──────────────────────────────────────────────────────────────────────────
    # Rules Engine
    # ──────────────────────────────────────────────────────────────────────────

    async def trigger_rules(
        self,
        object_id: str,
        object_type: Optional[str] = None,
        auth_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Explicitly invoke the OpenPages rules engine against a specific object.

        Args:
            object_id: The resource ID of the OpenPages object
            object_type: Optional object type name
            auth_override: Optional per-request auth header

        Returns:
            Dict containing rule execution response
        """
        api_path = self._get_api_path("/api/v2/grc/rules/trigger")
        url = f"{self.base_url}{api_path}"
        payload = {"objectId": str(object_id)}
        if object_type:
            payload["objectType"] = object_type
        logger.debug(f"OpenPages API Trigger Rules Request: {url} with {payload}")
        try:
            response = await self._request_with_auth_retry(
                "POST", url, json_data=payload, auth_override=auth_override, timeout=30.0
            )
            return response.json()
        except Exception as e:
            logger.error(f"Error triggering rules on object {object_id}: {e}")
            raise

    # ──────────────────────────────────────────────────────────────────────────
    # Workflow API methods
    # ──────────────────────────────────────────────────────────────────────────

    async def get_workflow_definitions(
        self,
        object_type: Optional[str] = None,
        include_activities: bool = False,
        name: Optional[str] = None,
        auth_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        List published workflow process definitions.
        Backs: GET /v2/workflows/definitions

        The REST API matches the ``name`` query parameter against both the
        workflow name and the workflow label (case-insensitive, exact match).
        Callers can pass whichever form the user typed — no client-side
        disambiguation is required.

        Args:
            object_type: Optional GRC object type name or ID to filter by (single value only)
            include_activities: Whether to include stages and transitions (default False —
                                fetch lightweight name/ID listings by default; pass True
                                only when stage or transition detail is actually needed)
            name: Workflow name or label to filter by (case-insensitive).
                  Matched server-side against both — pass whatever the user typed.
            auth_override: Optional per-request auth header

        Returns:
            Dict with 'definitions' array
        """
        params_dict = {}
        if object_type:
            params_dict["object_type"] = object_type
        if include_activities:
            params_dict["include_activities"] = "true"
        else:
            params_dict["include_activities"] = "false"
        if name:
            params_dict["name"] = name
        query_string = ("?" + urlencode(params_dict)) if params_dict else ""
        api_path = self._get_api_path(f"/api/v2/workflows/definitions{query_string}")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Get Workflow Definitions Request: {url}")
        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            return response.json()
        except Exception as e:
            logger.error(f"Error fetching workflow definitions: {e}")
            raise

    async def get_workflow_definition_by_id(
        self,
        definition_id: str,
        auth_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch a single workflow process definition by its ID.
        Backs: GET /v2/workflows/definitions/{id}

        Args:
            definition_id: Numeric workflow definition ID
            auth_override: Optional per-request auth header

        Returns:
            Single workflow definition dict
        """
        api_path = self._get_api_path(f"/api/v2/workflows/definitions/{definition_id}")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Get Workflow Definition By ID Request: {url}")
        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            return response.json()
        except Exception as e:
            logger.error(f"Error fetching workflow definition {definition_id}: {e}")
            raise

    async def search_workflow_instances(
        self,
        params: Optional[Dict[str, Any]] = None,
        auth_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Search for active (open) workflow instances.
        Backs: GET /v2/workflows/instances/search

        NOTE: The REST layer always filters to WFActivityInstanceState=open.
        Completed/historical instances are never returned.

        Args:
            params: Optional dict of REST API query parameters. Supported keys:
                    user, user_role, type_definition, workflow,
                    activity (stage name),
                    sort_field, sort_direction, offset, limit,
                    include_counts, group_dimension, date_interval,
                    grc_object_id (filter to instances for a specific GRC object),
                    show_available_transitions (requires grc_object_id; returns HTTP 400
                    if grc_object_id is absent — callers must validate before passing)
                    NOTE: callers should pass REST API names — the tool layer
                    translates user-facing param names (object_type, workflow_definition,
                    stage) to these REST names before calling this method.
            auth_override: Optional per-request auth header

        Returns:
            Dict with 'activity_instances' array and 'paging' object.
            When show_available_transitions=true, the response also contains an
            'available_transitions' top-level dict keyed by activity_instance_id.
        """
        filtered = {k: v for k, v in params.items() if v is not None} if params else {}
        query_string = ("?" + urlencode(filtered)) if filtered else ""
        api_path = self._get_api_path(f"/api/v2/workflows/instances/search{query_string}")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Search Workflow Instances Request: {url}")
        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            return response.json()
        except Exception as e:
            logger.error(f"Error searching workflow instances: {e}")
            raise

    async def get_workflow_instance_by_id(
        self,
        instance_id: str,
        show_available_transitions: bool = False,
        show_history: bool = False,
        show_events: bool = False,
        events_limit: int = 50,
        auth_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch a single active workflow activity instance by its ID.
        Backs: GET /v2/workflows/instances/{id}

        Optional enrichment flags append additional blocks to the response in a
        single round trip (cheapest → most expensive order on the server):
          show_available_transitions — condition-evaluated transitions for current user
          show_history               — predecessor stages (complete/cancelled) for the same process
          show_events                — process audit event log (most recent events_limit entries)

        The id must be the activity instance id of an active (open) workflow stage.

        Args:
            instance_id:                  Numeric activity instance ID
            show_available_transitions:   Append available_transitions block
            show_history:                 Append history block
            show_events:                  Append events block
            events_limit:                 Max events to return (0 = all, default 50)
            auth_override:                Optional per-request auth header

        Returns:
            Dict — base instance fields plus any requested enrichment blocks.
            Raises httpx.HTTPStatusError with status 404 when instance not found.
        """
        params = []
        if show_available_transitions:
            params.append("show_available_transitions=true")
        if show_history:
            params.append("show_history=true")
        if show_events:
            params.append("show_events=true")
            params.append(f"events_limit={events_limit}")
        query = ("?" + "&".join(params)) if params else ""
        api_path = self._get_api_path(f"/api/v2/workflows/instances/{instance_id}{query}")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Get Workflow Instance By ID Request: {url}")
        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            return response.json()
        except Exception as e:
            logger.error(f"Error fetching workflow instance {instance_id}: {e}")
            raise

    async def get_workflow_definition_schema(
        self,
        auth_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch the workflow definition JSON Schema document.
        Backs: GET /v2/schema?schema_type=workflow_definition

        Returns a nested JSON Schema derived from POJO annotations on
        WFProcessDefinitionType — field names, types, descriptions, and
        allowed enum values for definitions, activities, transitions, and actions.

        Args:
            auth_override: Optional per-request auth header

        Returns:
            Dict containing the JSON Schema document
        """
        api_path = self._get_api_path("/api/v2/schema?schema_type=workflow_definition")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Get Workflow Definition Schema Request: {url}")
        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            return response.json()
        except Exception as e:
            logger.error(f"Error fetching workflow definition schema: {e}")
            raise

    async def get_workflow_instance_schema(
        self,
        auth_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch the workflow instance JSON Schema document.
        Backs: GET /v2/schema?schema_type=workflow_instance

        Returns a nested JSON Schema derived from WFActivityInstanceEnrichedType.
        Describes all fields on a single workflow instance including:
          - Base fields: id, status, criticality, due_date, assignees,
            process_start_date, process_due_date, grc_object, workflow
          - Optional enrichment blocks: available_transitions, history, events
            (present when show_available_transitions / show_history / show_events
            are true on GET /v2/workflows/instances/{id})

        Each element of the search result activity_instances[] has the same
        base shape; enrichment blocks are absent in search results.

        Args:
            auth_override: Optional per-request auth header

        Returns:
            Dict containing the JSON Schema document
        """
        api_path = self._get_api_path("/api/v2/schema?schema_type=workflow_instance")
        url = f"{self.base_url}{api_path}"
        logger.debug(f"OpenPages API Get Workflow Instance Schema Request: {url}")
        try:
            response = await self._request_with_auth_retry(
                "GET", url, auth_override=auth_override, timeout=30.0
            )
            return response.json()
        except Exception as e:
            logger.error(f"Error fetching workflow instance schema: {e}")
            raise
    async def object_name_exists(
        self,
        name: str,
        object_type: str,
        auth_override: Optional[str] = None,
    ) -> bool:
        """
        Check whether an object with the given name already exists.

        Args:
            name: The object name to look up.
            object_type: The resolved OpenPages type (e.g. 'SOXRisk', 'AuditProgram').
            auth_override: Optional per-request auth header.

        Returns:
            True if at least one object with that name exists, False otherwise.
        """
        escaped_name = name.replace("'", "''")
        statement = f"SELECT [Name] FROM [{object_type}] WHERE [Name] = '{escaped_name}'"
        logger.debug(
            "Checking existence of %s by name",
            object_type,
            extra={"object_type": object_type},
        )
        try:
            result = await self.query(
                statement,
                offset=0,
                limit=1,
                auth_override=auth_override,
            )
            rows = result.get("rows", [])
            exists = len(rows) > 0
            logger.info(
                "%s with name already exists: %s",
                object_type,
                exists,
                extra={"object_type": object_type, "exists": exists},
            )
            return exists
        except Exception as e:
            logger.error(
                "Failed to check existence of %s by name: %s",
                object_type,
                e,
                exc_info=True,
                extra={"object_type": object_type},
            )
            raise