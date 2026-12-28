"""Govern release and assemble exact native delivery evidence for human review."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from shared.config import settings
from shared.core.ids import IDPrefix, generate_id
from shared.schemas.native_delivery import (
    BoundedId,
    NativeChildAuthorization,
    NativeChildProjection,
    NativeChildProjectionRequest,
    NativeDeliveryContext,
    WorkPackageNumber,
)

from .domain.execution_policy import ExecutionDenied, authorize_adapter, intent_hash
from .domain.lifecycle.agent_run_lifecycle import complete_agent_wakeup_run, start_agent_wakeup_run
from .domain.parent_delivery import (
    DELIVERY_ACTION,
    DELIVERY_AGENT,
    DELIVERY_TRIGGER,
    all_children_pass,
    output_of,
    verify_intake,
)
from .models import AgentRole, AgentRun, WorkItemStatus
from .parent_delivery_gateway import ParentDeliveryGateway, PJMDeliveryProjection
from .parent_delivery_store import DeliveryClaim
from .run_evidence import hash_evidence
from .unit_of_work import ControlPlaneUnitOfWork
from .work_item_use_cases import update_work_item_status_with_audit

_DELIVERY_LEASE_DURATION = timedelta(days=7)
_DELIVERY_ADAPTER_TYPE = "http"


class ParentDeliverySelector(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_id: BoundedId | None = None
    intake_run_id: BoundedId
    parent_wp_id: WorkPackageNumber


@dataclass(frozen=True)
class DeliveryScope:
    company_id: str
    work_item_id: str
    goal_id: str
    parent_wp_id: int
    intake: AgentRun
    identity: dict[str, Any]
    claim: DeliveryClaim | None

    def owner_selectors(self) -> dict:
        return {
            "company_id": self.company_id,
            "goal_id": self.goal_id,
            "work_item_id": self.work_item_id,
            "intake_run_id": self.intake.run_id,
        }


def _work_binding(run_id: str | None, selectors: ParentDeliverySelector) -> dict:
    return {
        "native_delivery_run_id": run_id,
        "native_delivery_intake_run_id": selectors.intake_run_id,
        "native_delivery_parent_wp_id": selectors.parent_wp_id,
    }


def _require_roster_scope(scope: DeliveryScope, roster: PJMDeliveryProjection) -> None:
    if (
        roster.parent_wp_id != scope.parent_wp_id
        or roster.delivery_context.get("requirement_id")
        not in output_of(scope.intake)["response"]
        .get("native_result", {})
        .get("requirement_ids", [])
        or any(roster.delivery_context.get(key) != value for key, value in scope.identity.items())
        or roster.delivery_context.get("wbs_approval_id", roster.wbs_approval_id)
        != roster.wbs_approval_id
    ):
        raise ExecutionDenied("delivery_roster_mismatch")


def _bound_context(scope: DeliveryScope, roster: PJMDeliveryProjection) -> NativeDeliveryContext:
    _require_roster_scope(scope, roster)
    try:
        # Pending rosters already carry the full intake identity. The delivery
        # run is attached by PJM only after its release transaction commits.
        return NativeDeliveryContext.model_validate(
            {
                "delivery_run_id": "pending",
                "wbs_approval_id": roster.wbs_approval_id,
                **roster.delivery_context,
            }
        )
    except ValidationError as exc:
        raise ExecutionDenied("delivery_owner_contract_invalid", 502) from exc


def _intent(roster: PJMDeliveryProjection, context: NativeDeliveryContext) -> dict:
    return {
        "action": DELIVERY_ACTION,
        "parent_wp_id": roster.parent_wp_id,
        "delivery_context": context.model_dump(mode="json", exclude={"delivery_run_id"}),
    }


def _released_roster(
    scope: DeliveryScope, roster: PJMDeliveryProjection
) -> NativeChildProjectionRequest:
    claim = scope.claim
    context = _bound_context(scope, roster)
    if (
        claim is None
        or not roster.dev_handoff_event_id
        or context.delivery_run_id != claim.run.run_id
        or _intent(roster, context) != _claimed_intent(claim)
    ):
        raise ExecutionDenied("delivery_roster_mismatch")
    try:
        request = NativeChildProjectionRequest(
            delivery_context=context,
            parent_wp_id=roster.parent_wp_id,
            dev_handoff_event_id=roster.dev_handoff_event_id,
            child_wp_ids=sorted(roster.child_wp_ids),
        )
    except ValidationError as exc:
        raise ExecutionDenied("delivery_owner_contract_invalid", 502) from exc
    if claim.roster_hash and claim.roster_hash != hash_evidence(request.model_dump(mode="json")):
        raise ExecutionDenied("delivery_roster_changed")
    return request


def _claim_input(claim: DeliveryClaim) -> dict:
    return (claim.run.input_event or {}).get("payload", {}).get("input", {})


def _claimed_intent(claim: DeliveryClaim) -> dict:
    return _claim_input(claim).get("intent", {})


class ParentDelivery:
    def __init__(self, uow: ControlPlaneUnitOfWork, gateway: ParentDeliveryGateway) -> None:
        self.uow = uow
        self.stores = uow.stores
        self.store = self.stores.parent_delivery
        self.gateway = gateway

    async def _scope(
        self,
        company_id: str,
        work_item_id: str,
        selectors: ParentDeliverySelector,
        *,
        lock: bool = False,
    ) -> DeliveryScope:
        if not settings.delivery_handoff_enabled or not settings.native_executor_enabled:
            raise ExecutionDenied("native_parent_delivery_disabled", 404)
        if lock:
            await self.store.lock_company(company_id)
        work = await self.stores.work_items.get_work_item(work_item_id)
        if work is None or work.company_id != company_id:
            raise ExecutionDenied("work_item_not_found", 404)
        if not work.goal_id:
            raise ExecutionDenied("delivery_goal_required")
        intake = await self.stores.agent_runs.get_agent_run(selectors.intake_run_id)
        if intake is None:
            raise ExecutionDenied("delivery_intake_run_mismatch", 404)
        identity = verify_intake(
            intake,
            company_id=company_id,
            goal_id=work.goal_id,
            work_item_id=work_item_id,
        )
        claim = await self.store.get_claim(company_id, work_item_id, lock=lock)
        binding = _work_binding(claim.run.run_id if claim else None, selectors)
        if claim is not None:
            if any(work.metadata.get(key) != value for key, value in binding.items()):
                raise ExecutionDenied("delivery_claim_conflict")
            intent = _claimed_intent(claim)
            from_claim = intent.get("delivery_context", {})
            if (
                intent.get("parent_wp_id") != selectors.parent_wp_id
                or claim.run.goal_id != work.goal_id
                or any(from_claim.get(key) != value for key, value in identity.items())
            ):
                raise ExecutionDenied("delivery_claim_conflict")
        elif any(key in work.metadata for key in binding):
            raise ExecutionDenied("delivery_claim_conflict")
        await self.store.require_latest_run(
            company_id,
            work_item_id,
            claim.run.run_id if claim else intake.run_id,
        )
        return DeliveryScope(
            company_id,
            work_item_id,
            work.goal_id,
            selectors.parent_wp_id,
            intake,
            identity,
            claim,
        )

    async def _agent(self, company_id: str) -> AgentRole:
        agent = await self.stores.agent_operations.get_agent_role(
            company_id=company_id,
            agent_id=DELIVERY_AGENT,
        )
        url = settings.pjm_agent_url.rstrip("/")
        allowlist = {
            value.strip().rstrip("/")
            for value in settings.control_plane_http_adapter_allowlist.split(",")
            if value.strip()
        }
        if (
            agent is None
            or not url
            or url not in allowlist
            or agent.adapter_type != _DELIVERY_ADAPTER_TYPE
            or str(agent.adapter_config.get("base_url", "")).rstrip("/") != url
            or agent.adapter_config.get("action") != DELIVERY_ACTION
        ):
            raise ExecutionDenied("delivery_agent_configuration_invalid", 403)
        if authorize_adapter(agent) <= 0:
            raise ExecutionDenied("delivery_positive_cost_ceiling_required", 403)
        return agent

    @staticmethod
    def _view(
        scope: DeliveryScope,
        *,
        status: str,
        wbs_approval_id: str | None,
        dev_handoff_event_id: str | None = None,
        child_wp_ids: list[int] | None = None,
        children: list[NativeChildProjection] | None = None,
        artifact_id: str | None = None,
        artifact_hash: str | None = None,
    ) -> dict:
        return {
            "status": status,
            "company_id": scope.company_id,
            "goal_id": scope.goal_id,
            "work_item_id": scope.work_item_id,
            "intake_run_id": scope.intake.run_id,
            "parent_wp_id": scope.parent_wp_id,
            "wbs_approval_id": wbs_approval_id,
            "delivery_run_id": scope.claim.run.run_id if scope.claim else None,
            "dev_handoff_event_id": dev_handoff_event_id,
            "child_wp_ids": child_wp_ids or [],
            "children": [child.model_dump(mode="json") for child in (children or [])],
            "evidence_artifact_id": artifact_id,
            "evidence_artifact_hash": artifact_hash,
        }

    async def _settled(self, scope: DeliveryScope) -> dict | None:
        claim = scope.claim
        if claim is None:
            return None
        if claim.state in {"failed", "recovery_required"}:
            return self._view(
                scope,
                status="reconciliation_required",
                wbs_approval_id=_claimed_intent(claim)["delivery_context"]["wbs_approval_id"],
            )
        if claim.state != "succeeded":
            return None
        output = output_of(claim.run)
        artifact_id = claim.run.metadata.get("native_delivery_evidence_artifact_id")
        evidence = await self.stores.artifacts.get_artifact(artifact_id) if artifact_id else None
        envelope = evidence.metadata.get("evidence") if evidence else None
        if (
            evidence is None
            or evidence.artifact_type != "run_walkthrough"
            or evidence.company_id != scope.company_id
            or evidence.run_id != claim.run.run_id
            or evidence.work_item_id != scope.work_item_id
            or evidence.goal_id != scope.goal_id
            or evidence.created_by_agent_id != DELIVERY_AGENT
            or not isinstance(envelope, dict)
            or envelope.get("trigger") != DELIVERY_TRIGGER
            or envelope.get("status") != "succeeded"
            or envelope.get("input_payload_hash") != hash_evidence(claim.run.input_event or {})
            or envelope.get("output_payload_hash")
            != hash_evidence({"output_events": claim.run.output_events})
            or hash_evidence(envelope) != evidence.content_hash
            or output.get("status") != "delivered"
        ):
            raise ExecutionDenied("delivery_evidence_integrity_failed")
        roster = NativeChildProjectionRequest.model_validate(output["roster"])
        return self._view(
            scope,
            status="completed",
            wbs_approval_id=roster.delivery_context.wbs_approval_id,
            dev_handoff_event_id=roster.dev_handoff_event_id,
            child_wp_ids=roster.child_wp_ids,
            children=[NativeChildProjection.model_validate(child) for child in output["children"]],
            artifact_id=evidence.artifact_id,
            artifact_hash=evidence.content_hash,
        )

    async def _read_live(
        self,
        scope: DeliveryScope,
    ) -> tuple[
        PJMDeliveryProjection, NativeChildProjectionRequest | None, list[NativeChildProjection]
    ]:
        roster = await self.gateway.get_roster(scope.parent_wp_id, scope.owner_selectors())
        _require_roster_scope(scope, roster)
        if roster.status != "released":
            if scope.claim and roster.wbs_approval_id is not None:
                context = _bound_context(scope, roster)
                if _intent(roster, context) != _claimed_intent(scope.claim):
                    raise ExecutionDenied("delivery_roster_mismatch")
            return roster, None, []
        request = _released_roster(scope, roster)
        response = await self.gateway.get_children(request)
        children = sorted(response.children, key=lambda child: child.child_wp_id)
        if [child.child_wp_id for child in children] != request.child_wp_ids:
            raise ExecutionDenied("delivery_child_roster_mismatch", 502)
        return roster, request, children

    async def authorize_child(self, request: NativeChildAuthorization) -> None:
        context = request.delivery_context
        selectors = ParentDeliverySelector(
            intake_run_id=context.native_intake.control_plane_run_id, parent_wp_id=request.parent_wp_id,
        )
        scope = await self._scope(context.company_id, context.work_item_id, selectors)
        if scope.claim is None or not scope.claim.release_allowed:
            raise ExecutionDenied("delivery_running_claim_required")
        await self.uow.rollback()
        roster = await self.gateway.get_roster(
            request.parent_wp_id, {**scope.owner_selectors(), "delivery_run_id": context.delivery_run_id},
        )
        if roster.status != "released":
            raise ExecutionDenied("delivery_released_roster_required")
        published = _released_roster(scope, roster)
        if (
            published.delivery_context != context
            or published.dev_handoff_event_id != request.dev_handoff_event_id
            or request.child_wp_id not in published.child_wp_ids
            or set(roster.child_task_hashes) != {str(wp) for wp in published.child_wp_ids}
            or roster.child_task_hashes.get(str(request.child_wp_id)) != request.task_hash
        ):
            raise ExecutionDenied("delivery_child_identity_mismatch")
        self.uow.begin_next_transaction()
        current = await self._scope(context.company_id, context.work_item_id, selectors)
        if (
            current.claim is None or not current.claim.release_allowed
            or current.claim.run.run_id != context.delivery_run_id
        ):
            raise ExecutionDenied("delivery_running_claim_required")

    async def read(
        self,
        company_id: str,
        work_item_id: str,
        selectors: ParentDeliverySelector,
    ) -> dict:
        scope = await self._scope(company_id, work_item_id, selectors)
        settled = await self._settled(scope)
        await self.uow.rollback()
        if settled is not None:
            return settled
        roster, _, children = await self._read_live(scope)
        return self._view(
            scope,
            status="ready_to_complete" if all_children_pass(children) else roster.status,
            wbs_approval_id=roster.wbs_approval_id,
            dev_handoff_event_id=roster.dev_handoff_event_id,
            child_wp_ids=sorted(roster.child_wp_ids),
            children=children,
        )

    async def start(
        self,
        company_id: str,
        work_item_id: str,
        selectors: ParentDeliverySelector,
        actor_id: str,
    ) -> dict:
        scope = await self._scope(company_id, work_item_id, selectors)
        settled = await self._settled(scope)
        await self.uow.rollback()
        if settled is not None:
            return settled
        roster = await self.gateway.get_roster(scope.parent_wp_id, scope.owner_selectors())
        _require_roster_scope(scope, roster)
        if roster.status not in {"ready_for_release", "writing", "released"}:
            raise ExecutionDenied("delivery_wbs_approval_required")
        context = _bound_context(scope, roster)
        intent = _intent(roster, context)

        self.uow.begin_next_transaction()
        scope = await self._scope(company_id, work_item_id, selectors, lock=True)
        if scope.claim is None:
            if roster.status != "ready_for_release" or context.delivery_run_id != "pending":
                raise ExecutionDenied("delivery_unclaimed_release")
            agent = await self._agent(company_id)
            payload = {
                "intent": intent,
                "role_intent_hash": intent_hash(agent, intent, work_item_id),
            }
            run_id = generate_id(IDPrefix.AGENT_RUN)
            ticket = await self.stores.executions.claim(
                agent,
                run_id=run_id,
                payload=payload,
                work_item_id=work_item_id,
                goal_id=scope.goal_id,
                actor_id=actor_id,
                idempotency_key=work_item_id,
                namespace=DELIVERY_TRIGGER,
                lease_duration=_DELIVERY_LEASE_DURATION,
            )
            if ticket.replay:
                raise ExecutionDenied("delivery_claim_conflict")
            await start_agent_wakeup_run(
                self.stores.agent_operations,
                agent,
                input_payload=payload,
                actor_id=actor_id,
                trace_id=scope.intake.trace_id,
                goal_id=scope.goal_id,
                work_item_id=work_item_id,
                trigger=DELIVERY_TRIGGER,
                run_id=run_id,
            )
            await self.store.bind_work_item(
                company_id, work_item_id, _work_binding(run_id, selectors)
            )
            scope = await self._scope(company_id, work_item_id, selectors, lock=True)
        settled = await self._settled(scope)
        if settled is not None:
            await self.uow.commit()
            return settled
        claim = scope.claim
        if claim is None or _claimed_intent(claim) != intent:
            raise ExecutionDenied("delivery_claim_conflict")
        if roster.status == "ready_for_release":
            agent = await self._agent(company_id)
            if (
                not claim.release_allowed
                or claim.run.input_event["payload"]["actor_id"] != actor_id
                or _claim_input(claim)["role_intent_hash"]
                != intent_hash(agent, intent, work_item_id)
            ):
                raise ExecutionDenied("delivery_release_reconciliation_required")
        elif context.delivery_run_id != claim.run.run_id:
            raise ExecutionDenied("delivery_claim_conflict")
        await self.uow.commit()

        if roster.status == "ready_for_release":
            roster = await self.gateway.release_roster(
                scope.parent_wp_id,
                {
                    **scope.owner_selectors(),
                    "delivery_run_id": claim.run.run_id,
                    "wbs_approval_id": roster.wbs_approval_id,
                },
            )
            context = _bound_context(scope, roster)
            if _intent(roster, context) != intent:
                raise ExecutionDenied("delivery_roster_mismatch")
        if roster.status == "released":
            request = _released_roster(scope, roster)
            self.uow.begin_next_transaction()
            scope = await self._scope(company_id, work_item_id, selectors, lock=True)
            settled = await self._settled(scope)
            if settled is not None:
                await self.uow.commit()
                return settled
            if scope.claim is None or scope.claim.run.run_id != claim.run.run_id:
                raise ExecutionDenied("delivery_claim_conflict")
            await self.store.record_roster(
                scope.claim, hash_evidence(request.model_dump(mode="json"))
            )
        return self._view(
            scope,
            status=roster.status,
            wbs_approval_id=roster.wbs_approval_id,
            dev_handoff_event_id=roster.dev_handoff_event_id,
            child_wp_ids=sorted(roster.child_wp_ids),
        )

    async def complete(
        self,
        company_id: str,
        work_item_id: str,
        selectors: ParentDeliverySelector,
        actor_id: str,
    ) -> dict:
        scope = await self._scope(company_id, work_item_id, selectors)
        settled = await self._settled(scope)
        await self.uow.rollback()
        if settled is not None and settled["status"] == "completed":
            return settled
        if scope.claim is None or settled is not None:
            raise ExecutionDenied("delivery_running_claim_required")
        _, roster, children = await self._read_live(scope)
        if roster is None or not all_children_pass(children):
            raise ExecutionDenied("delivery_children_not_verified")
        self.uow.begin_next_transaction()
        current = await self._scope(company_id, work_item_id, selectors, lock=True)
        settled = await self._settled(current)
        if settled is not None:
            if settled["status"] != "completed":
                raise ExecutionDenied("delivery_running_claim_required")
            await self.uow.rollback()
            return settled
        claim = current.claim
        if claim is None or claim.run.run_id != scope.claim.run.run_id or claim.state != "running":
            raise ExecutionDenied("delivery_claim_conflict")
        agent = await self.stores.agent_operations.get_agent_role(
            company_id=company_id,
            agent_id=DELIVERY_AGENT,
        )
        if agent is None:
            raise ExecutionDenied("agent_not_found", 404)
        roster_payload = roster.model_dump(mode="json")
        await self.store.record_roster(claim, hash_evidence(roster_payload))
        locked_run = await self.stores.executions.settle(
            claim.ticket,
            cost_usd=claim.ticket.ceiling_usd,
            failed=False,
            estimated=True,
        )
        artifact_id, _ = await complete_agent_wakeup_run(
            self.stores.agent_operations,
            agent.model_copy(update={"adapter_type": _DELIVERY_ADAPTER_TYPE}),
            run_id=claim.run.run_id,
            input_event=claim.run.input_event or {},
            output={
                "status": "delivered",
                "summary": "Every released child completed with current GitLab QA source evidence.",
                "roster": roster_payload,
                "children": [child.model_dump(mode="json") for child in children],
                "cost": {
                    "status": "unknown",
                    "settlement": "reserved_ceiling",
                    "charged_usd": str(claim.ticket.ceiling_usd),
                },
            },
            actor_id=actor_id,
            trace_id=scope.intake.trace_id,
            goal_id=scope.goal_id,
            work_item_id=work_item_id,
            trigger=DELIVERY_TRIGGER,
            locked_run=locked_run,
        )
        await self.store.record_evidence(claim, artifact_id)
        await update_work_item_status_with_audit(
            self.stores.work_items,
            company_id=company_id,
            work_item_id=work_item_id,
            status=WorkItemStatus.BLOCKED,
            owner_agent_id=None,
            owner_user_id=None,
            actor_id=actor_id,
        )
        current = await self._scope(company_id, work_item_id, selectors, lock=True)
        result = await self._settled(current)
        if result is None:
            raise ExecutionDenied("delivery_evidence_integrity_failed")
        return result
