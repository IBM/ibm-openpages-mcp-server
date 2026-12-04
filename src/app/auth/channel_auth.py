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
Connection Gate (connection-level ingress auth)

A lightweight gate on every HTTP request to the MCP endpoint (including
``initialize``/``tools/list``/``ping``) so no fully-anonymous caller can establish
a session. The rule is deliberately simple:

  * **Server-credential deployments** (dev / local stdio — see
    ``settings.uses_server_credentials()``) run entirely on the server's own
    credentials, so the gate is **skipped** — no header is required.
  * **Everywhere else** (production-remote SaaS, and on-prem once it runs
    ``OPENPAGES_AUTH_MODE=user``) a request is allowed iff a credential is present in a
    request **header**: the ``Authorization`` header (any scheme) or any configured
    API-key header (``get_apikey_header_names()``). Otherwise the connection is
    rejected with 401.

``Authorization: Basic`` counts here: the on-prem chat has no custom API-key header, so it
authenticates the connection with the OpenPages administrator credentials. That is a
**channel** credential only — ``AuthService`` never resolves Basic as a user, so it opens the
door without deciding who walked through it; the ``op_auth_ticket`` does that.

In CPD deployments (``DEPLOYMENT_TYPE=CPD``) the ``Authorization`` bearer is
always verified against CPD's JWKS before the request is allowed through.
The validator is created once at module load; if the JWKS URL cannot be built
the server raises at startup (not a silent skip — see _make_cpd_jwt_validator).

This is the **channel** layer (is the caller allowed to connect?), distinct from
the per-call **user** resolver in ``AuthService`` (which OP user?). The gate looks
only at headers; the body context vars ``op_auth_header``/``op_auth_ticket`` (types
2 & 4) are not inspected here — in the Orchestrate flow the API-key header secures
the connection while the higher-priority ``op_auth_ticket`` drives tool calls.

No credential value is ever logged.
"""

import logging
from pathlib import Path

from fastapi import HTTPException, Request

from src.app.auth.cpd_jwt_validator import CpdJwtValidationError, CpdJwtValidator, build_cpd_jwks_url
from src.app.config.settings import settings

logger = logging.getLogger(__name__)


# ── module-level singleton ────────────────────────────────────────────────────
# Created once when the module is first imported.  Returns None when CPD JWT
# validation is disabled (the vast majority of non-CPD deployments).

def _make_cpd_jwt_validator() -> CpdJwtValidator | None:
    if not settings.CPD_JWT_VALIDATE:
        return None
    jwks_url = build_cpd_jwks_url(settings)
    if not jwks_url:
        # _validate_settings() already rejects this at startup, but guard here too
        # in case the module is imported before settings validation runs (e.g. tests).
        raise RuntimeError(
            "CPD_JWT_VALIDATE=True but no JWKS URL could be constructed. "
            "Set CPD_INTERNAL_NGINX_BASE_URL so CPD JWT signatures can be verified."
        )
    # Use the CPD CA cert for TLS verification on the JWKS fetch — same cert and
    # fail-closed check as the service-token call.
    ssl_verify = settings.resolve_cpd_tls_verify(True)
    validator = CpdJwtValidator(
        jwks_url=jwks_url,
        issuer=settings.CPD_JWT_ISSUER,
        ssl_verify=ssl_verify,
    )
    logger.info(
        "CPD JWT validation enabled (jwks_url=%s issuer=%s)",
        jwks_url,
        settings.CPD_JWT_ISSUER or "(none — issuer check disabled)",
    )
    if not settings.CPD_JWT_ISSUER:
        # Signature and expiry are still verified, but a token signed by any key in this
        # instance's JWKS is accepted regardless of which Zen instance issued it.
        logger.warning(
            "CPD JWT validation is running without an issuer check. Set ZEN_INSTANCE_ISS=true "
            "and CLOUD_PAK_INSTANCE_ID to restrict accepted tokens to this Zen instance."
        )
    return validator


_cpd_jwt_validator: CpdJwtValidator | None = _make_cpd_jwt_validator()


# ── helpers ───────────────────────────────────────────────────────────────────

def _has_user_header(request: Request) -> bool:
    """Whether a user credential header is present (type 1 Authorization or type 3 API key)."""
    if request.headers.get("Authorization"):
        return True
    for header_name in settings.get_apikey_header_names():
        if request.headers.get(header_name):
            return True
    return False


async def require_channel_auth(request: Request) -> None:
    """FastAPI dependency: require a header credential to connect, except for
    server-credential deployments where the gate is skipped.

    In CPD deployments, the Authorization bearer is verified against
    CPD's JWKS before the request is allowed through.

    Raises:
        HTTPException(401): If the gate is enforced and no accepted credential is present,
                            or if the CPD JWT fails signature / issuer / expiry validation.
    """
    if settings.uses_server_credentials():
        # dev / local / on-prem: server credentials run everything, no gate.
        return

    if not _has_user_header(request):
        logger.warning("Rejecting connection: no Authorization or API-key header present")
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # ── CPD JWT validation (CPD only) ─────────────────────────────────────────
    if _cpd_jwt_validator is not None:
        auth_header = request.headers.get("Authorization", "")
        if auth_header:
            try:
                await _cpd_jwt_validator.validate(auth_header)
            except CpdJwtValidationError as exc:
                logger.warning("CPD JWT validation failed: %s", exc)
                raise HTTPException(
                    status_code=401,
                    detail="Invalid or expired token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
