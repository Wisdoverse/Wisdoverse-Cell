"""
NATS JetStream EventBus — durable, consumer-grouped event bus.

Drop-in replacement for the Redis EventBus implementing EventBusProtocol
(connect, disconnect, publish, subscribe async generator).
"""
import asyncio
import hashlib
from typing import AsyncGenerator

import nats
from nats.js.api import (
    AckPolicy,
    ConsumerConfig,
    DeliverPolicy,
    DiscardPolicy,
    RetentionPolicy,
    StorageType,
    StreamConfig,
)
from nats.js.errors import NotFoundError

from shared.observability.metrics import EVENT_DLQ_LENGTH
from shared.schemas.event import Event
from shared.utils.logger import get_logger

logger = get_logger(__name__)

STREAM_NAME = "PROJECT_EVENTS"
SUBJECT_PREFIX = "events"
_PROCESSED_EVENT_CACHE_LIMIT = 10_000


class NATSEventBus:
    """NATS JetStream EventBus implementation."""

    def __init__(
        self,
        nats_url: str,
        consumer_name: str = "wisdoverse-cell",
        stream_replicas: int = 1,
    ):
        self._nats_url = nats_url
        self._consumer_name = consumer_name
        self._stream_replicas = stream_replicas
        self._nc: nats.NATS | None = None
        self._js = None
        self._processed_event_ids: set[str] = set()
        self._processed_event_order: list[str] = []

    @property
    def is_connected(self) -> bool:
        return self._nc is not None and self._nc.is_connected

    def _ensure_connected(self) -> None:
        """Raise if connect() has not been called."""
        if self._js is None:
            raise RuntimeError(
                "NATSEventBus.connect() must be called before use"
            )

    def _remember_processed_event(self, event_id: str) -> None:
        """Keep a bounded in-process cache of successfully handled events."""
        if event_id in self._processed_event_ids:
            return
        self._processed_event_ids.add(event_id)
        self._processed_event_order.append(event_id)
        while len(self._processed_event_order) > _PROCESSED_EVENT_CACHE_LIMIT:
            expired = self._processed_event_order.pop(0)
            self._processed_event_ids.discard(expired)

    # -- lifecycle callbacks ---------------------------------------------------

    async def _on_error(self, e: Exception) -> None:
        logger.error("nats_connection_error", error=str(e))

    async def _on_disconnected(self) -> None:
        logger.warning("nats_disconnected")

    async def _on_reconnected(self) -> None:
        logger.info("nats_reconnected")

    async def _on_closed(self) -> None:
        logger.warning("nats_connection_closed")

    # -- public interface ------------------------------------------------------


    async def connect(self) -> None:
        """Connect to NATS cluster and ensure stream exists."""
        servers = [s.strip() for s in self._nats_url.split(",")]
        self._nc = await nats.connect(
            servers=servers,
            max_reconnect_attempts=60,
            reconnect_time_wait=2,
            error_cb=self._on_error,
            disconnected_cb=self._on_disconnected,
            reconnected_cb=self._on_reconnected,
            closed_cb=self._on_closed,
        )
        self._js = self._nc.jetstream()

        # Ensure the PROJECT_EVENTS stream exists
        try:
            await self._find_stream_by_subject(f"{SUBJECT_PREFIX}.>")
            logger.info("nats_stream_found", stream=STREAM_NAME)
        except NotFoundError:
            await self._js.add_stream(
                StreamConfig(
                    name=STREAM_NAME,
                    subjects=[f"{SUBJECT_PREFIX}.>"],
                    retention=RetentionPolicy.LIMITS,
                    max_age=7 * 24 * 3600,
                    storage=StorageType.FILE,
                    num_replicas=self._stream_replicas,
                    discard=DiscardPolicy.OLD,
                )
            )
            logger.info(
                "nats_stream_created",
                stream=STREAM_NAME,
                replicas=self._stream_replicas,
            )

        logger.info("nats_event_bus_connected", servers=servers)

    async def _find_stream_by_subject(self, subject: str) -> None:
        """Find a stream for *subject* across nats-py JetStream API versions."""
        self._ensure_connected()
        find_stream_info = getattr(self._js, "find_stream_info_by_subject", None)
        if callable(find_stream_info):
            await find_stream_info(subject)
            return

        find_stream_name = getattr(self._js, "find_stream_name_by_subject", None)
        if callable(find_stream_name):
            await find_stream_name(subject)
            return

        await self._js.stream_info(STREAM_NAME)

    async def disconnect(self) -> None:
        """Close NATS connection."""
        if self._nc and not self._nc.is_closed:
            await self._nc.close()
        logger.info("nats_event_bus_disconnected")

    async def publish(self, event: Event) -> bool:
        """Publish event to JetStream. Returns True on success, False on failure."""
        self._ensure_connected()
        subject = f"{SUBJECT_PREFIX}.{event.event_type}"
        data = event.model_dump_json().encode()
        headers = {}
        headers["Nats-Msg-Id"] = event.event_id
        if event.metadata and event.metadata.trace_id:
            headers["trace-id"] = event.metadata.trace_id

        try:
            ack = await self._js.publish(subject, data, headers=headers or None)
            logger.debug(
                "nats_event_published",
                event_id=event.event_id,
                subject=subject,
                seq=ack.seq,
            )
            return ack.seq > 0
        except Exception as exc:
            logger.error(
                "nats_event_publish_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                error_type=type(exc).__name__,
            )
            return False

    async def subscribe(
        self, event_types: list[str], timeout: int = 0, group: str | None = None,
    ) -> AsyncGenerator[Event, None]:
        """Async generator yielding Events from JetStream pull consumer.

        *group* is accepted for EventBusProtocol compatibility but is not
        used here — NATS JetStream already uses the *consumer_name* passed
        at construction time for consumer-group semantics.
        """
        self._ensure_connected()
        filter_subjects = [f"{SUBJECT_PREFIX}.{et}" for et in event_types]

        config = ConsumerConfig(
            durable_name=self._consumer_name,
            ack_policy=AckPolicy.EXPLICIT,
            deliver_policy=DeliverPolicy.ALL,
            max_deliver=3,
            ack_wait=30,
        )
        if len(filter_subjects) > 1:
            config.filter_subjects = filter_subjects

        sub = await self._js.pull_subscribe(
            subject=filter_subjects[0] if len(filter_subjects) == 1 else f"{SUBJECT_PREFIX}.>",
            durable=self._consumer_name,
            config=config,
        )

        try:
            while True:
                try:
                    # The serial listener can close after any delivery.
                    msgs = await sub.fetch(batch=1, timeout=5)
                    for msg in msgs:
                        # Parse separately from yield+ack so handler errors
                        # don't get confused with deserialization errors.
                        try:
                            event = Event.model_validate_json(msg.data)
                        except Exception as e:
                            logger.error(
                                "nats_event_parse_error",
                                error=str(e),
                                subject=msg.subject,
                                payload_bytes=len(msg.data) if msg.data else 0,
                                payload_sha256=(
                                    hashlib.sha256(msg.data).hexdigest() if msg.data else None
                                ),
                            )
                            await msg.nak()
                            continue

                        if event.event_id in self._processed_event_ids:
                            logger.info(
                                "nats_event_duplicate_skipped",
                                event_id=event.event_id,
                                event_type=event.event_type,
                                subject=msg.subject,
                            )
                            await msg.ack()
                            continue

                        yield event

                        self._remember_processed_event(event.event_id)
                        try:
                            await msg.ack()
                        except Exception as e:
                            logger.error(
                                "nats_event_ack_failed",
                                event_id=event.event_id,
                                subject=msg.subject,
                                error=str(e),
                            )
                except asyncio.CancelledError:
                    raise
                except nats.errors.TimeoutError:
                    # No messages available — keep polling
                    continue
                except Exception as e:
                    logger.error("nats_subscribe_error", error=str(e))
                    await asyncio.sleep(1)
        finally:
            try:
                await sub.unsubscribe()
            except Exception as exc:
                logger.warning("nats_pull_unsubscribe_failed", error=str(exc))

    async def get_queue_length(self, event_type: str) -> int:
        """Count messages awaiting first delivery to the configured durable. Return -1 on error."""
        try:
            self._ensure_connected()
            info = await self._js.consumer_info(STREAM_NAME, self._consumer_name)
            return info.num_pending
        except Exception as e:
            logger.warning(
                "nats_get_queue_length_failed",
                event_type=event_type,
                error=str(e),
            )
            return -1

    async def get_all_queue_lengths(self) -> dict[str, int]:
        """Return first-delivery backlog and redelivery counts. Return an empty dict on error."""
        try:
            self._ensure_connected()
            info = await self._js.consumer_info(STREAM_NAME, self._consumer_name)
            return {"pending": info.num_pending, "redelivered": info.num_redelivered}
        except Exception as e:
            logger.warning(
                "nats_get_all_queue_lengths_failed",
                error=str(e),
            )
            return {}

    async def get_pending_count(self, event_type: str, group: str) -> int:
        """Count unacknowledged deliveries across the configured durable's subjects.

        Return -1 when the count is unavailable.
        """
        try:
            self._ensure_connected()
            info = await self._js.consumer_info(STREAM_NAME, self._consumer_name)
            ack_pending = info.num_ack_pending
            return ack_pending if ack_pending is not None else -1
        except Exception as e:
            logger.warning(
                "nats_get_pending_count_failed",
                event_type=event_type,
                error=str(e),
            )
            return -1

    async def get_dead_letter_count(self) -> int:
        """NATS uses native redelivery; no Redis-style DLQ stream is exposed."""
        EVENT_DLQ_LENGTH.set(0)
        return 0

    async def list_dead_letters(self, limit: int = 50) -> list[Event]:
        """NATS uses native redelivery; no Redis-style DLQ stream is exposed."""
        return []
