"""Redis persistence for pending Chat Agent Bitable operations."""

from uuid import UUID

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError, WatchError

from shared.utils.logger import get_logger

from ..core.domain.pending_bitable_operation import PendingBitableOperation

logger = get_logger("chat_agent.pending_bitable")
_PENDING_OP_TTL = 1800


class RedisPendingBitableStore:
    """Store proposals and claim each proposal at most once."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def save(self, action_id: str, operation: PendingBitableOperation) -> bool:
        """Activate a delivered approval for 30 minutes."""
        try:
            return bool(
                await self._redis.set(
                    f"pending_op:{action_id}",
                    operation.model_dump_json(exclude_none=True),
                    ex=_PENDING_OP_TTL,
                    nx=True,
                )
            )
        except RedisError:
            logger.warning("bitable_proposal_store_unavailable")
            return False

    async def claim(
        self,
        action_id: str,
        user_id: str,
        operation: str,
    ) -> PendingBitableOperation | None:
        """Check the binding and delete the proposal in one watched transaction."""
        if not user_id.strip() or operation not in ("create", "update") or len(action_id) != 36:
            return None
        try:
            proposal_id = UUID(action_id)
        except ValueError:
            return None
        if proposal_id.version != 4 or str(proposal_id) != action_id:
            return None

        key = f"pending_op:{action_id}"
        try:
            async with self._redis.pipeline() as transaction:
                await transaction.watch(key)
                raw = await transaction.get(key)
                if raw is None:
                    return None
                proposal = PendingBitableOperation.model_validate_json(raw)
                if not proposal.matches(user_id, operation):
                    return None

                transaction.multi()
                transaction.delete(key)
                (deleted,) = await transaction.execute()
                return proposal if deleted == 1 else None
        except (ValidationError, UnicodeDecodeError, WatchError):
            return None
        except RedisError:
            logger.warning("bitable_proposal_claim_unavailable")
            return None
