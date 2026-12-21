"""Single-use, pre-submission slow-pull remediation. No manual start or extra replicas."""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from gen_automation.db.models import (
    AuditEvent,
    GenerationAttempt,
    GenerationJob,
    ProviderBudgetGuard,
    SaladDeployment,
)
from gen_automation.integrations.salad.client import SaladClient
from gen_automation.integrations.salad.errors import (
    SaladAPIError,
    SaladProtocolError,
    SaladTransportError,
)
from gen_automation.services.salad_deployments import (
    _remote_drift_code,
    effective_worker_min_replicas,
)
from gen_automation.services.studio import slow_pull


async def rescue_pull(session: AsyncSession, client: SaladClient, deployment_id: UUID) -> bool:
    """Called after reconcile commits. Serialize intent on budget/deployment before provider I/O."""
    now = datetime.now(UTC)
    budget = await session.scalar(
        select(ProviderBudgetGuard).where(ProviderBudgetGuard.provider == "salad").with_for_update()
    )
    d = await session.get(
        SaladDeployment, deployment_id, with_for_update=True, populate_existing=True
    )
    if not d or not budget or budget.state != "open" or budget.blocked_reason:
        return False
    obs = d.studio_observation or {}
    if (
        not d.is_current
        or d.purpose != "image"
        or d.administrative_stop_reason
        or d.desired_state != "active"
        or d.billing_active_instance_id
        or d.billing_observation_stale
        or d.last_error_code not in ("provider_start_pending", "provider_start_stalled")
        or not slow_pull(obs, now)
    ):
        return False
    attempts = (
        await session.execute(
            select(
                GenerationAttempt.id,
                GenerationAttempt.state,
                GenerationAttempt.provider_external_id,
                GenerationAttempt.request_metadata,
                GenerationJob.release_version_id,
            )
            .join(GenerationJob, GenerationAttempt.job_id == GenerationJob.id)
            .where(
                GenerationAttempt.salad_deployment_id == d.id,
                GenerationAttempt.state.not_in(("succeeded", "failed", "cancelled")),
            )
        )
    ).all()
    if not attempts or any(
        a.state != "created"
        or a.provider_external_id
        or (a.request_metadata.get("runtime_admission") or {}).get("worker_instance_id")
        for a in attempts
    ):
        return False
    origin = attempts[0].release_version_id
    if any(a.release_version_id != origin for a in attempts):
        return False
    if await effective_worker_min_replicas(session, salad_deployment_id=d.id, now=now) != 1:
        return False
    action = "studio.slow_pull_requested"
    if await session.scalar(
        select(AuditEvent.id).where(
            AuditEvent.action == action,
            (AuditEvent.resource_id == origin)
            | (AuditEvent.occurred_at >= now - timedelta(hours=1)),
        )
    ):
        return False
    name = d.container_group_name
    try:
        g, q = await asyncio.gather(
            client.get_container_group(name), client.get_queue(d.queue_name)
        )
        if (
            _remote_drift_code(d, q, g, effective_min_replicas=1)
            or g.status not in ("deploying", "running")
            or g.pending_change
            or g.replicas != 1
            or q.current_queue_length != 0
            or g.current_state.running_count
        ):
            return False
        page = await client.list_container_group_instances(name)
        if len(page.instances) != 1:
            return False
        inst = page.instances[0]
        if (
            inst.version != g.version
            or inst.state.value != "downloading"
            or inst.ready is not False
            or inst.started is not False
            or inst.pulling_progress != obs["pull"]
            or hashlib.sha256(inst.id.encode()).hexdigest() != obs["tag"]
        ):
            return False
        session.add(
            AuditEvent(
                action=action,
                actor="controller:studio",
                resource_type="release_version",
                resource_id=origin,
                correlation_id=obs["tag"],
                occurred_at=now,
                detail={"fraction": obs["pull"], "wait": obs["observed"] - obs["origin"]},
            )
        )
        await session.commit()
        # A lost response or crash cannot authorize replay. Never target by group alone.
        latest = await client.list_container_group_instances(name)
        if latest.instances != page.instances:
            return False
        await client.reallocate_image_instance(name, inst.id)
        return True
    except (SaladAPIError, SaladProtocolError, SaladTransportError):
        return False
