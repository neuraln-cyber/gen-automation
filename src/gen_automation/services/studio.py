"""Queue overrides never modify attempts, submitted work, or generation inputs."""

import hashlib
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import case, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from gen_automation.db.models import (
    Asset,
    AuditEvent,
    GenerationAttempt,
    GenerationJob,
    ProviderBudgetGuard,
    Release,
    ReleaseVersion,
    SaladDeployment,
    StudioLane,
)
from gen_automation.domain.enums import GenerationState, ReleasePhase, ResourceHealth
from gen_automation.integrations.salad.models import SaladContainerGroupInstance
from gen_automation.services.generation_control import GENERATION_STOP_REQUESTED_ACTION


class QueueChangedError(ValueError):
    pass


async def queue_rows(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(
                Release.id,
                Release.title,
                ReleaseVersion.id.label("version"),
                StudioLane.paused,
                StudioLane.position,
                GenerationJob.state,
                func.count().label("jobs"),
                func.sum(GenerationJob.expected_output_count).label("total"),
                func.min(GenerationJob.created_at).label("first"),
            )
            .select_from(GenerationJob)
            .join(ReleaseVersion, ReleaseVersion.id == GenerationJob.release_version_id)
            .join(Release, Release.id == ReleaseVersion.release_id)
            .outerjoin(StudioLane, StudioLane.version_id == ReleaseVersion.id)
            .where(
                GenerationJob.provider == "salad",
                Release.phase.in_((ReleasePhase.READY, ReleasePhase.GENERATING)),
                Release.health == ResourceHealth.HEALTHY,
                Release.current_version_no == ReleaseVersion.version_no,
                ~exists(
                    select(AuditEvent.id).where(
                        AuditEvent.resource_type == "release",
                        AuditEvent.resource_id == Release.id,
                        AuditEvent.action == GENERATION_STOP_REQUESTED_ACTION,
                    )
                ),
            )
            .group_by(
                Release.id,
                Release.title,
                ReleaseVersion.id,
                StudioLane.paused,
                StudioLane.position,
                GenerationJob.state,
            )
        )
    ).all()
    grouped: dict[UUID, dict[str, Any]] = {}
    for row in rows:
        item = grouped.setdefault(
            row.version,
            dict(
                id=str(row.id),
                version=str(row.version),
                title=row.title,
                paused=bool(row.paused),
                position=row.position or 0,
                first=row.first,
                remaining=0,
                flight=0,
                total=0,
                saved=0,
            ),
        )
        item["first"] = min(item["first"], row.first)
        item["total"] += row.total
        if row.state in (GenerationState.QUEUED, GenerationState.RETRY_WAIT):
            item["remaining"] += row.jobs
        elif row.state not in (
            GenerationState.SUCCEEDED,
            GenerationState.FAILED,
            GenerationState.CANCELLED,
            GenerationState.DEAD_LETTER,
        ):
            item["flight"] += row.jobs
    if grouped:
        for version, count in (
            await session.execute(
                select(GenerationJob.release_version_id, func.count())
                .join(Asset, Asset.generation_job_id == GenerationJob.id)
                .where(
                    GenerationJob.release_version_id.in_(grouped.keys()),
                    Asset.kind == "raw_master",
                    Asset.state == "available",
                )
                .group_by(GenerationJob.release_version_id)
            )
        ).all():
            grouped[version]["saved"] = count
    queue = sorted(
        (r for r in grouped.values() if r["remaining"] or r["flight"]),
        key=lambda r: (r["position"], r["first"], r["version"]),
    )
    for item in queue:
        del item["first"]
    return queue


def revision(rows: list[dict[str, Any]]) -> str:
    return hashlib.sha256(
        repr([(r["version"], r["paused"], r["position"]) for r in rows]).encode()
    ).hexdigest()


async def edit_queue(
    session: AsyncSession, actor: UUID, version: UUID, action: str, expected: str, order: list[UUID]
) -> None:
    # Serialise with dispatch_generation_jobs. Never invalidate accepted attempts.
    deployment = await session.scalar(
        select(SaladDeployment.id)
        .where(SaladDeployment.purpose == "image", SaladDeployment.is_current.is_(True))
        .with_for_update()
    )
    rows = await queue_rows(session)
    versions = [UUID(row["version"]) for row in rows]
    if deployment is None or revision(rows) != expected or version not in versions:
        raise QueueChangedError
    if action == "order":
        if len(order) != len(versions) or set(order) != set(versions):
            raise QueueChangedError
        for position, vid in enumerate(order, start=-len(order)):
            lane = await session.get(StudioLane, vid)
            if lane is None:
                lane = StudioLane(version_id=vid)
                session.add(lane)
            lane.position = position
    elif action in ("pause", "resume"):
        row = rows[versions.index(version)]
        if row["paused"] == (action == "pause") or not row["remaining"]:
            raise QueueChangedError
        lane = await session.get(StudioLane, version)
        if lane is None:
            lane = StudioLane(version_id=version)
            session.add(lane)
        lane.paused = action == "pause"
    else:
        raise QueueChangedError
    session.add(
        AuditEvent(
            actor=f"admin:{actor}",
            action=f"studio.queue.{action}",
            resource_type="release_version",
            resource_id=version,
            correlation_id=expected,
            detail={"order": [str(i) for i in order]},
            occurred_at=datetime.now(UTC),
        )
    )
    await session.commit()


def observe_worker(
    previous: dict[str, Any] | None,
    instances: tuple[SaladContainerGroupInstance, ...],
    now: datetime,
) -> dict[str, Any]:
    if len(instances) != 1:
        return {"stage": "No instance" if not instances else "Changing workers"}
    inst = instances[0]
    tag = hashlib.sha256(inst.id.encode()).hexdigest()
    old = previous or {}
    stage = {
        "allocating": "Allocating",
        "downloading": "Downloading container",
        "creating": "Starting container",
        "running": "Ready" if inst.ready else "Loading models / ComfyUI",
        "stopping": "Stopping",
    }[inst.state.value]
    ts = int(now.timestamp())
    pull = inst.pulling_progress
    same = old.get("tag") == tag and old.get("stage") == stage
    origin = int(old["origin"]) if same else ts
    initial = old.get("initial") if same else pull
    changed = int(old["changed"]) if same and old.get("pull") == pull else ts
    return dict(
        tag=tag,
        stage=stage,
        pull=pull,
        initial=initial,
        origin=origin,
        changed=changed,
        observed=ts,
        observations=old.get("observations", 0) + 1 if same else 1,
    )


def slow_pull(obs: dict[str, Any], now: datetime) -> bool:
    if obs.get("stage") != "Downloading container" or obs.get("observations", 0) < 4:
        return False
    progress = obs.get("pull")
    initial = obs.get("initial")
    age = int(now.timestamp()) - obs["observed"]
    if progress is None or initial is None or progress >= 0.9 or not 0 <= age < 90:
        return False
    elapsed = int(obs["observed"]) - int(obs["origin"])
    return elapsed >= 480 and (
        obs["observed"] - obs["changed"] >= 360
        or (progress < 0.25 and 0 <= progress - initial <= 0.12)
    )


async def live(session: AsyncSession) -> dict[str, Any]:
    rows = await queue_rows(session)
    dep = (
        await session.execute(
            select(
                SaladDeployment.id,
                SaladDeployment.studio_observation,
                SaladDeployment.last_observed_at,
                SaladDeployment.last_error_code,
                SaladDeployment.administrative_stop_reason,
                SaladDeployment.state,
                SaladDeployment.max_hourly_cost_microusd,
                SaladDeployment.billing_active_started_at,
                SaladDeployment.billing_accumulated_microseconds,
                SaladDeployment.billing_observation_stale,
            ).where(SaladDeployment.is_current.is_(True), SaladDeployment.purpose == "image")
        )
    ).one_or_none()
    worker: dict[str, Any] = {"stage": "Waiting for worker"}
    if dep:
        obs = dep.studio_observation or {}
        now = datetime.now(UTC)

        def age(value: datetime) -> int:
            return max(0, int((now - value.replace(tzinfo=UTC)).total_seconds()))

        stale = (
            not dep.last_observed_at
            or age(dep.last_observed_at) > 120
            or dep.billing_observation_stale
        )
        budget = await session.scalar(
            select(ProviderBudgetGuard.state).where(ProviderBudgetGuard.provider == "salad")
        )
        stage = obs.get("stage", dep.state.value)
        if stage == "No instance" and rows and any(not r["paused"] for r in rows):
            stage = "Waiting for allocation"
        if stale:
            stage = "Waiting for fresh status"
        elif budget is not None and budget.value != "open":
            stage = "Budget hold"
        elif dep.administrative_stop_reason:
            stage = "Worker stopped"
        elif dep.last_error_code == "group_start_rejected":
            code = await session.scalar(
                select(AuditEvent.detail["provider_http_status"].as_integer())
                .where(
                    AuditEvent.resource_id == dep.id,
                    AuditEvent.action == "salad_deployment.provisioning_failed",
                )
                .order_by(AuditEvent.occurred_at.desc())
                .limit(1)
            )
            stage = "Check Salad credits · payment required" if code == 402 else "Start rejected"
        elif "preparation" in (dep.last_error_code or ""):
            stage = "Preparing container"
        elif slow_pull(obs, now):
            stage = "Slow download"
        if rows:
            attempts = (
                await session.execute(
                    select(GenerationJob.release_version_id, GenerationAttempt.state, func.count())
                    .join(GenerationJob, GenerationJob.id == GenerationAttempt.job_id)
                    .where(
                        GenerationJob.release_version_id.in_([UUID(r["version"]) for r in rows]),
                        GenerationAttempt.state.in_(("running", "submitted", "created")),
                    )
                    .group_by(GenerationJob.release_version_id, GenerationAttempt.state)
                )
            ).all()
            for row in rows:
                row["attempts"] = {
                    state.value: count
                    for vid, state, count in attempts
                    if str(vid) == row["version"]
                }
        pull = obs.get("pull")
        speed = None
        if (
            stage in ("Downloading container", "Slow download")
            and pull is not None
            and obs.get("initial") is not None
        ):
            span = obs["observed"] - obs["origin"]
            if span >= 20:
                speed = round((pull - obs["initial"]) * 6000 / span, 1)
        elapsed = dep.billing_accumulated_microseconds / 1e6
        if not stale and dep.billing_active_started_at:
            elapsed += age(dep.billing_active_started_at)
        rate = dep.max_hourly_cost_microusd / 1e6
        worker = dict(
            stage=stage,
            percent=round(pull * 100, 1)
            if pull is not None and "download" in stage.lower()
            else None,
            speed=speed,
            age=age(dep.last_observed_at) if dep.last_observed_at else None,
            billed=int(elapsed),
            cost_limit=round(elapsed * rate / 3600, 3) if not stale else None,
            rate_limit=rate,
        )
    return dict(rows=rows, revision=revision(rows), worker=worker)


async def statistics(session: AsyncSession) -> list[dict[str, Any]]:
    recent = (
        select(ReleaseVersion.id)
        .join(Release, Release.id == ReleaseVersion.release_id)
        .where(ReleaseVersion.version_no == Release.current_version_no)
        .order_by(Release.created_at.desc())
        .limit(30)
    )
    jobs = (
        await session.execute(
            select(
                Release.title,
                ReleaseVersion.id,
                Release.id.label("rid"),
                func.sum(GenerationJob.expected_output_count).label("total"),
                func.sum(
                    case(
                        (GenerationJob.attempt_count > 1, GenerationJob.attempt_count - 1), else_=0
                    )
                ).label("retries"),
                func.sum(
                    case((GenerationJob.state.in_(("failed", "dead_letter")), 1), else_=0)
                ).label("failures"),
            )
            .select_from(GenerationJob)
            .join(ReleaseVersion, ReleaseVersion.id == GenerationJob.release_version_id)
            .join(Release, Release.id == ReleaseVersion.release_id)
            .where(ReleaseVersion.id.in_(recent))
            .group_by(Release.id, Release.title, ReleaseVersion.id, Release.created_at)
            .order_by(Release.created_at.desc())
        )
    ).all()
    timings = (
        await session.execute(
            select(
                GenerationJob.release_version_id,
                func.count().label("saved"),
                func.min(Asset.available_at).label("first"),
                func.max(Asset.available_at).label("last"),
            )
            .join(Asset, Asset.generation_job_id == GenerationJob.id)
            .where(
                GenerationJob.release_version_id.in_(recent),
                Asset.kind == "raw_master",
                Asset.state == "available",
            )
            .group_by(GenerationJob.release_version_id)
        )
    ).all()
    rate = await session.scalar(
        select(SaladDeployment.max_hourly_cost_microusd).where(
            SaladDeployment.is_current.is_(True), SaladDeployment.purpose == "image"
        )
    )
    results = []
    for job in jobs:
        detail = next((x for x in timings if x.release_version_id == job.id), None)
        pace = None
        if detail and detail.saved > 1 and detail.first and detail.last:
            pace = round((detail.last - detail.first).total_seconds() / (detail.saved - 1), 1)
        cost = pace * rate / 3_600_000_000 if pace and rate else None
        results.append(
            dict(
                id=str(job.rid),
                title=job.title,
                total=job.total,
                retries=job.retries,
                failures=job.failures,
                saved=detail.saved if detail else 0,
                seconds=pace,
                per_image=round(cost, 5) if cost else None,
                projected=round(cost * job.total, 3) if cost else None,
            )
        )
    return results
