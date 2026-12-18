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
CPD JWT Validator

Validates incoming CPD-issued JWTs presented in the Authorization header.

CPD translates the user's API key → a short-lived JWT before forwarding
the request to the MCP server.  This module verifies that JWT using CPD's
published JWKS public keys (RS256) and enforces the instance-scoped issuer
claim when ZEN_INSTANCE_ISS=true.

Activation:
  - Always active in CPD deployments (DEPLOYMENT_TYPE=CPD). CPD_JWT_VALIDATE is
    set to True automatically in Settings.__init__ for all CPD deployments.
  - Public keys are fetched once from CPD's internal endpoint and cached in-process
    with a configurable TTL (default 3600 s).  On key-id miss the cache is
    refreshed once before raising an error (handles key rotation).

Issuer enforcement:
  - When CPD_JWT_ISSUER is set (auto-derived as "ZEN:{CLOUD_PAK_INSTANCE_ID}" when
    ZEN_INSTANCE_ISS=true), the validator enforces that the token's "iss" claim
    matches exactly.
  - When CPD_JWT_ISSUER is empty, issuer validation is skipped.

Public key endpoint:
  CPD serves its public key at:
    https://internal-nginx-svc.{ZEN_CONTROL_PLANE_NS}.svc.cluster.local:12443/auth/jwtpublic

  The endpoint returns a PEM-encoded RSA public key.
  This validator handles both formats: it first tries to parse the response as
  JWKS JSON, and falls back to treating it as a PEM public key.

TLS for the key fetch:
  The endpoint lives behind internal-nginx-svc which uses a cluster-internal
  TLS cert.  TLS is verified using the CA cert mounted at CPD_INTERNAL_CA_CERT
  (zen-ca-cert-secret volume, same path as opapp).
"""

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import httpx
import jwt
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from jwt import PyJWKSet
from jwt.algorithms import RSAAlgorithm

if TYPE_CHECKING:
    from src.app.config.settings import Settings

logger = logging.getLogger(__name__)

# How long (seconds) to cache the JWKS before re-fetching.
_JWKS_CACHE_TTL = 3600
# Minimum interval (seconds) between forced JWKS refreshes on unknown kid,
# preventing unauthenticated callers from triggering a fetch per request.
_JWKS_MIN_REFRESH_INTERVAL = 60

# JWT decode options — signature + exp enforced and required; aud validation skipped
# (CPD does not always set aud in the service token).
_JWT_OPTIONS: Dict[str, Any] = {
    "verify_signature": True,
    "verify_exp": True,
    "verify_aud": False,
    "require": ["exp"],
}


class CpdJwtValidationError(Exception):
    """Raised when an incoming CPD JWT fails validation."""
    pass


class CpdJwtValidator:
    """
    Validates CPD-issued JWTs using RS256 + JWKS.

    One instance should be created at application startup and shared across
    requests (the JWKS cache is per-instance and protected by an asyncio.Lock).

    Args:
        jwks_url:   Full URL of the JWKS endpoint
                    (e.g. https://internal-nginx-svc.{ns}.svc.cluster.local:12443
                          /auth/jwtpublic).
        issuer:     Expected "iss" claim.  Empty string disables issuer check.
        ssl_verify: CA cert path or bool for TLS verification on the JWKS fetch.
    """

    def __init__(
        self,
        jwks_url: str,
        issuer: str = "",
        ssl_verify: bool = True,
    ) -> None:
        self._jwks_url = jwks_url
        self._issuer = issuer
        self._ssl_verify = ssl_verify

        # Cached list of PyJWK keys + the monotonic timestamp they were last fetched.
        # Stored as a flat list so we can handle both JWKS JSON and PEM responses.
        self._keys: List[jwt.PyJWK] = []
        self._jwks_fetched_at: float = 0.0
        self._last_forced_refresh_at: float = 0.0
        self._unknown_kids: Dict[str, float] = {}
        self._jwks_lock = asyncio.Lock()

    # ── public API ────────────────────────────────────────────────────────────

    async def validate(self, raw_token: str) -> Dict[str, Any]:
        """
        Validate a CPD JWT.

        Strips the "Bearer " prefix, verifies the RS256 signature against CPD's
        JWKS, enforces exp, and (when configured) enforces the iss claim.

        Args:
            raw_token: The raw Authorization header value or bare token string.

        Returns:
            The decoded JWT payload as a dict.

        Raises:
            CpdJwtValidationError: Signature invalid, token expired, iss mismatch,
                                   malformed token, or JWKS unavailable.
        """
        token = _strip_bearer(raw_token)

        signing_key = await self._get_signing_key(token)

        options = dict(_JWT_OPTIONS)
        if self._issuer:
            options["require"] = ["exp", "iss"]
        kwargs: Dict[str, Any] = {
            "algorithms": ["RS256"],
            "options": options,
        }
        if self._issuer:
            kwargs["issuer"] = self._issuer

        try:
            payload = jwt.decode(token, signing_key.key, **kwargs)
        except jwt.ExpiredSignatureError:
            raise CpdJwtValidationError("CPD JWT has expired")
        except jwt.InvalidIssuerError:
            raise CpdJwtValidationError(
                f"CPD JWT issuer mismatch — expected '{self._issuer}'"
            )
        except jwt.InvalidSignatureError:
            raise CpdJwtValidationError("CPD JWT signature is invalid")
        except jwt.DecodeError as exc:
            raise CpdJwtValidationError(f"CPD JWT decode error: {exc}") from exc
        except jwt.PyJWTError as exc:
            raise CpdJwtValidationError(f"CPD JWT validation failed: {exc}") from exc

        logger.debug(
            "CPD JWT validated OK (sub=%s iss=%s)",
            payload.get("sub", "?"),
            payload.get("iss", "?"),
        )
        return payload

    # ── JWKS key resolution ──────────────────────────────────────────────────

    async def _get_signing_key(self, token: str) -> jwt.PyJWK:
        """
        Return the PyJWK signing key for *token* from the cached keyset.

        Fetches/refreshes the keys when the cache is stale.  If the cache was
        already fresh (i.e. it was not re-fetched in this call) but the kid is
        still missing, the keyset is refreshed at most once per
        _JWKS_MIN_REFRESH_INTERVAL seconds (with negative caching of unknown kids)
        to handle key rotation without allowing unauthenticated JWKS fetch floods.
        """
        keys_were_cached = (
            bool(self._keys)
            and (time.monotonic() - self._jwks_fetched_at) < _JWKS_CACHE_TTL
        )
        await self._ensure_jwks_fresh()

        try:
            return self._pick_key(token)
        except CpdJwtValidationError as exc:
            if not keys_were_cached:
                raise

            kid = self._extract_kid(token)
            now = time.monotonic()
            if kid and (now - self._unknown_kids.get(kid, 0.0)) < _JWKS_MIN_REFRESH_INTERVAL:
                raise exc
            if (now - self._last_forced_refresh_at) < _JWKS_MIN_REFRESH_INTERVAL:
                if kid:
                    self._unknown_kids[kid] = now
                raise exc

            async with self._jwks_lock:
                # Another coroutine may have refreshed while we waited for the lock.
                try:
                    return self._pick_key(token)
                except CpdJwtValidationError:
                    pass
                now = time.monotonic()
                if (now - self._last_forced_refresh_at) < _JWKS_MIN_REFRESH_INTERVAL:
                    if kid:
                        self._unknown_kids[kid] = now
                    raise exc
                logger.info("CPD public key: kid not found in fresh cache, forcing refresh for rotation")
                self._last_forced_refresh_at = now
                await self._fetch_jwks()
                self._unknown_kids.clear()

            try:
                return self._pick_key(token)
            except CpdJwtValidationError:
                if kid:
                    self._unknown_kids[kid] = time.monotonic()
                raise

    def _extract_kid(self, token: str) -> Optional[str]:
        try:
            return jwt.get_unverified_header(token).get("kid")
        except jwt.DecodeError:
            return None

    def _pick_key(self, token: str) -> jwt.PyJWK:
        """Select the matching key from the cached keyset."""
        if not self._keys:
            raise CpdJwtValidationError("CPD public keys have not been loaded yet")

        # Decode the header to extract kid/alg (no verification at this stage).
        try:
            header = jwt.get_unverified_header(token)
        except jwt.DecodeError as exc:
            raise CpdJwtValidationError(f"Cannot decode JWT header: {exc}") from exc

        kid = header.get("kid")

        for jwk in self._keys:
            if kid and jwk.key_id and jwk.key_id != kid:
                continue
            return jwk

        raise CpdJwtValidationError(
            f"No matching key for kid='{kid}'"
        )

    async def _ensure_jwks_fresh(self) -> None:
        """Fetch keys if the cache is empty or has exceeded the TTL."""
        if self._keys and (time.monotonic() - self._jwks_fetched_at) < _JWKS_CACHE_TTL:
            return
        async with self._jwks_lock:
            # Re-check after acquiring lock (another coroutine may have already fetched).
            if self._keys and (time.monotonic() - self._jwks_fetched_at) < _JWKS_CACHE_TTL:
                return
            await self._fetch_jwks()

    async def _fetch_jwks(self) -> None:
        """Fetch public key(s) from CPD and update the in-memory cache.

        CPD's /auth/jwtpublic endpoint returns a PEM-encoded RSA public key,
        not a JWKS JSON document.  This method handles both formats: it first
        attempts to parse the response as JWKS JSON ({"keys": [...]}), and
        falls back to treating the raw response body as a PEM public key.
        """
        logger.info("CPD public key: fetching from %s", self._jwks_url)
        try:
            async with httpx.AsyncClient(verify=self._ssl_verify, timeout=10.0) as client:
                response = await client.get(self._jwks_url)
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise CpdJwtValidationError(
                f"Key endpoint returned HTTP {exc.response.status_code}"
            ) from exc
        except httpx.RequestError as exc:
            raise CpdJwtValidationError(
                f"Network error fetching public key: {type(exc).__name__}"
            ) from exc

        keys = _parse_key_response(response.content, response.text)

        if not keys:
            raise CpdJwtValidationError("No usable keys found in CPD public key response")

        self._keys = keys
        self._jwks_fetched_at = time.monotonic()
        logger.info("CPD public key: cached %d key(s)", len(self._keys))


# ── module-level helpers ──────────────────────────────────────────────────────

def _parse_key_response(body: bytes, text: str) -> List[jwt.PyJWK]:
    """Parse the response from CPD's public key endpoint.

    Tries JSON (JWKS format) first, then falls back to PEM.

    Args:
        body:  Raw response bytes (used for PEM parsing).
        text:  Response body as text (used for JSON parsing).

    Returns:
        List of PyJWK keys (may be empty if nothing could be parsed).
    """
    import json as _json

    # ── Try JWKS JSON first ────────────────────────────────────────────────
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            jwks_dict = _json.loads(stripped)
            jwk_set = PyJWKSet.from_dict(jwks_dict)
            logger.debug("CPD public key: parsed as JWKS JSON (%d key(s))", len(jwk_set.keys))
            return list(jwk_set.keys)
        except Exception as exc:
            logger.debug("CPD public key: JSON parse failed (%s), trying PEM", exc)

    # ── Fall back to PEM ───────────────────────────────────────────────────
    try:
        public_key = load_pem_public_key(body)
        jwk_dict = _json.loads(RSAAlgorithm.to_jwk(public_key))
        pyjwk = jwt.PyJWK.from_dict(jwk_dict)
        logger.debug("CPD public key: parsed as PEM public key")
        return [pyjwk]
    except Exception as exc:
        logger.warning("CPD public key: PEM parse failed: %s", exc)

    return []


def _strip_bearer(raw_token: str) -> str:
    """Strip 'Bearer ' / 'bearer ' prefix if present."""
    if raw_token.lower().startswith("bearer "):
        return raw_token[7:]
    return raw_token


def build_cpd_jwks_url(settings: "Settings") -> str:
    """
    Construct the JWKS URL from CPD_INTERNAL_NGINX_BASE_URL:
        {CPD_INTERNAL_NGINX_BASE_URL}/auth/jwtpublic

    This matches the Liberty/opapp mpJwt configuration in opappStartup.sh.
    Returns empty string when CPD_INTERNAL_NGINX_BASE_URL is not set.
    """
    base = getattr(settings, "CPD_INTERNAL_NGINX_BASE_URL", "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base}/auth/jwtpublic"
