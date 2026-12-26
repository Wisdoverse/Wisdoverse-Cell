# ADR-0001: Migrate EventBus from Redis LIST to Redis Streams

## Status
Accepted (2026-03-07)

## Context
The EventBus used Redis LIST (LPUSH/BRPOP) with manual fan-out via Redis SET tracking consumer groups. This had several limitations:
- No built-in acknowledgment — failed consumers lose messages
- No replay capability — messages consumed once are gone
- Manual fan-out logic — complex and error-prone
- No dead letter queue — poisoned messages block consumers
- No observability — no way to check pending/lag

## Decision
Migrate to Redis Streams (XADD/XREADGROUP) which provides:
- **Native consumer groups** with acknowledgment (XACK)
- **Message persistence** — messages stay in stream until trimmed
- **Replay** — consumers can re-read from any position
- **Pending entries and dead letters** — inputs stay pending until results
  are accepted where they can be recovered, or a failure is recorded in
  `dlq.failed`
- **Pending reclaim** — consumers use `XAUTOCLAIM` to take over messages left
  pending by crashed or restarted consumers after
  `EVENT_BUS_PENDING_CLAIM_IDLE_MS`. Consumers advance the reclaim
  cursor across batches and wake at least once per second while idle.
  An empty scan can still return a cursor for later pending entries.
  The [Redis recovery tests](../../tests/integration/test_redis_event_recovery.py)
  check that a subscriber reaches these entries without new traffic.
  Recovery claims one entry at a time across streams. An interruption
  leaves other idle entries eligible for another subscriber.
  See [pending replay](../guides/operations.md#51-eventbus-pending-replay)
  for the claim budget and the cost of extra Redis requests.
- **Observability** — XINFO/XPENDING for monitoring lag and health
- **Approximate trimming** — MAXLEN ~10000 for bounded memory

## Consequences

### Positive
- Messages survive consumer restarts (re-delivered from pending)
- Multiple consumer groups work without manual fan-out code
- Built-in monitoring via get_pending_count()
- Idle pending messages are reclaimed in bounded batches controlled by
  `EVENT_BUS_PENDING_CLAIM_COUNT`
- The effective pending reclaim idle time is clamped above
  `EVENT_HANDLER_TIMEOUT_SECONDS` to avoid concurrent duplicate processing for
  long-running handlers.
- Processed event IDs are remembered per consumer group for a bounded
  idempotency window so successful replay does not re-run the same handler.
- Simpler publish() — single XADD replaces LPUSH + smembers loop

### Negative
- Pending reclaim requires Redis 6.2+ (deployments use Redis 8)
- Slightly different error semantics (must XACK after processing)
- Stream trimming is approximate (~MAXLEN), not exact

### Neutral
- EventBusProtocol interface unchanged — drop-in replacement
- NATS backend still available as alternative
