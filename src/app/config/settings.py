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
Configuration settings for the GRC MCP Server

This module defines the application configuration using Pydantic settings.
It loads configuration from environment variables and .env files, and provides
settings for:
- Application behavior (debug mode, server mode)
- OpenPages connection (URL, authentication)
- Observability (logging, metrics, tracing)
- Rate limiting
- Object type configurations

The settings are loaded from environment variables with the prefix matching
the variable names, and can be overridden via .env files.
"""

import base64
import os
import json
import pathlib
from pathlib import Path
from pydantic import Field, PrivateAttr, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Dict, Any, List, Literal, Optional
import logging
from dotenv import dotenv_values
from src.app.config import crypto

logger = logging.getLogger(__name__)

# Get the project root directory (where main.py is located)
# This file is at: project_root/src/app/config/settings.py
# So we go up 3 levels to get to project root
PROJECT_ROOT = pathlib.Path(__file__).parent.parent.parent.parent
ENV_FILE_PATH = PROJECT_ROOT / ".env"

class Settings(BaseSettings):
    """
    Application settings for GRC MCP Server
    
    This class defines all configuration settings for the application using Pydantic.
    Settings are loaded from environment variables and .env files.
    
    Attributes:
        APP_NAME: Name of the application
        DEBUG: Enable debug mode
        SERVER_MODE: Server mode ('remote' for HTTP, 'local' for stdio)
        OPENPAGES_BASE_URL: Base URL for OpenPages API
        OPENPAGES_AUTHENTICATION_TYPE: Authentication type ('basic' or 'bearer')
        OPENPAGES_USERNAME: Username for basic auth
        OPENPAGES_PASSWORD: Password for basic auth
        OPENPAGES_APIKEY: API key for bearer auth
        OPENPAGES_AUTHENTICATION_URL: Authentication URL for bearer auth
        HOST: Server host address
        PORT: Server port number
        SSL_VERIFY: Enable SSL certificate verification
        LOG_LEVEL: Logging level
        LOG_FORMAT: Log format ('json' or 'text')
        LOG_FILE: Optional log file path
        OBSERVABILITY_ENABLED: Enable observability features
        METRICS_ENABLED: Enable Prometheus metrics
        METRICS_PORT: Metrics server port
        TRACING_ENABLED: Enable distributed tracing
        OTLP_ENDPOINT: OpenTelemetry collector endpoint
        CONSOLE_TRACING: Enable console trace export
        RATE_LIMIT_ENABLED: Enable rate limiting
        RATE_LIMIT_REQUESTS_PER_MINUTE: Rate limit threshold
        RATE_LIMIT_BURST_SIZE: Rate limit burst size
        OPENPAGES_OBJECT_TYPES: List of configured object types
        OUTPUT_FORMAT: Default output format ('text' or 'json')
        OBJECT_TYPES_CONFIG_PATH: Path to object types configuration file
    """
    _dotenv_values: Dict[str, Any] = PrivateAttr(default_factory=dict)
    
    # Application settings
    APP_NAME: str = "GRC MCP Server"
    DEBUG: bool = False
    ENVIRONMENT: str = "dev"  # 'dev' or 'prod'

    @field_validator("DEBUG", mode="before")
    @classmethod
    def parse_debug_value(cls, v: Any) -> bool:
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.lower() in ("true", "1", "t", "yes", "y", "debug", "enabled")
        if isinstance(v, (int, float)):
            return bool(v)
        return False

    # Deployment type — set to "CPD" when running inside a Cloud Pak for Data deployment.
    # Leave empty (the default) for all other deployments.
    # When empty, all CPD-specific paths (Zen service token, Zen JWT validation) are skipped.
    DEPLOYMENT_TYPE: Literal["CPD", ""] = ""

    # Server mode settings
    SERVER_MODE: str = "remote"  # 'remote' or 'local'
    
    # OpenPages settings (mandatory - will be validated)
    # Ensure the base URL has the correct protocol
    OPENPAGES_BASE_URL: str = ""
    OPENPAGES_AUTHENTICATION_TYPE: str = "basic"
    OPENPAGES_USERNAME: str = ""
    OPENPAGES_PASSWORD: str = ""
    OPENPAGES_APIKEY: str = ""
    OPENPAGES_APIKEY_FILE: Optional[str] = None  # Path to file containing API key
    OPENPAGES_AUTHENTICATION_URL: str = ""
    OPENPAGES_INSTANCE_NAME: str = ""  # For CP4D deployments

    # Cloud provider the server is provisioned on.
    # When set to "aws" the user-presented API key (auth type 3) must be exchanged
    # at an INSTANCE-specific MCSP token endpoint rather than OPENPAGES_AUTHENTICATION_URL
    # (which on AWS Marketplace only accepts service-level keys). See
    # resolve_user_apikey_auth_url(). Empty/anything-else preserves the existing flow.
    CLOUD_PROVIDER: str = ""
    # MCSP IAM base URL used to construct the instance-specific API-key exchange
    # endpoint on AWS Marketplace ({MCSP_IAM_URL}/api/2.0/services/{OPENPAGES_INSTANCE_ID}/apikeys/token).
    MCSP_IAM_URL: str = ""

    # OpenPages instance identification (for RabbitMQ routing key construction)
    OPENPAGES_ACCOUNT_ID: str = ""  # Account ID for routing key (e.g., "999")
    OPENPAGES_INSTANCE_ID: str = ""  # OpenPages instance identifier (e.g. "openpagesinstance-cr")
    OP_EXT_HOST: str = ""

    # MCP auth posture — the SINGLE explicit axis that drives authentication behavior
    # (see uses_server_credentials()), independent of ENVIRONMENT (boot strategy),
    # SERVER_MODE (transport), and OP topology (which is inferred from the auth URL):
    #   * "user" (default) — production-remote multi-tenant: connection gate active
    #     and the 4-key user-auth framework enforced. Tool calls never fall back to
    #     server creds; server creds are used only for the redeemTicket call. This is
    #     the safe default for SaaS and ticket-issuing Cloud Pak deployments.
    #   * "server" — the MCP server runs on its own credentials: no connection gate,
    #     tool calls fall back to server creds. Opt in explicitly for Cloud Pak agent /
    #     local / dev.
    #
    # ON-PREM EMBEDDED CHAT MUST USE "user". OpenPages issues a chat ticket on every deployment
    # now, but "server" short-circuits the resolver before the ticket is read, running every tool
    # call as the MCP service account. On-prem the chat passes the connection gate with an
    # Authorization: Basic header — a CHANNEL credential only (see auth.service.is_basic_auth_scheme).
    OPENPAGES_AUTH_MODE: str = "user"

    # ── Embedded-chat ticket auth (type 4) + shared 4-type framework ─────────
    # Type-3 API-key header name(s) — a comma-separated list (default "X-Api-Key").
    # Lets different agent deployments carry the key under different headers
    # (first present wins).
    SUPPORTED_APIKEY_AUTH_HEADER_NAMES: str = "X-Api-Key"
    # The op_auth_ticket (type 3) redeem+exchange flow has no enable/disable toggle: it is
    # deployment-driven (a ticket is only ever present when OpenPages issued one — SaaS / Cloud Pak).
    # The internal redeemTicket call targets the OpenPages REST API
    # (OPENPAGES_BASE_URL + "/opgrc/api/v2/token/redeemTicket"), authenticated with server credentials.
    # Shared confidential OAuth client used for the refresh-artifact exchange.
    # The id/secret are mounted onto the pods as secret files (see __init__); direct
    # env vars are honoured as a local/dev fallback. All values are deployment-provided
    # (env / configMap / mounted secret) — no tenant-specific values are hardcoded here.
    OPENPAGES_OAUTH_CLIENT_ID: str = ""                      # APP (confidential) client
    OPENPAGES_OAUTH_CLIENT_SECRET: Optional[SecretStr] = None
    OPENPAGES_OAUTH_CLIENT_ID_FILE: Optional[str] = None
    OPENPAGES_OAUTH_CLIENT_SECRET_FILE: Optional[str] = None
    # API client id / audience (receiver_client_ids for IAM, audience for ISV).
    OPENPAGES_OAUTH_AUDIENCE: str = ""                       # API client / token audience
    # IDP token endpoint for the ticket refresh-artifact exchange. When unset, the
    # exchange falls back to OPENPAGES_AUTHENTICATION_URL (the same IDP in the common
    # IBM Cloud case). The grant flow (IBM Cloud IAM delegated-refresh vs RFC 8693
    # refresh_token) is derived from the resolved URL's type, not from the redeem mode.
    OPENPAGES_USER_IDP_TOKEN_URL: str = ""
    # Token cache / refresh tuning (types 3 & 4). Ticket sessions are held in a
    # per-pod in-process cache (no shared store), so each pod redeems independently.
    AUTH_TOKEN_EXP_SKEW_SECONDS: int = 60   # treat tokens as expired this early
    AUTH_TOKEN_CACHE_TTL: int = 3600        # default local cache TTL
    AUTH_TOKEN_CACHE_MAX_SIZE: int = 100    # local cache LRU bound

    # Connection gate: a request is allowed iff a credential is present in a header
    # (Authorization or any configured API-key header). The gate is skipped entirely
    # for server-credential deployments (see uses_server_credentials()). No env toggle
    # — see src/app/auth/channel_auth.py.

    # Server settings (with sensible defaults — bind to loopback by default;
    # container/compose deployments should set HOST=0.0.0.0 explicitly).
    HOST: str = "127.0.0.1"
    PORT: int = 8000

    # TLS settings for HTTPS server (CPD deployments)
    # When TLS_ENABLED=true, Uvicorn will serve HTTPS using the provided cert/key.
    TLS_ENABLED: bool = False
    TLS_CERT_FILE: str = "/var/run/certs/tls.crt"
    TLS_KEY_FILE: str = "/var/run/certs/tls.key"
    # CA certificate used to verify outbound HTTPS calls to Zen's internal-nginx-svc
    # (service-token fetch and JWKS public-key fetch).
    CPD_INTERNAL_CA_CERT: str = "/var/run/zen-ca-certs/tls.crt"

    def resolve_cpd_tls_verify(self, flag: bool) -> "bool | str":
        """Return the httpx ``verify=`` value for outbound CPD calls.

        When flag=True, Python's system CA bundle does not contain the
        cluster-internal self-signed cert. Substitutes CPD_INTERNAL_CA_CERT
        (default /var/run/zen-ca-certs/tls.crt) when the file exists, so TLS
        is fully verified against the correct CA rather than disabled.
        Falls back to bare True (system bundle) only if the file is absent.
        Safe to call on non-CPD deployments — when flag=False returns False
        immediately; when cert file is absent falls back to True (system bundle),
        which is the existing behaviour on AWS/IBM Cloud.
        """
        if not flag:
            return False
        ca = self.CPD_INTERNAL_CA_CERT.strip()
        if self.is_cpd_deployment():
            if not ca:
                raise RuntimeError(
                    "CPD_INTERNAL_CA_CERT is not configured. "
                    "Set it to the path of the CPD CA certificate "
                    "(CPD mounts it at /var/run/zen-ca-certs/tls.crt)."
                )
            if not Path(ca).exists():
                raise RuntimeError(
                    f"CPD CA certificate not found at '{ca}'. "
                    "Ensure the zen-ca-cert-secret volume is mounted correctly."
                )
            return ca
        return ca if (ca and Path(ca).exists()) else True

    def resolve_openpages_tls_verify(self, flag: bool) -> "bool | str":
        """Return the httpx ``verify=`` value for outbound calls to the OpenPages service.

        On CPD, the OpenPages service (openpages-*-svc:10111) is signed by the
        OpenShift service-serving CA (CN=openshift-service-serving-signer), which is
        a DIFFERENT CA from:
          - CPD_INTERNAL_CA_CERT (/var/run/zen-ca-certs/tls.crt) — signs Zen nginx

        The correct CA is the openshift-service-ca.crt ConfigMap, mounted at
        OPENPAGES_TLS_CA_CERT_PATH (default /var/run/configmaps/openshift-service-ca/service-ca.crt).

        Falls back to True (system bundle) when the cert file is absent, preserving
        existing behaviour on non-CPD deployments (AWS, IBM Cloud).
        """
        if not flag:
            return False
        ca = self.OPENPAGES_TLS_CA_CERT_PATH.strip()
        return ca if (ca and Path(ca).exists()) else True

    # ── Zen service token (CPD deployments) ─────────────────────────────────
    # When deployed inside CPD, the MCP server has no API key or username/password.
    # Instead CPD mounts a shared secret file that can be exchanged with Zen's
    # internal service_token endpoint for a short-lived bearer token.
    CPD_SHARED_SECRET_PATH: str = "/var/run/sharedsecrets/token"
    # Kubernetes namespace where CPD/Zen is deployed
    # Used to auto-construct the Zen internal URL. Required in CPD.
    ZEN_CONTROL_PLANE_NS: str = ""
    # Zen service instance ID injected by the CPD operator.
    # Used for service-instance resolution and CPD vault secret lookup.
    CPD_SERVICE_INSTANCE_ID: str = ""
    # OpenPages username the service token is issued for.
    CPD_SERVICE_TOKEN_USERNAME: str = "OpenPagesAdministrator"
    # CPD internal username used to obtain a vault-access token for reading
    # secrets from /zen-data/v2/secrets.
    CPD_VAULT_TOKEN_USERNAME: str = "coreapiinternaluser"
    # Token lifetime in minutes requested from CPD, default is 120 min (2 h).
    CPD_SERVICE_TOKEN_EXPIRY: int = 120
    # How many minutes before the CPD token actually expires to evict it from the
    # local cache, so get_token() fetches a fresh one rather than letting an
    # in-flight request hit 401.
    CPD_SERVICE_TOKEN_EXP_SKEW_MINUTES: int = 5

    # ── Zen JWT validation (CPD deployments) ────────────────────────────────
    # JWT signature validation is always active in CPD deployments. 
    #
    # The expected issuer ("iss") claim is derived from ZEN_INSTANCE_ISS +
    # CLOUD_PAK_INSTANCE_ID (injected by the CPD operator from product-configmap).
    #
    # This matches how Liberty/opapp configures mpJwt in opappStartup.sh:
    #   issuer="ZEN:{CLOUD_PAK_INSTANCE_ID}"
    #   jwksUri="https://internal-nginx-svc.{ns}.svc.cluster.local:12443/auth/jwtpublic"
    CPD_JWT_VALIDATE: bool = False   # Auto-set to True for CPD in __init__.
    # Expected issuer ("iss") claim in incoming Zen JWTs.
    # Auto-derived as "ZEN:{CLOUD_PAK_INSTANCE_ID}" when ZEN_INSTANCE_ISS=true.
    # Empty → issuer check skipped (only when ZEN_INSTANCE_ISS is not set).
    CPD_JWT_ISSUER: str = ""
    # Base URL of CPD's internal nginx. Required when DEPLOYMENT_TYPE=CPD.
    # Typically: https://internal-nginx-svc.{ns}.svc.cluster.local:12443
    CPD_INTERNAL_NGINX_BASE_URL: str = ""
    # Boolean flag injected from product-configmap by the CPD operator.
    # "true" means enforce instance-scoped issuer validation on incoming Zen JWTs.
    # Combined with CLOUD_PAK_INSTANCE_ID to derive CPD_JWT_ISSUER.
    ZEN_INSTANCE_ISS: str = ""
    # CPD instance ID injected as CLOUD_PAK_INSTANCE_ID env var by the CPD operator.
    # Used to construct the Zen JWT issuer: "ZEN:{CLOUD_PAK_INSTANCE_ID}".
    # Matches the value used by Liberty/opapp mpJwt configuration.
    CLOUD_PAK_INSTANCE_ID: str = ""
    # Public hostname of the CPD instance (from product-configmap URL_PREFIX).
    # Injected by the operator as CPD_ROUTE env var. Retained for reference but
    # not used for issuer derivation (issuer is ZEN:{CLOUD_PAK_INSTANCE_ID}).
    CPD_ROUTE: str = ""

    # SSL settings (default to True for security)
    SSL_VERIFY: bool = True

    # HTTP connection pool settings (default to reasonable values)
    HTTP_MAX_CONNECTIONS: int = 20
    
    # Logging settings (with sensible defaults)
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "json"  # Options: "json" or "text"
    LOG_FILE: Optional[str] = None
    LOG_MAX_BYTES: int = 10 * 1024 * 1024  # 10 MB default
    LOG_BACKUP_COUNT: int = 5  # Keep 5 backup files
    
    # Observability settings (default to False for optional features)
    OBSERVABILITY_ENABLED: bool = False
    
    # Metrics settings (default to False)
    METRICS_ENABLED: bool = False
    
    # Tracing settings (default to False)
    TRACING_ENABLED: bool = False
    OTLP_ENDPOINT: Optional[str] = None  # e.g., "http://localhost:4317"
    CONSOLE_TRACING: bool = False
    
    # Rate limiting settings (default to False for optional feature)
    RATE_LIMIT_ENABLED: bool = False
    RATE_LIMIT_REQUESTS_PER_MINUTE: int = 60
    RATE_LIMIT_BURST_SIZE: int = 10
    
    # Object type configuration (empty list is safe default)
    OPENPAGES_OBJECT_TYPES: List[Dict[str, Any]] = []
    # Global output format setting (loaded from object_types.json)
    OUTPUT_FORMAT: str = "json"  # Options: "text" or "json"
    
    
    # Global namespace for generic tools (empty string is safe default)
    NAMESPACE: str = ""  # Namespace prefix for generic tools (e.g., "openpages")
    
    # Tool exposure configuration (safe default)
    TOOL_EXPOSURE_MODE: str = "ontology_based"  # Options: "all", "ontology_based", "type_based"
    
    # Include all object types in schemas (safe default)
    INCLUDE_ALL_OBJECT_TYPES: bool = False  # When True, includes ALL object types from OpenPages, not just configured ones
    
    # Default currency for CURRENCY_TYPE fields (safe default)
    DEFAULT_CURRENCY: str = "USD"  # ISO 4217 currency code
    
    # Path to object types configuration file (safe default)
    OBJECT_TYPES_CONFIG_PATH: str = "src/app/config/object_types.json"
    
    # ── Vector store settings ────────────────────────────────
    VECTOR_STORE_BACKEND: str = "redis"  # redis
    
    # ── Redis vector store settings ──────────────────────────
    REDIS_HOST: str = "localhost"  # Redis server host
    REDIS_PORT: int = 6379  # Redis server port
    REDIS_DB: int = 0  # Redis database number
    REDIS_PASSWORD: Optional[SecretStr] = None  # Redis password (optional for local development)
    REDIS_USERNAME: Optional[str] = None  # Redis username (for AWS ElastiCache with ACL)
    REDIS_KEY_PREFIX: str = "vec:"  # Prefix for vector keys in the legacy Redis index
    REDIS_DIM_KEY_PREFIX: str = "vec"  # Base key prefix for per-dimension Redis indexes (e.g. 'vec1024:')
    REDIS_SSL: bool = False  # Enable TLS (required for AWS ElastiCache/MemoryDB)
    REDIS_SSL_CERT_REQS: str = "required"  # TLS cert validation: "required" | "optional" | "none"
    REDIS_SSL_CA_CERT: Optional[str] = None  # PEM CA certificate for IBM Cloud ICD TLS verification (extracted from VCAP tls.ca)
    REDIS_PIPELINE_BATCH_SIZE: int = 5000  # Pipeline batch size for Redis Cluster (handles 100K+ use cases)
    REDIS_VCAP_SERVICES_FILE: Optional[str] = None  # Path to VCAP_SERVICES file with Redis credentials
    REDIS_RISK_CACHE_TTL: int = 900  # TTL in seconds for cached risk IDs (default: 15 minutes)

    # ── CPD-only OpenPages TLS settings ───────────────────────
    # CA cert for verifying outbound HTTPS calls to the OpenPages service (openpages-*-svc:10111).
    # On CPD, OpenPages is signed by the OpenShift service-serving CA, which is a different CA
    # from the internal-tls CA (cs-ca-certificate) used by Redis/RabbitMQ.
    # The openshift-service-ca.crt ConfigMap must be mounted at this path in the Deployment.
    OPENPAGES_TLS_CA_CERT_PATH: str = "/var/run/configmaps/openshift-service-ca/service-ca.crt"

    
    # ── Chunking settings ────────────────────────────────────
    CHUNKING_ENABLED: bool = True  # Enable sentence-aware chunking for long descriptions
    CHUNKING_MAX_TOKENS: int = 400  # Max tokens per chunk (headroom below 512 model limit)
    CHUNKING_OVERLAP_TOKENS: int = 50  # Token overlap between chunks for context continuity
    
    # ── OpenPages Query settings ─────────────────────────────
    OPENPAGES_QUERY_PAGE_SIZE: int = 500  # Batch size for paginated OpenPages queries (max: 50000)
    RISK_FETCH_BATCH_SIZE: int = 100  # Batch size for fetching risks from OpenPages
    RISK_COPY_CONCURRENCY: int = Field(default=3, ge=1, le=50)  # Max simultaneous copy_content calls across all sessions
    RISK_COPY_TIMEOUT: float = 300.0  # HTTP timeout (seconds) for a single-shot risk copy call
    RISK_BULK_TIMEOUT: float = 300.0  # HTTP timeout (seconds) for a bulk update call
    
    # ── OpenAI settings ──────────────────────────────────────
    OPENAI_API_KEY: Optional[SecretStr] = None
    OPENAI_MODEL: Optional[str] = None

    # ── Skills settings ──────────────────────────────────────────
    SKILLS_ENABLED: bool = True  # Master switch: set False to disable all skill features
    SKILLS_DIR: str = "skills"  # Path to skills directory (relative to project root)
    SKILLS_MAX_FILE_SIZE: int = 50000  # Max bytes per skill file; oversized files are skipped
    
    # Token optimization settings (Phase 2) - with sensible defaults
    SCHEMA_CACHE_MAX_SIZE: int = 200  # Maximum number of schemas to cache (LRU)
    SCHEMA_CACHE_TTL: int = 3600  # Schema cache TTL in seconds (1 hour)
    ENABLE_MINIMAL_SCHEMA_MODE: bool = True  # Enable minimal schema mode by default
    CACHE_QUERY_EXAMPLES: bool = True  # Cache query examples by default
    # Maximum number of object types to list inline in tool descriptions.
    # Types beyond this limit are discoverable via openpages://catalog/object_types.
    # Increase to expose more types upfront; decrease to reduce token usage.
    OBJECT_TYPE_ENUM_LIMIT: int = 25

    # MCP session enforcement (Streamable HTTP transport, spec 2025-03-26)
    # Default to False to allow clients that do not support session headers
    MCP_SESSION_ENFORCEMENT: bool = False

    # Connect-time OpenPages access verification: at `initialize`, resolve the
    # transport credential and probe GET /api/v2/types so a caller that OpenPages
    # would reject cannot establish a session. Only active in user-auth mode.
    MCP_VERIFY_ACCESS_ON_CONNECT: bool = True

    # MCP session management settings (with sensible defaults)
    MCP_SESSION_TTL: int = 3600  # Session TTL in seconds (1 hour)
    MCP_SESSION_MAX_COUNT: int = 1000  # Maximum number of concurrent sessions
    MCP_SESSION_CLEANUP_INTERVAL: int = 300  # Cleanup task interval in seconds (5 minutes)
    MCP_SSE_MAX_CONNECTIONS: int = 2000  # Limits concurrent SSE connections (2× MCP_SESSION_MAX_COUNT default)
    MCP_RESOURCE_SUBSCRIPTION_MAX_PER_SESSION: int = 256  # Max distinct resource subscriptions per session (matches bounded queue size)
    
    # Secrets path for SaaS deployments (file-based credentials)
    SECRETS_PATH: str = os.getenv("SECRETS_PATH", "/secrets/store")
    
    # RabbitMQ configuration for SaaS schema synchronization (optional)
    RABBITMQ_ENABLED: bool = False  # Enable RabbitMQ-based schema sync
    RABBITMQ_HOST: Optional[str] = None  # RabbitMQ host
    RABBITMQ_PORT: int = 5671  # RabbitMQ port (default AMQPS)
    RABBITMQ_USER: Optional[str] = None  # RabbitMQ username (renamed from RABBITMQ_USERNAME)
    RABBITMQ_PASSWORD: Optional[str] = None  # RabbitMQ password
    RABBITMQ_METADATA_EXCHANGE: str = "op.public.metadata"  # Exchange name for metadata events
    RABBITMQ_USE_SSL: bool = True  # Use SSL/TLS for RabbitMQ connection
    RABBITMQ_VIRTUAL_HOST: str = "/"  # RabbitMQ virtual host
    MCP_SERVER_DEPLOYMENT_NAME: str = "mcp-server"  # MCP server deployment name prefix for queue naming
    SCHEMA_UPDATE_INTERVAL: int = 60  # Interval in seconds for processing schema updates
    RABBITMQ_DLQ_EXPIRES_MS: int = 3600000  # DLQ auto-delete when idle (ms); default 1 h
    RABBITMQ_QUEUE_EXPIRES_MS: int = 3600000  # Main queue auto-delete when idle (ms); default 1 h
    RABBITMQ_MANAGEMENT_PORT: int = 443  # RabbitMQ Management HTTP API port (443 for Amazon MQ, 15671 for self-hosted TLS)

    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE_PATH),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",  # Ignore extra fields from environment
    )
    
    @staticmethod
    def _read_mounted_secret(file_path: Optional[str], already_set: bool) -> Optional[str]:
        """
        Read a secret value from an explicitly configured mounted file.

        Used for the shared OAuth client id/secret. Honors only an explicit ``file_path``;
        no default path is assumed. If neither a direct value nor an explicit file is
        configured, the value stays unset (and the exchange path fails fast when it needs it).

        Args:
            file_path: Explicit path from settings (may be None).
            already_set: If True, a direct value is already configured; skip the file.

        Returns:
            The trimmed secret value, or None if not available.
        """
        if already_set or not file_path:
            return None

        try:
            secret_path = pathlib.Path(file_path)
            if not secret_path.exists():
                logger.debug(f"Mounted secret file not found: {file_path}")
                return None
            value = secret_path.read_text().strip()
            if not value:
                logger.debug(f"Mounted secret file is empty: {file_path}")
                return None
            logger.info(f"Loaded mounted secret from file: {file_path}")
            return value
        except Exception as e:  # noqa: BLE001 - never block startup on a secret read
            logger.debug(f"Failed to read mounted secret from {file_path}: {e}")
            return None

    def get_apikey_header_names(self) -> list:
        """Configured API-key header name(s), in priority order (first present wins).

        ``SUPPORTED_APIKEY_AUTH_HEADER_NAMES`` is a comma-separated list so different agent
        deployments may carry the API key under different header names. Falls back to
        the default ``X-Api-Key`` when unset/empty.
        """
        names = [h.strip() for h in self.SUPPORTED_APIKEY_AUTH_HEADER_NAMES.split(",") if h.strip()]
        return names or ["X-Api-Key"]

    def resolve_user_apikey_auth_url(self) -> str:
        """Token endpoint for exchanging a *user-presented* API key (auth type 3).

        On AWS Marketplace (``CLOUD_PROVIDER=aws``) the shared
        ``OPENPAGES_AUTHENTICATION_URL`` only accepts service-level keys, so a user's
        key passed in the API-key header (at initialize or per tool call) must be
        exchanged at the INSTANCE-specific MCSP endpoint:

            {MCSP_IAM_URL}/api/2.0/services/{OPENPAGES_INSTANCE_ID}/apikeys/token

        Every other environment (and the internal MCP→OpenPages call that exchanges
        the server's ``OPENPAGES_APIKEY``) continues to use
        ``OPENPAGES_AUTHENTICATION_URL`` unchanged.

        Raises:
            ValueError: On AWS when MCSP_IAM_URL or OPENPAGES_INSTANCE_ID is missing
                (fail-fast rather than building a malformed endpoint).
        """
        if self.CLOUD_PROVIDER.strip().lower() == "aws":
            base = self.MCSP_IAM_URL.strip().rstrip("/")
            instance_id = self.OPENPAGES_INSTANCE_ID.strip()
            missing = [
                name
                for name, value in (("MCSP_IAM_URL", base), ("OPENPAGES_INSTANCE_ID", instance_id))
                if not value
            ]
            if missing:
                raise ValueError(
                    f"CLOUD_PROVIDER=aws requires {' and '.join(missing)} to build the "
                    f"instance-specific API-key token endpoint, but "
                    f"{'it is' if len(missing) == 1 else 'they are'} unset."
                )
            return f"{base}/api/2.0/services/{instance_id}/apikeys/token"
        return self.OPENPAGES_AUTHENTICATION_URL

    def is_cpd_deployment(self) -> bool:
        """Return True when running inside a Cloud Pak for Data deployment."""
        return self.DEPLOYMENT_TYPE.strip() == "CPD"

    def uses_server_credentials(self) -> bool:
        """Whether this deployment runs entirely on the server's own credentials.

        Auth posture is driven solely by OPENPAGES_AUTH_MODE, independent of
        ENVIRONMENT (boot strategy), SERVER_MODE (transport), and OP topology:
          * "user" (default) — production-remote multi-tenant: connection gate active
            and the 4-key user-auth framework enforced; no server-cred fallback.
          * "server" — no connection gate; tool calls fall back to server credentials.

        Default is "user" (safe by default); server-credential mode must opt in with
        OPENPAGES_AUTH_MODE=server (Cloud Pak agent / local / dev).

        On-prem embedded chat must stay on "user": it receives a chat ticket like every other
        deployment, and "server" would ignore it and run all tool calls as the service account.
        """
        # Fail closed: only an explicit "server" opts out of per-user auth. Any other value
        # (a typo, an empty string) keeps the gate and the user-auth resolver active, and
        # _validate_settings() rejects it at startup.
        return self.OPENPAGES_AUTH_MODE.strip().lower() == "server"

    def verify_access_on_connect_active(self) -> bool:
        """Whether the connect-time OpenPages access probe runs.

        Active only in user-auth mode (where per-user credentials flow) and when
        MCP_VERIFY_ACCESS_ON_CONNECT is enabled. Server-credential deployments
        (dev / local / on-prem) run everything on the server's own creds and skip it.
        """
        return self.MCP_VERIFY_ACCESS_ON_CONNECT and not self.uses_server_credentials()

    def session_enforcement_effective(self) -> bool:
        """Whether Mcp-Session-Id is enforced on non-initialize requests.

        Enforced if explicitly enabled OR implied by connect-time verification:
        without session enforcement a client could skip `initialize` and call tools
        directly, bypassing the connect-time access probe.
        """
        return self.MCP_SESSION_ENFORCEMENT or self.verify_access_on_connect_active()

    def __init__(self, env_file: Optional[str] = None, **data: Any):
        """
        Initialize settings with optional custom environment file
        
        Args:
            env_file: Optional path to environment file
            data: Additional data to initialize settings with
        """
        # Determine the .env file path
        if env_file:
            env_file_path = env_file
        else:
            # Look for .env file relative to the project root (where this file is located)
            project_root = pathlib.Path(__file__).parent.parent.parent.parent
            env_file_path = project_root / ".env"
            
            # If .env doesn't exist in project root, try .env.local
            if not env_file_path.exists():
                env_local_path = project_root / ".env.local"
                if env_local_path.exists():
                    env_file_path = env_local_path
        
        # Update model config with the resolved env file path
        self.model_config["env_file"] = str(env_file_path)

        super().__init__(**data)

        # Keep dotenv values local rather than mutating os.environ. This makes the keystore
        # password configuration available on Windows while isolating Settings instances.
        self._dotenv_values = {
            key: value for key, value in dotenv_values(str(env_file_path)).items() if value is not None
        }
        
        # Read API key from file if path is provided and API key is not already set
        if self.OPENPAGES_APIKEY_FILE and not self.OPENPAGES_APIKEY:
            try:
                api_key_path = pathlib.Path(self.OPENPAGES_APIKEY_FILE)
                if not api_key_path.exists():
                    raise FileNotFoundError(f"API key file not found: {self.OPENPAGES_APIKEY_FILE}")
                
                with open(api_key_path, 'r') as f:
                    self.OPENPAGES_APIKEY = f.read().strip()
                
                if not self.OPENPAGES_APIKEY:
                    raise ValueError(f"API key file is empty: {self.OPENPAGES_APIKEY_FILE}")
                    
                # Log that we loaded from file (mask the key)
   
                logger.info(f"Loaded API key from file: {self.OPENPAGES_APIKEY_FILE}")
                
            except Exception as e:
                raise ValueError(f"Failed to read API key from {self.OPENPAGES_APIKEY_FILE}: {e}") from e

        # Read the shared OAuth client id/secret from an explicitly configured mounted
        # secret file (*_FILE). No default path is assumed; a direct env value takes
        # precedence. Left unset when neither is provided.
        client_id = self._read_mounted_secret(
            self.OPENPAGES_OAUTH_CLIENT_ID_FILE,
            already_set=bool(self.OPENPAGES_OAUTH_CLIENT_ID),
        )
        if client_id:
            self.OPENPAGES_OAUTH_CLIENT_ID = client_id

        if not self.OPENPAGES_OAUTH_CLIENT_SECRET:
            client_secret = self._read_mounted_secret(
                self.OPENPAGES_OAUTH_CLIENT_SECRET_FILE,
                already_set=False,
            )
            if client_secret:
                self.OPENPAGES_OAUTH_CLIENT_SECRET = SecretStr(client_secret)

        # Process base URL to ensure it has the correct protocol
        if self.OPENPAGES_BASE_URL and not (self.OPENPAGES_BASE_URL.startswith('http://') or self.OPENPAGES_BASE_URL.startswith('https://')):
            self.OPENPAGES_BASE_URL = f"https://{self.OPENPAGES_BASE_URL}"

        # CPD: reject unqualified hostnames at startup with a clear error.
        # CPD certs (both internal-tls and OpenShift service CA) use wildcard SANs:
        #   *.{namespace}, *.{namespace}.svc, *.{namespace}.svc.{cluster_domain}
        # A bare k8s service name (no dots) never matches any of these patterns and
        # causes a cryptic SSL hostname-mismatch at the first tool call.
        # Always use a namespace-qualified FQDN, e.g.:
        #   https://openpages-{name}.{namespace}.svc.cluster.local
        if self.is_cpd_deployment() and self.OPENPAGES_BASE_URL:
            from urllib.parse import urlparse as _urlparse
            _host = (_urlparse(self.OPENPAGES_BASE_URL).hostname or "").strip()
            if _host and "." not in _host:
                raise ValueError(
                    f"OPENPAGES_BASE_URL hostname '{_host}' is unqualified. "
                    f"CPD TLS certificates require a namespace-qualified FQDN. "
                    f"Set OPENPAGES_BASE_URL to "
                    f"https://{_host}.<namespace>.svc.cluster.local"
                )

        # Load RabbitMQ credentials (from env vars or secret files)
        self._load_rabbitmq_credentials()

        # Load object types from JSON file (non-blocking)
        self._load_object_types()
        # ── CPD Zen JWT validation auto-configuration ────────────────────────
        # JWT signature validation is always enabled for CPD deployments.
        # ZEN_INSTANCE_ISS=true additionally enforces an instance-scoped issuer
        # check — CLOUD_PAK_INSTANCE_ID must be present in that case (hard fail).
        if self.is_cpd_deployment():
            self.CPD_JWT_VALIDATE = True
            logger.info("CPD deployment: Zen JWT validation enabled")

        if self.ZEN_INSTANCE_ISS.strip().lower() == "true":
            instance_id = self.CLOUD_PAK_INSTANCE_ID.strip()
            if not instance_id:
                raise ValueError(
                    "ZEN_INSTANCE_ISS=true but CLOUD_PAK_INSTANCE_ID is not set. "
                )
            if not self.CPD_JWT_ISSUER:
                self.CPD_JWT_ISSUER = f"ZEN:{instance_id}"
                logger.info(
                    "ZEN_INSTANCE_ISS=true: derived CPD_JWT_ISSUER=%s",
                    self.CPD_JWT_ISSUER,
                )

        # Placed AFTER every loader above so one pass covers env, .env and the *_FILE /
        # SECRETS_PATH mechanisms alike, and BEFORE _validate_settings() so validation sees real
        # credentials rather than ciphertext. Idempotent: a decrypted value loses the marker.
        self._decrypt_encoded_settings()

        # Validate mandatory settings
        self._validate_settings()

    def _decrypt_encoded_settings(self) -> None:
        """Resolve every ``{enc}...`` setting in place using the configured keystore.

        Any string setting may carry the ``{enc}`` marker; see ``src/app/config/crypto.py`` and
        the ``manage_secrets.py`` CLI.

        Installs that do not use encryption are untouched: with no ``{enc}`` value present
        this returns immediately.

        Once a value *does* carry the marker, every way of failing to decrypt it is fatal at
        startup — no password configured, the keystore file absent, or the ciphertext not
        opening. The absent-keystore case is the easy one to hit: ``docker-compose.yml``
        always sets ``OP_MCP_KEYSTORE_PATH``, so forgetting to mount ``./secrets`` leaves the
        path configured but the file missing. Continuing would leave ciphertext sitting in
        ``OPENPAGES_PASSWORD`` and surface as a confusing 401 hours later, far from the cause.
        """
        encrypted: List[tuple[str, str]] = []
        for name in type(self).model_fields:
            value = getattr(self, name, None)
            if crypto.is_encrypted(value):
                # ``is_encrypted`` is a TypeGuard, so ``value`` is a str from here on.
                encrypted.append((name, value))
        if not encrypted:
            return

        crypto_environment = {**self._dotenv_values, **os.environ}
        password = crypto.keystore_password(crypto_environment)
        path = crypto.keystore_path(crypto_environment)
        if password is None or not path.exists():
            # Name the settings, never their values.
            names = ", ".join(sorted(name for name, _ in encrypted))
            raise crypto.SecretsError(
                f"{len(encrypted)} setting(s) are {{enc}}-encrypted but no keystore is "
                f"available to decrypt them: {names}. Looked for the keystore at {path} "
                f"(override with ${crypto.KEYSTORE_PATH_ENV}); set its password via "
                f"${crypto.KEYSTORE_PASSWORD_FILE_ENV} (preferred, mode 0600) or "
                f"${crypto.KEYSTORE_PASSWORD_ENV}."
            )

        private_key = crypto.load_keystore(path, password)
        for name, value in encrypted:
            # Never log the setting's value — only its name.
            setattr(self, name, crypto.decrypt_value(value, name, private_key))
        logger.info("Decrypted %d configuration setting(s) from the keystore", len(encrypted))
    
    def _read_secret_file(self, filename: str) -> Optional[str]:
        """
        Read a plain text secret file from SECRETS_PATH.
        
        Args:
            filename: Name of the secret file to read (e.g., 'RABBITMQ_HOST')
            
        Returns:
            Secret value or None if file doesn't exist or read fails
        """
        file_path = None
        try:
            file_path = Path(self.SECRETS_PATH) / filename
            if file_path.exists():
                content = file_path.read_text().strip()
                
                # Basic validation - ensure not empty
                if not content:
                    raise ValueError("Secret file is empty")
                
                return content
        except Exception as e:
            # Use print to stderr to avoid polluting stdout in stdio mode
            import sys
            print(
                f"Warning: Failed to read secret file {file_path}: {type(e).__name__}: {e}",
                file=sys.stderr
            )
        return None
    
    def _load_rabbitmq_credentials(self) -> None:
        """
        Load RabbitMQ credentials from environment variables or K8s mounted secret files.

        Priority:
        1. Environment variables (RABBITMQ_HOST, RABBITMQ_PORT, RABBITMQ_USER, RABBITMQ_PASSWORD)
        2. Secret files in SECRETS_PATH (for SaaS / CP4D K8s deployments)

        Note: Pydantic BaseSettings automatically loads environment variables into fields,
        but we need to explicitly check and load from files for K8s mounted secret deployments.
        """
        # Check if environment variables are already loaded by Pydantic
        # If not set, try reading from secret files (K8s mounted secrets)
        if not self.RABBITMQ_HOST:
            host = self._read_secret_file("RABBITMQ_HOST")
            if host:
                self.RABBITMQ_HOST = host
                logger.debug("Loaded RABBITMQ_HOST from K8s mounted secret file")

        # For port, check if it's still the default value and no env var was set
        if self.RABBITMQ_PORT == 5671 and not os.getenv("RABBITMQ_PORT"):
            port_str = self._read_secret_file("RABBITMQ_PORT")
            if port_str:
                try:
                    self.RABBITMQ_PORT = int(port_str)
                    logger.debug("Loaded RABBITMQ_PORT from K8s mounted secret file")
                except ValueError:
                    logger.warning("Invalid RABBITMQ_PORT value in K8s mounted secret file: %s", port_str)

        if not self.RABBITMQ_USER:
            user = self._read_secret_file("RABBITMQ_USER")
            if user:
                self.RABBITMQ_USER = user
                logger.debug("Loaded RABBITMQ_USER from K8s mounted secret file")

        if not self.RABBITMQ_PASSWORD:
            password = self._read_secret_file("RABBITMQ_PASSWORD")
            if password:
                self.RABBITMQ_PASSWORD = password
                logger.debug("Loaded RABBITMQ_PASSWORD from K8s mounted secret file")
    
    def get_rabbitmq_routing_key(self) -> str:
        """
        Construct RabbitMQ routing key from OpenPages account and instance IDs.
        
        Format: v1.account.{OPENPAGES_ACCOUNT_ID}.instance.{OPENPAGES_INSTANCE_ID}.#
        
        Returns:
            Constructed routing key string
            
        Raises:
            ValueError: If OPENPAGES_ACCOUNT_ID or OPENPAGES_INSTANCE_ID is not set
        """
        if not self.OPENPAGES_ACCOUNT_ID:
            raise ValueError(
                "OPENPAGES_ACCOUNT_ID is required for RabbitMQ routing key construction. "
                "Please set it in your .env file."
            )
        
        if not self.OPENPAGES_INSTANCE_ID:
            raise ValueError(
                "OPENPAGES_INSTANCE_ID is required for RabbitMQ routing key construction. "
                "Please set it in your .env file."
            )
        
        return f"v1.account.{self.OPENPAGES_ACCOUNT_ID}.instance.{self.OPENPAGES_INSTANCE_ID}.#"

    def _validate_settings(self) -> None:
        """
        Validate mandatory settings and provide helpful error messages.
        
        This method checks that all required configuration is present for the server
        to function properly. It provides clear error messages to help users fix
        configuration issues.
        
        Raises:
            ValueError: If mandatory settings are missing or invalid
        """
        import sys
        
        errors = []
        
        # Validate OpenPages base URL (mandatory)
        if not self.OPENPAGES_BASE_URL:
            errors.append(
                "OPENPAGES_BASE_URL is required. "
                "Please set it in your .env file or environment variables. "
                "Example: OPENPAGES_BASE_URL=https://your-openpages-instance.com"
            )
        
        # Validate auth mode: it decides whether the connection gate and per-user auth apply,
        # so an unrecognised value must stop startup rather than silently pick a mode.
        if self.OPENPAGES_AUTH_MODE.strip().lower() not in ("user", "server"):
            errors.append(
                f"OPENPAGES_AUTH_MODE must be 'user' or 'server', got '{self.OPENPAGES_AUTH_MODE}'. "
                "Please set it in your .env file."
            )

        # Validate authentication type
        if self.OPENPAGES_AUTHENTICATION_TYPE not in ["basic", "bearer"]:
            errors.append(
                f"OPENPAGES_AUTHENTICATION_TYPE must be 'basic' or 'bearer', got '{self.OPENPAGES_AUTHENTICATION_TYPE}'. "
                "Please set it in your .env file."
            )
        
        # Validate authentication credentials based on type
        if self.OPENPAGES_AUTHENTICATION_TYPE == "basic":
            if not self.OPENPAGES_USERNAME or not self.OPENPAGES_PASSWORD:
                errors.append(
                    "OPENPAGES_USERNAME and OPENPAGES_PASSWORD are required for basic authentication. "
                    "Please set them in your .env file."
                )
        elif self.OPENPAGES_AUTHENTICATION_TYPE == "bearer":
            if not self.OPENPAGES_AUTHENTICATION_URL:
                errors.append(
                    "OPENPAGES_AUTHENTICATION_URL is required for bearer authentication. "
                    "Please set it in your .env file. "
                    "Example: OPENPAGES_AUTHENTICATION_URL=https://iam.cloud.ibm.com/identity/token"
                )
            
            if self.is_cpd_deployment():
                # CPD authentication uses the Zen service token path (preferred) or
                # falls back to username/password. Validate that one of the two is viable.
                zen_ns      = self.ZEN_CONTROL_PLANE_NS.strip()
                zen_secret  = self.CPD_SHARED_SECRET_PATH.strip()
                zen_file_ok = bool(zen_secret and pathlib.Path(zen_secret).exists())

                if not zen_ns:
                    errors.append(
                        "DEPLOYMENT_TYPE=CPD requires ZEN_CONTROL_PLANE_NS to be set "
                        "so the server can reach the Zen internal service-token endpoint."
                    )
                elif not zen_file_ok:
                    errors.append(
                        f"DEPLOYMENT_TYPE=CPD: the Zen shared secret file was not found at "
                        f"CPD_SHARED_SECRET_PATH='{zen_secret}'. "
                    )

            else:
                # IBM Cloud IAM / MCSP uses API key; CP4D bearer auth can use username/password
                if not self.OPENPAGES_APIKEY and not (self.OPENPAGES_USERNAME and self.OPENPAGES_PASSWORD):
                    errors.append(
                        "OPENPAGES_APIKEY or (OPENPAGES_USERNAME and OPENPAGES_PASSWORD) is required for bearer authentication. "
                        "Please set it in your .env file or as a K8s mounted secret."
                    )

        # Validate CPD JWT validation prerequisites — CPD_INTERNAL_NGINX_BASE_URL is
        # required to build the JWKS endpoint. 
        if self.is_cpd_deployment():
            if not self.CPD_INTERNAL_NGINX_BASE_URL.strip():
                errors.append(
                    "DEPLOYMENT_TYPE=CPD requires CPD_INTERNAL_NGINX_BASE_URL "
                    "to be set so incoming Zen JWTs can be verified against Zen's public keys. "
                    "Without it JWT signature validation cannot run."
                )

        # Validate TLS settings when TLS is enabled.
        if self.TLS_ENABLED:
            if not pathlib.Path(self.TLS_CERT_FILE).exists():
                errors.append(
                    f"TLS_CERT_FILE '{self.TLS_CERT_FILE}' does not exist. "
                    "Ensure the TLS certificate is mounted at the configured path."
                )
            if not pathlib.Path(self.TLS_KEY_FILE).exists():
                errors.append(
                    f"TLS_KEY_FILE '{self.TLS_KEY_FILE}' does not exist. "
                    "Ensure the TLS private key is mounted at the configured path."
                )

        # Validate port number
        if not (1 <= self.PORT <= 65535):
            errors.append(
                f"PORT must be between 1 and 65535, got {self.PORT}. "
                "Please set a valid port number in your .env file."
            )
        
        # Validate log level
        valid_log_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        if self.LOG_LEVEL.upper() not in valid_log_levels:
            print(
                f"Warning: LOG_LEVEL '{self.LOG_LEVEL}' is not valid. "
                f"Valid options are: {', '.join(valid_log_levels)}. "
                f"Defaulting to INFO.",
                file=sys.stderr
            )
            self.LOG_LEVEL = "INFO"
        
        # Validate log format
        if self.LOG_FORMAT not in ["json", "text"]:
            print(
                f"Warning: LOG_FORMAT '{self.LOG_FORMAT}' is not valid. "
                f"Valid options are: json, text. Defaulting to json.",
                file=sys.stderr
            )
            self.LOG_FORMAT = "json"
        
        # Validate server mode
        if self.SERVER_MODE not in ["remote", "local"]:
            print(
                f"Warning: SERVER_MODE '{self.SERVER_MODE}' is not valid. "
                f"Valid options are: remote, local. Defaulting to remote.",
                file=sys.stderr
            )
            self.SERVER_MODE = "remote"
        
        # Validate tool exposure mode
        valid_exposure_modes = ["all", "ontology_based", "type_based"]
        if self.TOOL_EXPOSURE_MODE not in valid_exposure_modes:
            print(
                f"Warning: TOOL_EXPOSURE_MODE '{self.TOOL_EXPOSURE_MODE}' is not valid. "
                f"Valid options are: {', '.join(valid_exposure_modes)}. "
                f"Defaulting to ontology_based.",
                file=sys.stderr
            )
            self.TOOL_EXPOSURE_MODE = "ontology_based"
        
        # Validate numeric settings have reasonable values
        if self.RATE_LIMIT_REQUESTS_PER_MINUTE < 1:
            print(
                f"Warning: RATE_LIMIT_REQUESTS_PER_MINUTE must be at least 1, got {self.RATE_LIMIT_REQUESTS_PER_MINUTE}. "
                f"Defaulting to 60.",
                file=sys.stderr
            )
            self.RATE_LIMIT_REQUESTS_PER_MINUTE = 60
        
        if self.RATE_LIMIT_BURST_SIZE < 1:
            print(
                f"Warning: RATE_LIMIT_BURST_SIZE must be at least 1, got {self.RATE_LIMIT_BURST_SIZE}. "
                f"Defaulting to 10.",
                file=sys.stderr
            )
            self.RATE_LIMIT_BURST_SIZE = 10
        
        if self.SCHEMA_CACHE_MAX_SIZE < 1:
            print(
                f"Warning: SCHEMA_CACHE_MAX_SIZE must be at least 1, got {self.SCHEMA_CACHE_MAX_SIZE}. "
                f"Defaulting to 200.",
                file=sys.stderr
            )
            self.SCHEMA_CACHE_MAX_SIZE = 200
        
        if self.SCHEMA_CACHE_TTL < 0:
            print(
                f"Warning: SCHEMA_CACHE_TTL must be non-negative, got {self.SCHEMA_CACHE_TTL}. "
                f"Defaulting to 3600.",
                file=sys.stderr
            )
            self.SCHEMA_CACHE_TTL = 3600
        
        if self.MCP_SESSION_TTL < 1:
            print(
                f"Warning: MCP_SESSION_TTL must be at least 1, got {self.MCP_SESSION_TTL}. "
                f"Defaulting to 3600.",
                file=sys.stderr
            )
            self.MCP_SESSION_TTL = 3600
        
        if self.MCP_SESSION_MAX_COUNT < 1:
            print(
                f"Warning: MCP_SESSION_MAX_COUNT must be at least 1, got {self.MCP_SESSION_MAX_COUNT}. "
                f"Defaulting to 1000.",
                file=sys.stderr
            )
            self.MCP_SESSION_MAX_COUNT = 1000
        
        if self.MCP_SESSION_CLEANUP_INTERVAL < 1:
            print(
                f"Warning: MCP_SESSION_CLEANUP_INTERVAL must be at least 1, got {self.MCP_SESSION_CLEANUP_INTERVAL}. "
                f"Defaulting to 300.",
                file=sys.stderr
            )
            self.MCP_SESSION_CLEANUP_INTERVAL = 300

        # If there are any critical errors, raise an exception
        if errors:
            error_message = "\n\n" + "=" * 80 + "\n"
            error_message += "CONFIGURATION ERROR: Missing or invalid mandatory settings\n"
            error_message += "=" * 80 + "\n\n"
            error_message += "The following configuration issues must be fixed:\n\n"
            for i, error in enumerate(errors, 1):
                error_message += f"{i}. {error}\n\n"
            error_message += "=" * 80 + "\n"
            error_message += "Please check your .env file or environment variables.\n"
            error_message += "See .env.example for a complete configuration template.\n"
            error_message += "=" * 80 + "\n"
            
            # Print to stderr for visibility
            print(error_message, file=sys.stderr)
            raise ValueError("Configuration validation failed. See error messages above.")
    
    def _load_object_types(self) -> None:
        """
        Load object types from JSON configuration file
        
        Reads the object_types.json file and populates the OPENPAGES_OBJECT_TYPES
        list with configured object type definitions. Also loads global settings
        like output format.
        
        This method is designed to be non-blocking - if the configuration file
        is missing or invalid, the server will still start with default settings.
        
        Note: Uses sys.stderr for output to avoid polluting stdout in stdio mode.
        """
        import sys
        
        try:
            # Get the path to the object_types.json file
            config_path = pathlib.Path(self.OBJECT_TYPES_CONFIG_PATH)
            
            # If path is not absolute, make it relative to the project root
            if not config_path.is_absolute():
                # Try to find the config file in multiple locations
                possible_paths = [
                    pathlib.Path(__file__).parent.parent.parent.parent / config_path,  # Project root
                    pathlib.Path(__file__).parent / config_path,  # Config directory
                    pathlib.Path.cwd() / config_path,  # Current working directory
                ]
                
                config_path = None
                for path in possible_paths:
                    if path.exists():
                        config_path = path
                        break
                
                if not config_path:
                    # Use stderr to avoid polluting stdout in stdio mode
                    print(
                        f"WARNING: Object types configuration not found at {self.OBJECT_TYPES_CONFIG_PATH}. "
                        f"Server will start with limited functionality (query tool only).",
                        file=sys.stderr
                    )
                    return
                    
            if not config_path.exists():
                print(
                    f"WARNING: Object types configuration not found at {config_path}. "
                    f"Server will start with limited functionality (query tool only).",
                    file=sys.stderr
                )
                return
                
            # Load the configuration from the file
            with open(config_path, 'r', encoding='utf-8') as f:
                try:
                    config_data = json.load(f)
                    
                    # Validate that config_data is a dictionary
                    if not isinstance(config_data, dict):
                        print(
                            f"Warning: Object types configuration file must contain a JSON object, got {type(config_data).__name__}. "
                            f"Using default settings.",
                            file=sys.stderr
                        )
                        return
                    
                    # Load object types (with validation)
                    object_types = config_data.get('object_types', [])
                    if isinstance(object_types, list):
                        self.OPENPAGES_OBJECT_TYPES = object_types
                        print(f"Loaded {len(self.OPENPAGES_OBJECT_TYPES)} object types from {config_path}", file=sys.stderr)
                    else:
                        print(
                            f"Warning: 'object_types' in configuration file must be a list, got {type(object_types).__name__}. "
                            f"Using empty list.",
                            file=sys.stderr
                        )
                        self.OPENPAGES_OBJECT_TYPES = []
                    
                    # Load global settings if present
                    global_settings = config_data.get('global_settings', {})
                    
                    if not isinstance(global_settings, dict):
                        print(
                            f"Warning: 'global_settings' in configuration file must be an object, got {type(global_settings).__name__}. "
                            f"Using default global settings.",
                            file=sys.stderr
                        )
                        global_settings = {}
                    
                    # Load output_format from object_types.json (if not explicitly passed to constructor)
                    if 'OUTPUT_FORMAT' not in self.model_fields_set:
                        output_format = global_settings.get('output_format', 'json')
                        if output_format in ['json', 'text']:
                            self.OUTPUT_FORMAT = output_format
                            print(f"Loaded global output format: {self.OUTPUT_FORMAT}", file=sys.stderr)
                        else:
                            print(
                                f"Warning: Invalid output_format '{output_format}' in configuration file. "
                                f"Valid options are: json, text. Using default: json",
                                file=sys.stderr
                            )
                            self.OUTPUT_FORMAT = 'json'
                    
                    # Load namespace if present
                    if 'namespace' in global_settings and 'NAMESPACE' not in self.model_fields_set:
                        namespace = global_settings['namespace']
                        if isinstance(namespace, str):
                            self.NAMESPACE = namespace
                            print(f"Loaded global namespace: {self.NAMESPACE}", file=sys.stderr)
                        else:
                            print(
                                f"Warning: 'namespace' in configuration file must be a string, got {type(namespace).__name__}. "
                                f"Using empty namespace.",
                                file=sys.stderr
                            )
                    
                    # Load tool exposure mode if present
                    if 'tool_exposure_mode' in global_settings and 'TOOL_EXPOSURE_MODE' not in self.model_fields_set:
                        tool_mode = global_settings['tool_exposure_mode']
                        valid_modes = ['all', 'ontology_based', 'type_based']
                        if tool_mode in valid_modes:
                            self.TOOL_EXPOSURE_MODE = tool_mode
                            print(f"Loaded tool exposure mode: {self.TOOL_EXPOSURE_MODE}", file=sys.stderr)
                        else:
                            print(
                                f"Warning: Invalid tool_exposure_mode '{tool_mode}' in configuration file. "
                                f"Valid options are: {', '.join(valid_modes)}. Using default: ontology_based",
                                file=sys.stderr
                            )
                    
                    # Load include_all_object_types if present
                    if 'include_all_object_types' in global_settings and 'INCLUDE_ALL_OBJECT_TYPES' not in self.model_fields_set:
                        include_all = global_settings['include_all_object_types']
                        if isinstance(include_all, bool):
                            self.INCLUDE_ALL_OBJECT_TYPES = include_all
                            print(f"Loaded include_all_object_types: {self.INCLUDE_ALL_OBJECT_TYPES}", file=sys.stderr)
                        else:
                            print(
                                f"Warning: 'include_all_object_types' in configuration file must be a boolean, got {type(include_all).__name__}. "
                                f"Using default: False",
                                file=sys.stderr
                            )
                    
                except json.JSONDecodeError as e:
                    print(
                        f"Error: Failed to parse object types configuration file as JSON: {e}. "
                        f"Server will start with default settings. "
                        f"Please check the file syntax at: {config_path}",
                        file=sys.stderr
                    )
                except Exception as e:
                    print(
                        f"Error: Unexpected error while reading configuration file: {e}. "
                        f"Server will start with default settings.",
                        file=sys.stderr
                    )
        except Exception as e:
            print(
                f"Error: Failed to load object types configuration: {e}. "
                f"Server will start with default settings.",
                file=sys.stderr
            )

# Create settings instance with default .env file
settings = Settings()

# Function to create settings with custom env file
def create_settings(env_file: str) -> Settings:
    """
    Create settings instance with custom environment file
    
    Args:
        env_file: Path to environment file
        
    Returns:
        Settings instance with values from the specified environment file
    """
    return Settings(env_file=env_file)

# Made with Bob

