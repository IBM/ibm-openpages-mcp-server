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
RabbitMQ Client for Schema Synchronization (aio-pika implementation)

This module provides an async RabbitMQ consumer using aio-pika library,
which offers built-in resilience features including:
- Automatic reconnection with fixed 5-second interval
- Connection and channel pooling
- Robust connection management
- Built-in heartbeat handling

This replaces the previous pika-based implementation with significantly
less code and better reliability.
"""
import asyncio
import json
import os
import re
import socket
import ssl
import threading
from typing import Dict, Any, Optional, Callable
from datetime import datetime
from urllib.parse import quote

import aio_pika
import httpx
from aio_pika import connect_robust, ExchangeType
from aio_pika.abc import AbstractRobustConnection, AbstractRobustChannel, AbstractQueue
from aiormq.exceptions import ChannelNotFoundEntity

from src.app.observability.logger import get_logger

logger = get_logger(__name__)


class RabbitMQClient:
    """
    Async RabbitMQ consumer using aio-pika with built-in resilience.
    
    Features:
    - Automatic reconnection (built into aio-pika)
    - Durable queues and messages
    - Dead letter queue for failed messages
    - Connection pooling and channel management
    - Async/await native support
    """
    
    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        exchange_name: str,
        routing_key: str,
        deployment_name: str,
        use_ssl: bool = True,
        virtual_host: str = "/",
        dlq_expires_ms: int = 86400000,
        management_port: int = 443,
        queue_expires_ms: int = 86400000,
    ):
        """
        Initialize RabbitMQ client.
        
        Args:
            host: RabbitMQ server hostname
            port: RabbitMQ server port
            username: RabbitMQ username
            password: RabbitMQ password
            exchange_name: Exchange name for metadata events
            routing_key: Routing key for queue binding
            deployment_name: Unique deployment identifier for queue naming
            use_ssl: Whether to use SSL/TLS connection
            virtual_host: RabbitMQ virtual host
            dlq_expires_ms: Queue-idle TTL for DLQs in milliseconds (default 24 h).
                            Orphaned DLQs are auto-deleted by RabbitMQ after this
                            period with no active consumer.
            management_port: RabbitMQ Management HTTP API port.
                             443 for Amazon MQ (HTTPS), 15671 for self-hosted TLS,
                             15672 for self-hosted plain HTTP.
            queue_expires_ms: Queue-idle TTL for the main consumer queue in
                              milliseconds (default 24 h). Shared by connect()
                              and _redeclare_queues() to keep both sites in sync.
        """
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.exchange_name = exchange_name
        self.routing_key = routing_key
        self.deployment_name = deployment_name
        self.use_ssl = use_ssl
        self.virtual_host = virtual_host
        self.dlq_expires_ms = dlq_expires_ms
        self.management_port = management_port
        self.queue_expires_ms = queue_expires_ms

        # Generate unique queue name: {deployment_name}-{hostname}-{pid}
        # In Kubernetes, hostname is the pod name, ensuring uniqueness per pod
        hostname = socket.gethostname()
        pid = os.getpid()
        # Shared suffix across all clients on this pod; used to exclude sibling DLQs from cleanup.
        self._pod_dlq_suffix = f"{hostname}-{pid}.dlq"
        self.queue_name = f"{deployment_name}-{hostname}-{pid}"
        self.dlx_name = f"{exchange_name}.dlx"
        self.dlq_name = f"{self.queue_name}.dlq"

        # Matches any DLQ for this deployment; _cleanup_stale_dlqs excludes current pod via _pod_dlq_suffix.
        self._stale_dlq_pattern: re.Pattern = re.compile(
            r"^" + re.escape(deployment_name) + r"-.+\.dlq$"
        )
        
        # Connection objects (managed by aio-pika)
        self.connection: Optional[AbstractRobustConnection] = None
        self.channel: Optional[AbstractRobustChannel] = None
        self.queue: Optional[AbstractQueue] = None
        
        # Event callback
        self.event_callback: Optional[Callable[[Dict[str, Any]], None]] = None
        
        # Statistics
        self.messages_received = 0
        self.messages_processed = 0
        self.messages_failed = 0
        
        # State tracking
        self.is_running = False
        self._consumer_task: Optional[asyncio.Task] = None
        
        logger.info(
            "RabbitMQ client initialized (aio-pika)",
            extra_fields={
                "host": host,
                "port": port,
                "exchange": exchange_name,
                "routing_key": routing_key,
                "queue": self.queue_name,
                "use_ssl": use_ssl
            }
        )
    
    def set_event_callback(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        """
        Set callback function for processing metadata events.
        
        Args:
            callback: Function to call when metadata event is received
        """
        self.event_callback = callback
        logger.debug("Event callback registered")
    
    async def connect(self) -> None:
        """
        Connect to RabbitMQ and setup queue/exchange.
        
        Uses aio-pika's connect_robust which provides automatic reconnection.
        """
        try:
            logger.info("Connecting to RabbitMQ...")

            # Determine cloud provider once — CPD needs special TLS handling
            from src.app.config.settings import settings as _settings
            is_cp4d = (_settings.CLOUD_PROVIDER or "").strip().lower() == "cp4d"

            # Create SSL context with custom CA certificate (same as pika version)
            ssl_context = None
            if self.use_ssl:
                # CPD only: cert is mounted at /var/run/certs/certificate.pem.
                # For all other environments the env var or the non-CPD default is used.
                if is_cp4d:
                    ca_cert_path = os.getenv('RABBITMQ_SSL_CA_CERT', '/var/run/certs/certificate.pem')
                else:
                    ca_cert_path = os.getenv('RABBITMQ_SSL_CA_CERT', '/etc/pki/tls/certs/ca.crt')

                # Check if CA certificate exists
                if os.path.exists(ca_cert_path):
                    logger.info(f"Using custom CA certificate: {ca_cert_path}")
                    ssl_context = ssl.create_default_context(cafile=ca_cert_path)
                else:
                    logger.warning(f"CA certificate not found at {ca_cert_path}, using default SSL context")
                    ssl_context = ssl.create_default_context()

                # CPD only: the RabbitMQ broker uses a cluster-internal self-signed cert
                # whose CN does not match the in-cluster service hostname.
                # check_hostname=False prevents the mismatch error without disabling
                # certificate verification (the CA cert is still validated above).
                # AWS and IBM Cloud use publicly-trusted certs — no change for them.
                if is_cp4d:
                    ssl_context.check_hostname = False
                    logger.info("CPD: RabbitMQ TLS check_hostname disabled for cluster self-signed cert")

                # Optional: Add client certificates if available
                client_cert = os.getenv('RABBITMQ_SSL_CLIENT_CERT')
                client_key = os.getenv('RABBITMQ_SSL_CLIENT_KEY')
                if client_cert and client_key and os.path.exists(client_cert) and os.path.exists(client_key):
                    logger.info(f"Loading client certificate: {client_cert}")
                    ssl_context.load_cert_chain(client_cert, client_key)
            
            # URL-encode username and password to handle special characters
            # (e.g., @, :, /, ?, #, %) that would break URL parsing
            encoded_username = quote(self.username, safe='')
            encoded_password = quote(self.password, safe='')
            
            # Build connection URL with encoded credentials
            protocol = "amqps" if self.use_ssl else "amqp"
            url = f"{protocol}://{encoded_username}:{encoded_password}@{self.host}:{self.port}/{self.virtual_host}" #pragma: allowlist secret
            
            logger.info(
                "RabbitMQ connection: host=%s port=%s ssl=%s ca_cert_path=%s",
                self.host,
                self.port,
                self.use_ssl,
                ca_cert_path if self.use_ssl else "n/a",
            )
            self.connection = await connect_robust(
                url,
                timeout=30,
                reconnect_interval=5.0,  # Production-grade: retry every 5 seconds
                fail_fast=False,
                ssl_context=ssl_context
            )
            
            # Add connection state callbacks for visibility
            self.connection.reconnect_callbacks.add(self._on_reconnect_callback)
            self.connection.close_callbacks.add(self._on_close_callback)
            
            # Create channel (also robust - auto-recovers)
            self.channel = await self.connection.channel()
            await self.channel.set_qos(prefetch_count=10)  # Process up to 10 messages concurrently
            
            # Declare exchange (idempotent)
            exchange = await self.channel.declare_exchange(
                self.exchange_name,
                ExchangeType.TOPIC,
                durable=True
            )
            
            # Declare dead letter exchange
            dlx = await self.channel.declare_exchange(
                self.dlx_name,
                ExchangeType.TOPIC,
                durable=True
            )
            
            # Clean up stale DLQs from previous pods before declaring our own.
            await self._cleanup_stale_dlqs()

            # Declare dead letter queue
            dlq = await self.channel.declare_queue(
                self.dlq_name,
                durable=True,
                arguments={
                    "x-message-ttl": 86400000,  # 24 hours — messages expire
                    "x-expires": self.dlq_expires_ms,  # queue auto-deletes when idle
                    "x-max-length": 1000,  # Max 1000 messages
                    "x-overflow": "drop-head"  # Drop oldest when full
                }
            )
            
            # Bind DLQ to DLX
            await dlq.bind(dlx, routing_key=f"{self.routing_key}.failed")
            
            # Declare main queue with DLX configuration
            self.queue = await self.channel.declare_queue(
                self.queue_name,
                durable=True,  # Survives RabbitMQ restart
                auto_delete=False,  # Persists during reconnection
                arguments={
                    "x-message-ttl": 3600000,  # 1 hour message TTL
                    "x-expires": self.queue_expires_ms,  # queue auto-deletes when idle
                    "x-dead-letter-exchange": self.dlx_name,
                    "x-dead-letter-routing-key": f"{self.routing_key}.failed"
                }
            )
            
            # Bind queue to exchange
            await self.queue.bind(exchange, routing_key=self.routing_key)
            
            logger.info(
                "Connected to RabbitMQ successfully",
                extra_fields={
                    "queue": self.queue_name,
                    "exchange": self.exchange_name,
                    "routing_key": self.routing_key,
                    "dlq": self.dlq_name
                }
            )
            
        except Exception as e:
            logger.error(
                f"Failed to connect to RabbitMQ: {e}",
                extra_fields={"error": str(e), "error_type": type(e).__name__}
            )
            raise
    
    async def _cleanup_stale_dlqs(self) -> None:
        """
        Delete DLQs left behind by previous pods of this deployment.

        Uses the RabbitMQ Management HTTP API to list queues matching
        ``{deployment_name}-*.dlq``, excludes this pod's own DLQs, and
        deletes the rest via a dedicated throw-away AMQP channel.

        A separate channel is used so that a channel-level AMQP error
        (e.g. PRECONDITION_FAILED) never closes self.channel and never
        blocks the queue declarations that follow in connect().

        Cleanup is best-effort: any error is logged and startup continues.
        """
        if not self.connection:
            return

        deleted: list[str] = []

        try:
            # ----------------------------------------------------------
            # Step 1: list all queues via Management HTTP API
            # ----------------------------------------------------------
            protocol = "https" if self.use_ssl else "http"
            vhost_encoded = quote(self.virtual_host, safe="")
            mgmt_url = (
                f"{protocol}://{self.host}:{self.management_port}"
                f"/api/queues/{vhost_encoded}"
                "?columns=name,consumers"
            )

            # Log the sanitised URL (credentials are never in the URL).
            logger.info(
                "Stale DLQ cleanup: querying Management API",
                extra_fields={
                    "mgmt_url": mgmt_url,
                    "dlq_pattern": self._stale_dlq_pattern.pattern,
                    "own_dlq": self.dlq_name,
                    "deployment": self.deployment_name,
                },
            )

            # Mirror the CA cert logic used by the AMQP connection.
            # Default to self.use_ssl so plain-HTTP deployments get verify=False.
            ssl_verify: bool | str = self.use_ssl
            if self.use_ssl:
                ca_cert_path = os.getenv("RABBITMQ_SSL_CA_CERT", "/etc/pki/tls/certs/ca.crt")
                if os.path.exists(ca_cert_path):
                    ssl_verify = ca_cert_path

            async with httpx.AsyncClient(
                auth=(self.username, self.password),
                verify=ssl_verify,
                timeout=10,
            ) as http:
                response = await http.get(mgmt_url)
                response.raise_for_status()
                all_queues: list[dict] = response.json()

            # ----------------------------------------------------------
            # Step 2: filter to stale DLQs for this deployment
            # ----------------------------------------------------------
            # Grab all .dlq names from the response — lets us diagnose
            # pattern mismatches without having to re-run anything.
            all_dlq_names = [
                q["name"] for q in all_queues if q.get("name", "").endswith(".dlq")
            ]

            stale = [
                q["name"] for q in all_queues
                if self._stale_dlq_pattern.match(q["name"])        # matches {deployment}-*.dlq
                and not q["name"].endswith(self._pod_dlq_suffix)   # exclude this pod's DLQs
                and q.get("consumers", 0) == 0                     # no active consumer
            ]

            skipped_in_use = [
                q["name"] for q in all_queues
                if self._stale_dlq_pattern.match(q["name"])
                and not q["name"].endswith(self._pod_dlq_suffix)
                and q.get("consumers", 0) != 0
            ]

            logger.info(
                "Management API: stale DLQ scan complete",
                extra_fields={
                    "total_queues": len(all_queues),
                    "total_dlqs_in_response": len(all_dlq_names),
                    # first 10 .dlq names so a pattern mismatch is visible
                    "sample_dlqs_in_response": all_dlq_names[:10],
                    "stale_dlqs_found": len(stale),
                    "stale_dlqs_skipped_in_use": len(skipped_in_use),
                    "deployment": self.deployment_name,
                    "dlq_pattern": self._stale_dlq_pattern.pattern,
                },
            )

            # ----------------------------------------------------------
            # Step 3: delete each stale DLQ via AMQP queue.delete
            # ----------------------------------------------------------
            # Dedicated channel — a PRECONDITION_FAILED error closes the
            # channel it was issued on; keeping deletes off self.channel
            # ensures connect() can proceed regardless.
            delete_ch = await self.connection.channel()
            try:
                for dlq_name in stale:
                    try:
                        await delete_ch.queue_delete(
                            queue_name=dlq_name,
                            if_unused=True,  # skip if a consumer connected since the API query
                            if_empty=False,  # dead-pod DLQs with leftover messages are still orphaned
                        )
                        deleted.append(dlq_name)
                        logger.info(
                            "Deleted stale DLQ from previous pod",
                            extra_fields={"dlq": dlq_name, "deployment": self.deployment_name},
                        )
                    except Exception as del_err:
                        logger.info(
                            "Skipped stale DLQ during cleanup",
                            extra_fields={
                                "dlq": dlq_name,
                                "reason": str(del_err),
                                "error_type": type(del_err).__name__,
                            },
                        )
                        # Reopen if the error closed the channel.
                        if delete_ch.is_closed:
                            delete_ch = await self.connection.channel()
            finally:
                try:
                    await delete_ch.close()
                except Exception:
                    pass

        except Exception as e:
            # Never block startup — management API may be unreachable.
            logger.warning(
                "Stale DLQ cleanup encountered an error (non-fatal)",
                extra_fields={"error": str(e), "error_type": type(e).__name__},
            )
        finally:
            # Always log — silence previously made "found 0" indistinguishable
            # from "did not run at all".
            logger.info(
                "Stale DLQ cleanup complete",
                extra_fields={"deleted_count": len(deleted), "deleted": deleted},
            )

    async def _process_message(self, message: aio_pika.IncomingMessage) -> None:
        """
        Process incoming RabbitMQ message.
        
        Args:
            message: Incoming message from RabbitMQ
        """
        async with message.process():  # Auto-ack on success, nack on exception
            try:
                self.messages_received += 1
                
                # Parse message body
                body = json.loads(message.body.decode())
                
                logger.debug(
                    "Received metadata event",
                    extra_fields={
                        "message_id": message.message_id,
                        "routing_key": message.routing_key,
                        "object_type": body.get("object_type"),
                        "action": body.get("action")
                    }
                )
                
                # Call event callback if registered
                if self.event_callback:
                    # Run callback in thread pool to avoid blocking
                    loop = asyncio.get_running_loop()
                    await loop.run_in_executor(None, self.event_callback, body)
                    self.messages_processed += 1
                else:
                    logger.warning("No event callback registered, message ignored")
                    self.messages_failed += 1
                
            except json.JSONDecodeError as e:
                self.messages_failed += 1
                logger.error(
                    f"Invalid JSON in message: {e}",
                    extra_fields={
                        "error": str(e),
                        "message_id": message.message_id,
                        "body_preview": message.body[:200].decode(errors='replace')
                    }
                )
                # Message will be nacked and sent to DLQ
                raise
                
            except Exception as e:
                self.messages_failed += 1
                logger.error(
                    f"Error processing message: {e}",
                    extra_fields={
                        "error": str(e),
                        "error_type": type(e).__name__,
                        "message_id": message.message_id
                    }
                )
                # Message will be nacked and sent to DLQ
                raise
    
    async def _redeclare_queues(self) -> None:
        """
        Re-declare the main queue and DLQ using a fresh channel.

        Called when the consumer detects that its queue has been deleted.
        connection.channel() returns an unopened RobustChannel synchronously;
        initialize() must be called to open it before use. A fresh channel
        has an empty _queues registry so _on_open() succeeds immediately
        without attempting to restore the deleted queue.
        """
        logger.info(
            "Re-declaring queues after unexpected deletion",
            extra_fields={"queue": self.queue_name, "dlq": self.dlq_name},
        )
        old_channel = self.channel
        channel = self.connection.channel()
        await channel.initialize()
        await channel.set_qos(prefetch_count=10)

        exchange = await channel.declare_exchange(
            self.exchange_name, ExchangeType.TOPIC, durable=True
        )
        dlx = await channel.declare_exchange(
            self.dlx_name, ExchangeType.TOPIC, durable=True
        )
        dlq = await channel.declare_queue(
            self.dlq_name,
            durable=True,
            arguments={
                "x-message-ttl": 86400000,
                "x-expires": self.dlq_expires_ms,
                "x-max-length": 1000,
                "x-overflow": "drop-head",
            },
        )
        await dlq.bind(dlx, routing_key=f"{self.routing_key}.failed")
        self.queue = await channel.declare_queue(
            self.queue_name,
            durable=True,
            auto_delete=False,
            arguments={
                "x-message-ttl": 3600000,
                "x-expires": self.queue_expires_ms,
                "x-dead-letter-exchange": self.dlx_name,
                "x-dead-letter-routing-key": f"{self.routing_key}.failed",
            },
        )
        await self.queue.bind(exchange, routing_key=self.routing_key)
        # Swap channel only after all declarations succeed, then close the old
        # one to avoid accumulating orphaned entries in aio-pika's registry.
        self.channel = channel
        if old_channel is not None:
            try:
                await old_channel.close()
            except Exception:
                pass  # already closed — nothing to do
        logger.info("Queues re-declared successfully", extra_fields={"queue": self.queue_name})

    # Safety cap for consecutive queue-gone recoveries (no successful delivery
    # in between). Deletion is expected to be rare/accidental; the counter resets
    # to 0 on every successful message delivery, so spaced-out deletions are
    # handled indefinitely. This cap only guards against a tight back-to-back loop.
    _MAX_REDECLARE_ATTEMPTS: int = 3

    async def start_consuming(self) -> None:
        """
        Start consuming messages from RabbitMQ.

        This method runs indefinitely, processing messages as they arrive.
        aio-pika handles reconnection automatically.

        Resilience: if the queue is accidentally deleted while the consumer is
        running, the method detects the AMQP 404 error, re-declares both queues,
        and resumes consuming without requiring a pod restart.

        The consecutive_redeclares counter resets to 0 on every successful
        message delivery, so repeated-but-spaced deletions are recovered from
        indefinitely. The cap (_MAX_REDECLARE_ATTEMPTS=3) only applies to
        back-to-back failures with no delivery in between.
        """
        if not self.queue:
            raise RuntimeError("Must call connect() before start_consuming()")

        self.is_running = True
        consecutive_redeclares = 0

        logger.info(
            "Starting message consumption",
            extra_fields={"queue": self.queue_name}
        )

        try:
            while self.is_running:
                try:
                    # timeout=30: without it, when a queue is deleted RobustChannel
                    # absorbs the AMQP 404 silently and never resolves channel.closed(),
                    # so __anext__ hangs forever on _message_or_closed.wait().
                    # On active queues the timeout never fires (messages wake it up).
                    # On idle/reconnecting queues: timeout fires, channel.is_closed=False
                    #   (aio-pika auto-reconnect restores channel) → continue silently.
                    # On queue deletion: timeout fires, channel.is_closed=True
                    #   (restore failed because queue is gone) → redeclare and resume.
                    async with self.queue.iterator(timeout=30) as queue_iter:
                        async for message in queue_iter:
                            if not self.is_running:
                                break

                            try:
                                await self._process_message(message)
                                consecutive_redeclares = 0  # reset on successful delivery
                            except Exception as e:
                                # Log error but continue consuming
                                # Bad messages are already sent to DLQ by _process_message
                                logger.error(
                                    f"Error processing message (sent to DLQ): {e}",
                                    extra_fields={
                                        "error": str(e),
                                        "error_type": type(e).__name__,
                                        "message_id": getattr(message, 'message_id', 'unknown')
                                    }
                                )
                                # Continue to next message - don't stop the consumer

                except asyncio.CancelledError:
                    raise

                except asyncio.TimeoutError:
                    # channel.is_closed=True  → queue deleted, restore failed → redeclare.
                    # channel.is_closed=False → idle queue or connection already recovered
                    #                           by aio-pika auto-reconnect → continue.
                    if self.channel.is_closed and self.is_running:
                        logger.warning(
                            "Queue iterator timed out and channel is closed — queue may have been deleted",
                            extra_fields={"queue": self.queue_name},
                        )
                        consecutive_redeclares += 1
                        if consecutive_redeclares > self._MAX_REDECLARE_ATTEMPTS:
                            logger.error(
                                "Queue unavailable after max consecutive recovery attempts — giving up",
                                extra_fields={
                                    "queue": self.queue_name,
                                    "attempts": consecutive_redeclares,
                                },
                            )
                            raise RuntimeError(
                                f"Queue {self.queue_name!r} could not be recovered after "
                                f"{consecutive_redeclares} consecutive redeclare attempts"
                            )
                        try:
                            await self._redeclare_queues()
                            await asyncio.sleep(2)
                            continue
                        except Exception as redeclare_err:
                            logger.error(
                                "Failed to re-declare queues after deletion",
                                extra_fields={
                                    "error": str(redeclare_err),
                                    "error_type": type(redeclare_err).__name__,
                                },
                            )
                            raise
                    # Healthy idle queue or connection just recovered — continue silently.
                    continue

                except Exception as e:
                    err_str = str(e).lower()
                    # Detect queue-deleted (AMQP 404 NOT_FOUND) errors.
                    # Primary check: typed exception from aiormq (version-stable).
                    # Fallback: string heuristics for any future library changes.
                    is_queue_gone = (
                        isinstance(e, ChannelNotFoundEntity)
                        or "not_found" in err_str
                        or "not found" in err_str
                        or "404" in err_str
                    )
                    if is_queue_gone and self.is_running:
                        consecutive_redeclares += 1
                        if consecutive_redeclares > self._MAX_REDECLARE_ATTEMPTS:
                            logger.error(
                                "Queue unavailable after max consecutive recovery attempts — giving up",
                                extra_fields={
                                    "queue": self.queue_name,
                                    "attempts": consecutive_redeclares,
                                    "error": str(e),
                                },
                            )
                            raise RuntimeError(
                                f"Queue {self.queue_name!r} could not be recovered after "
                                f"{consecutive_redeclares} consecutive redeclare attempts"
                            ) from e
                        logger.warning(
                            "Queue was deleted unexpectedly — re-declaring and resuming",
                            extra_fields={
                                "queue": self.queue_name,
                                "attempt": consecutive_redeclares,
                                "error": str(e),
                                "error_type": type(e).__name__,
                            },
                        )
                        try:
                            await self._redeclare_queues()
                            await asyncio.sleep(2)
                            continue
                        except Exception as redeclare_err:
                            logger.error(
                                "Failed to re-declare queues after deletion",
                                extra_fields={
                                    "error": str(redeclare_err),
                                    "error_type": type(redeclare_err).__name__,
                                },
                            )
                            raise
                    else:
                        logger.error(
                            f"Fatal error in consumption loop: {e}",
                            extra_fields={"error": str(e), "error_type": type(e).__name__}
                        )
                        raise

        except asyncio.CancelledError:
            logger.info("Message consumption cancelled")
            raise
        finally:
            self.is_running = False
    
    async def stop_consuming(self) -> None:
        """
        Stop consuming messages and close connection.
        """
        logger.info("Stopping RabbitMQ consumer...")
        
        self.is_running = False
        
        # Cancel consumer task if running
        if self._consumer_task and not self._consumer_task.done():
            self._consumer_task.cancel()
            try:
                await self._consumer_task
            except asyncio.CancelledError:
                pass
        
        # Close channel and connection
        if self.channel and not self.channel.is_closed:
            await self.channel.close()
        
        if self.connection and not self.connection.is_closed:
            await self.connection.close()
        
        logger.info(
            "Stopped RabbitMQ consumer",
            extra_fields={
                "messages_received": self.messages_received,
                "messages_processed": self.messages_processed,
                "messages_failed": self.messages_failed
            }
        )
    
    async def _on_reconnect_callback(self, connection) -> None:
        """Called when connection is restored."""
        logger.info(
            "RabbitMQ connection restored",
            extra_fields={
                "queue": self.queue_name,
                "deployment": self.deployment_name,
            },
        )

    async def _on_close_callback(self, connection, exc) -> None:
        """Called when connection is lost."""
        logger.warning(
            "RabbitMQ connection lost",
            extra_fields={
                "queue": self.queue_name,
                "deployment": self.deployment_name,
                "error": str(exc),
                "error_type": type(exc).__name__ if exc else None,
            },
        )
    
    def is_connected(self) -> bool:
        """
        Check if connected to RabbitMQ.
        
        Returns:
            True if connected, False otherwise
        """
        return (
            self.connection is not None and
            not self.connection.is_closed and
            self.channel is not None and
            not self.channel.is_closed
        )
    
    def get_stats(self) -> Dict[str, Any]:
        """
        Get statistics about the RabbitMQ client.
        
        Returns:
            Dictionary with statistics
        """
        return {
            "is_connected": self.is_connected(),
            "is_running": self.is_running,
            "messages_received": self.messages_received,
            "messages_processed": self.messages_processed,
            "messages_failed": self.messages_failed,
            "queue_name": self.queue_name,
            "exchange_name": self.exchange_name,
            "routing_key": self.routing_key
        }
    
    def get_health_status(self) -> Dict[str, Any]:
        """
        Get health status of the RabbitMQ client for monitoring.
        
        Returns:
            Dictionary with health status including:
            - healthy: Overall health boolean
            - status_message: Human-readable status
            - is_connected: Connection status
            - messages_processed: Total messages processed
        """
        is_connected = self.is_connected()
        
        # Determine overall health
        if is_connected and self.is_running:
            healthy = True
            status_message = "RabbitMQ consumer connected and running"
        elif self.is_running and not is_connected:
            healthy = False
            status_message = "RabbitMQ consumer reconnecting"
        else:
            healthy = False
            status_message = "RabbitMQ consumer not running"
        
        return {
            "healthy": healthy,
            "status_message": status_message,
            "is_connected": is_connected,
            "is_running": self.is_running,
            "messages_processed": self.messages_processed,
            "messages_received": self.messages_received,
            "messages_failed": self.messages_failed
        }


class SchemaUpdateQueue:
    """
    Thread-safe queue for storing objectType update events before processing.
    
    This queue stores objectType names that need schema updates, using a
    dictionary to deduplicate events for the same objectType.
    """
    
    def __init__(self):
        """Initialize the update queue."""
        self._pending_updates: Dict[str, datetime] = {}
        self._lock = asyncio.Lock()
        self._thread_lock = threading.Lock()  # For thread-safe sync operations
    
    async def add_update(self, object_type: str) -> None:
        """
        Add an objectType to the update queue.
        
        Args:
            object_type: Name of the objectType to update
        """
        async with self._lock:
            self._pending_updates[object_type] = datetime.now()
    
    def add_update_sync(self, object_type: str) -> None:
        """
        Synchronous version of add_update for compatibility.
        
        Args:
            object_type: Name of the objectType to update
        """
        with self._thread_lock:
            self._pending_updates[object_type] = datetime.now()
    
    async def get_pending_updates(self) -> list[str]:
        """
        Get and clear all pending updates.
        
        Returns:
            List of objectType names that need updates
        """
        async with self._lock:
            updates = list(self._pending_updates.keys())
            self._pending_updates.clear()
            return updates
    
    def get_pending_updates_sync(self) -> list[str]:
        """
        Synchronous version of get_pending_updates.
        
        Returns:
            List of objectType names that need updates
        """
        with self._thread_lock:
            # Atomic swap-and-clear to prevent race conditions
            updates = list(self._pending_updates.keys())
            self._pending_updates.clear()
            return updates
    
    def get_count(self) -> int:
        """
        Get count of pending updates.
        
        Returns:
            Number of pending updates
        """
        return len(self._pending_updates)


# Made with Bob