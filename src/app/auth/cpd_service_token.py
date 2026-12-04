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
CPD Service Token Provider

Obtains a short-lived OpenPages bearer token from CPD's internal identity
service using the shared secret that CPD mounts at a known path inside the pod.

This is the CPD-native credential path: instead of a long-lived API key
or username/password, the pod reads a cluster-internal shared secret from
disk and exchanges it with the CPD internal endpoint for a short-lived JWT
bearer token.

Only activated when:
  - CPD_SHARED_SECRET_PATH file exists on disk, AND
  - ZEN_CONTROL_PLANE_NS is configured.
"""

import asyncio
import logging
from pathlib import Path
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

# Fixed cache key — there is only one service token per pod (same username, same secret).
_CPD_TOKEN_CACHE_KEY = "cpd:service_token"


class CpdServiceTokenError(Exception):
    """Raised when a CPD service token cannot be obtained."""
    pass


class CpdServiceTokenProvider:
    """
    Fetches a short-lived OpenPages bearer token from CPD using the
    cluster-internal shared secret.

    Flow:
      1. Check the in-memory TokenCache — return immediately on hit.
      2. On miss: acquire a lock (prevents concurrent stampede on startup).
      3. Re-check cache after acquiring lock (double-checked locking).
      4. Read the shared secret from the file CPD mounted at CPD_SHARED_SECRET_PATH.
      5. GET CPD's internal service_token endpoint with the secret in a custom header.
      6. Parse {"token": "eyJ..."} from the response.
      7. Store in cache with TTL = (CPD_SERVICE_TOKEN_EXPIRY - CPD_SERVICE_TOKEN_EXP_SKEW_MINUTES) * 60
      8. Return "Bearer {token}".

    On 401 from OpenPages: evict cache and re-fetch (called via refresh()).
    """

    def __init__(self, settings, token_cache):
        """
        Args:
            settings: Application Settings object (reads CPD_* config values).
            token_cache: A TokenCache instance shared with other providers in
                         AuthService — the CPD provider simply adds its own key.
        """
        self._settings = settings
        self._cache = token_cache
        # Prevents two concurrent requests both finding an empty cache on startup
        # and both calling CPD simultaneously.
        self._fetch_lock = asyncio.Lock()

    async def get_token(self) -> str:
        """
        Return "Bearer {token}", fetching from CPD only when the cache is empty
        or expired.  This is the main entry point called by ServerCredentialProvider.
        """
        cached = self._cache.get(_CPD_TOKEN_CACHE_KEY)
        if cached:
            logger.debug("CPD service token: cache HIT")
            return cached

        # Cache miss — acquire lock so only one coroutine calls CPD.
        async with self._fetch_lock:
            # Re-check after acquiring the lock: a concurrent coroutine may have
            # already populated the cache while we were waiting.
            cached = self._cache.get(_CPD_TOKEN_CACHE_KEY)
            if cached:
                logger.debug("CPD service token: cache HIT (after lock)")
                return cached

            return await self._fetch_cpd_token()

    async def refresh(self) -> str:
        """
        Force-evict the cache and fetch a fresh token from CPD.
        Called by ServerCredentialProvider.refresh() when OpenPages returns 401.
        """
        self._cache.evict(_CPD_TOKEN_CACHE_KEY)
        logger.info("CPD service token: forced refresh (upstream returned 401)")
        async with self._fetch_lock:
            return await self._fetch_cpd_token()

    # ── internal helpers ──────────────────────────────────────────────────────

    async def _fetch_cpd_token(self) -> str:
        """Make the actual HTTP call to CPD, parse the token, cache it, and return it."""
        shared_secret = self._read_shared_secret()
        url = self._build_token_url()

        logger.info("CPD service token: fetching from CPD")

        try:
            async with httpx.AsyncClient(verify=self._cpd_ssl_verify(), timeout=15.0) as client:
                response = await client.get(
                    url,
                    headers={
                        "secret": shared_secret,   # custom header CPD expects
                        "cache-control": "no-cache",
                    },
                )
                response.raise_for_status()
        except httpx.HTTPStatusError as e:
            # Never log the shared secret value.
            logger.error("CPD service token: HTTP %s from CPD endpoint", e.response.status_code)
            raise CpdServiceTokenError(f"CPD returned HTTP {e.response.status_code}") from e
        except httpx.RequestError as e:
            logger.error("CPD service token: network error — %s", type(e).__name__)
            raise CpdServiceTokenError(f"Network error reaching CPD: {e}") from e

        try:
            token_value = response.json()["token"]
        except (KeyError, ValueError) as e:
            raise CpdServiceTokenError(
                "CPD response missing 'token' field or is not valid JSON"
            ) from e

        bearer = f"Bearer {token_value}"

        expiry_min = getattr(self._settings, "CPD_SERVICE_TOKEN_EXPIRY", 120)
        skew_sec   = getattr(self._settings, "AUTH_TOKEN_EXP_SKEW_SECONDS", 300)
        ttl = max(expiry_min * 60 - skew_sec, 10)  # never cache for less than 10 s
        self._cache.set(_CPD_TOKEN_CACHE_KEY, bearer, ttl=ttl)

        logger.info(
            "CPD service token: obtained and cached (expiry=%d min, cache_ttl=%d s)",
            expiry_min, ttl,
        )
        return bearer

    def _cpd_ssl_verify(self) -> str:
        """Return the httpx ``verify`` argument for outbound CPD calls.

        Uses the CA cert CPD mounts at CPD_INTERNAL_CA_CERT. Raises
        CpdServiceTokenError if the setting is configured but the file is
        absent — a missing cert in a CPD pod is a deployment error that
        should surface immediately, not be silently masked by disabling TLS.
        """
        ca_cert = getattr(self._settings, "CPD_INTERNAL_CA_CERT", "").strip()
        if not ca_cert:
            raise CpdServiceTokenError(
                "CPD_INTERNAL_CA_CERT is not configured. "
                "Set it to the path of the CPD CA certificate "
                "(CPD mounts it at /var/run/zen-ca-certs/tls.crt)."
            )
        if not Path(ca_cert).exists():
            raise CpdServiceTokenError(
                f"CPD CA certificate not found at '{ca_cert}'. "
                "Ensure the zen-ca-cert-secret volume is mounted correctly."
            )
        return ca_cert

    def _read_shared_secret(self) -> str:
        """
        Read the shared secret from the file CPD mounted for this pod.
        Strips surrounding whitespace / newlines that the OS may append.
        """
        path = Path(self._settings.CPD_SHARED_SECRET_PATH)
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError as e:
            raise CpdServiceTokenError(
                f"Cannot read CPD shared secret from {path}: {type(e).__name__}"
            ) from e

    def _build_token_url(self) -> str:
        """
        Construct the full CPD service-token URL from CPD_INTERNAL_NGINX_BASE_URL:
          {CPD_INTERNAL_NGINX_BASE_URL}/zen-data/internal/v2/service_token
              ?username={username}&expiration_time={expiry}&preserve_username_case=true
        """
        base_url = getattr(self._settings, "CPD_INTERNAL_NGINX_BASE_URL", "").strip().rstrip("/")
        if not base_url:
            raise CpdServiceTokenError(
                "CPD_INTERNAL_NGINX_BASE_URL must be set to reach the CPD service-token endpoint"
            )
        from urllib.parse import quote
        base = f"{base_url}/zen-data/internal/v2/service_token"

        username = quote(str(self._settings.CPD_SERVICE_TOKEN_USERNAME), safe="")
        expiry   = getattr(self._settings, "CPD_SERVICE_TOKEN_EXPIRY", 120)
        return (
            f"{base}"
            f"?username={username}"
            f"&expiration_time={expiry}"
            f"&preserve_username_case=true"
        )


def cpd_service_token_available(settings) -> bool:
    """
    Return True iff the CPD service-token path should be activated.

    Conditions (all must be true):
      1. DEPLOYMENT_TYPE=CPD (explicit deployment flag).
      2. CPD_SHARED_SECRET_PATH file exists on disk (CPD mounts it).
      3. ZEN_CONTROL_PLANE_NS is configured.

    The DEPLOYMENT_TYPE check is the primary gate — non-CPD deployments are
    never affected regardless of whether any CPD env vars happen to be set.
    """
    if not getattr(settings, "is_cpd_deployment", lambda: False)():
        return False
    secret_path = getattr(settings, "CPD_SHARED_SECRET_PATH", "")
    if not secret_path:
        return False
    if not getattr(settings, "ZEN_CONTROL_PLANE_NS", ""):
        return False
    return Path(secret_path).exists()
