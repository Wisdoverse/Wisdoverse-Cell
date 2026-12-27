"""Decomposition workflow orchestration for PMAgent."""

from collections.abc import Callable

from shared.control_plane import ApprovalGateService
from shared.core import (
    EventPublisher,
    FeishuMessengerPort,
    OpenProjectWorkPackagePort,
    request_error,
)
from shared.core.identifiers import WorkPackageId
from shared.observability.outbox import record_outbox_pending_age
from shared.schemas.event import Event, event_from_outbox_row
from shared.utils.logger import get_logger

from .card_ports import PJMCardRendererPort
from .config import PJMCoreConfig
from .decompose import DecomposeService
from .decomposition_approval_workflow import DecompositionApprovalWorkflow
from .decomposition_ports import PJMDecompositionStore
from .decomposition_recovery_workflow import DecompositionRecoveryWorkflow
from .decomposition_request_workflow import DecompositionRequestWorkflow
from .domain.native_delivery import NativeDeliveryRelease, NativeDeliveryScope
from .op_writer import OPWriterService
from .openproject_write_workflow import OpenProjectWriteWorkflow
from .outbox_ports import PJMEventOutboxStore
from .push_service import PushService

logger = get_logger("pjm_agent.decomposition_orchestrator")


class DecompositionOrchestrator:
    """Orchestrates work-package decomposition: decompose, approve, reject."""

    def __init__(
        self,
        db_manager: object,
        op_writer: OPWriterService,
        decompose_service: DecomposeService,
        push_service: PushService,
        create_event_fn: Callable[..., Event],
        event_publisher: EventPublisher,
        op_client: OpenProjectWorkPackagePort | None = None,
        messenger: FeishuMessengerPort | None = None,
        card_renderer: PJMCardRendererPort | None = None,
        approval_gate: ApprovalGateService | None = None,
        outbox_store: PJMEventOutboxStore | None = None,
        decomposition_store: PJMDecompositionStore | None = None,
        config: PJMCoreConfig | None = None,
        *,
        validate_retry_payload: Callable[[dict], None],
    ):
        self._op_writer = op_writer
        self._decompose = decompose_service
        self._push = push_service
        self._create_event = create_event_fn
        self._event_publisher = event_publisher
        self._op = op_client
        self._messenger = messenger
        self._card_renderer = card_renderer
        self._approval_gate = approval_gate or ApprovalGateService(source_agent_id="pjm-agent")
        self._outbox_store = outbox_store
        self._decomposition_store = decomposition_store
        self._config = config or PJMCoreConfig()
        self._validate_retry_payload = validate_retry_payload

    def _require_outbox_store(self) -> PJMEventOutboxStore:
        if self._outbox_store is None:
            raise RuntimeError("pjm_outbox_store_not_configured")
        return self._outbox_store

    def _require_decomposition_store(self) -> PJMDecompositionStore:
        if self._decomposition_store is None:
            raise RuntimeError("pjm_decomposition_store_not_configured")
        return self._decomposition_store

    def _approval_workflow(self) -> DecompositionApprovalWorkflow:
        return DecompositionApprovalWorkflow(
            decomposition_store=self._require_decomposition_store(),
            approval_gate=self._approval_gate,
            op_writer=self._op_writer,
            push_service=self._push,
            create_event_fn=self._create_event,
            write_workflow=OpenProjectWriteWorkflow(
                decomposition_store=self._require_decomposition_store(),
                op_writer=self._op_writer,
                create_event_fn=self._create_event,
            ),
            company_id=self._config.company_id,
            write_target=self._op_writer.write_target,
        )

    def _request_workflow(self) -> DecompositionRequestWorkflow:
        return DecompositionRequestWorkflow(
            decomposition_store=self._require_decomposition_store(),
            decompose_service=self._decompose,
            push_service=self._push,
            approval_gate=self._approval_gate,
            create_event_fn=self._create_event,
            config=self._config,
            write_target=self._op_writer.write_target,
            messenger=self._messenger,
            card_renderer=self._card_renderer,
        )

    def _recovery_workflow(self) -> DecompositionRecoveryWorkflow:
        return DecompositionRecoveryWorkflow(
            decomposition_store=self._require_decomposition_store(),
            op_client=self._op,
            approval_workflow=self._approval_workflow(),
            request_workflow=self._request_workflow(),
            validate_retry_payload=self._validate_retry_payload,
            write_target=self._op_writer.write_target,
            requires_approval=bool(self._approval_gate.enabled),
            company_id=self._config.company_id,
        )

    async def publish_pending_pjm_events(self, limit: int = 100) -> dict[str, int]:
        """
        Retry pending PJM outbox events.

        This use case keeps retry dispatch reusable from a runtime plugin,
        future admin endpoint, or standalone worker.
        """
        rows = await self._require_outbox_store().list_pending(limit=limit)
        record_outbox_pending_age("pjm-agent", rows)

        published = 0
        failed = 0
        for row in rows:
            if await self._publish_staged_pjm_event(event_from_outbox_row(row)):
                published += 1
            else:
                failed += 1

        logger.info(
            "pjm_outbox_dispatch_completed",
            total=len(rows),
            published=published,
            failed=failed,
        )
        return {"total": len(rows), "published": published, "failed": failed}

    async def publish_event_via_outbox(
        self,
        event: Event,
        *,
        wp_id: int | None = None,
    ) -> None:
        """Stage a PJM integration event, then publish after the local commit."""
        await self._require_outbox_store().add(event)
        await self._publish_staged_pjm_event(event, wp_id=wp_id)

    async def _publish_staged_pjm_event(
        self,
        event: Event,
        *,
        wp_id: int | None = None,
    ) -> bool:
        """Publish an event already persisted in the PJM outbox."""
        error_type = None
        try:
            ok = await self._event_publisher.publish(event)
        except Exception as exc:
            error_code = "pjm_event_publish_failed"
            error_type = type(exc).__name__
        else:
            if ok:
                await self._mark_pjm_event_published(event)
                logger.info(
                    "pjm_event_published",
                    event_id=event.event_id,
                    event_type=event.event_type,
                    wp_id=wp_id,
                )
                return True
            error_code = "pjm_event_publish_rejected"

        await self._mark_pjm_event_failed(event, error_code)
        logger.error(
            "pjm_event_publish_failed",
            event_id=event.event_id,
            event_type=event.event_type,
            wp_id=wp_id,
            trace_id=event.metadata.trace_id,
            error_code=error_code,
            error_type=error_type,
        )
        return False

    async def _mark_pjm_event_published(self, event: Event) -> None:
        """Best-effort mark for a successfully published outbox event."""
        try:
            await self._require_outbox_store().mark_published(event.event_id)
        except Exception as exc:
            logger.warning(
                "pjm_outbox_mark_published_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                trace_id=event.metadata.trace_id,
                error_type=type(exc).__name__,
            )

    async def _mark_pjm_event_failed(self, event: Event, error_code: str) -> None:
        """Best-effort failure recording for an outbox event publish attempt."""
        try:
            await self._require_outbox_store().mark_failed(event.event_id, error_code)
        except Exception as exc:
            logger.warning(
                "pjm_outbox_mark_failed_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                trace_id=event.metadata.trace_id,
                publish_error=error_code,
                error_type=type(exc).__name__,
            )

    async def handle_decompose(self, event: Event) -> list[Event]:
        return await self._request_workflow().handle_decompose(event)

    async def get_native_delivery(
        self, wp_id: int, scope: NativeDeliveryScope, delivery_run_id: str | None = None
    ) -> dict | None:
        return await self._approval_workflow().get_native_delivery(
            WorkPackageId(wp_id), scope, delivery_run_id
        )

    async def release_native_delivery(
        self, wp_id: int, release: NativeDeliveryRelease
    ) -> dict | None:
        result = await self._approval_workflow().approve_decomposition(
            WorkPackageId(wp_id), "", release=release
        )
        for staged_event in result.staged_events:
            await self._publish_staged_pjm_event(staged_event.event, wp_id=staged_event.wp_id)
        return result.response

    async def approve_decomposition(
        self, wp_id: int, approved_by: str, *, proposal_id: str | None = None
    ) -> dict | None:
        work_package_id = WorkPackageId(wp_id)
        result = await self._approval_workflow().approve_decomposition(
            work_package_id,
            approved_by,
            proposal_id=proposal_id,
        )
        for staged_event in result.staged_events:
            await self._publish_staged_pjm_event(staged_event.event, wp_id=staged_event.wp_id)
        return result.response

    async def retry_decompose(self, wp_id: int) -> dict:
        work_package_id = WorkPackageId(wp_id) if wp_id else None
        if work_package_id is None:
            return request_error("wp_id is required", "wp_id_required")
        result = await self._recovery_workflow().retry_decompose(work_package_id)
        for staged_event in result.staged_events:
            await self._publish_staged_pjm_event(staged_event.event, wp_id=staged_event.wp_id)
        return result.response

    async def get_decompose(self, wp_id: int | None) -> dict:
        work_package_id = WorkPackageId(wp_id) if wp_id else None
        if work_package_id is None:
            return {}
        return await self._recovery_workflow().get_decompose(work_package_id)

    async def reject_decomposition(
        self, wp_id: int, rejected_by: str, reason: str = "", *, proposal_id: str | None = None
    ) -> dict | None:
        work_package_id = WorkPackageId(wp_id)
        result = await self._approval_workflow().reject_decomposition(
            work_package_id,
            rejected_by,
            reason,
            proposal_id=proposal_id,
        )
        for staged_event in result.staged_events:
            await self._publish_staged_pjm_event(staged_event.event, wp_id=staged_event.wp_id)
        return result.response
