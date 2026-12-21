"""A user-requested continuation is a new, exact, deduplicated plan. Never reopen a stop."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from gen_automation.config import Settings
from gen_automation.db.models import (
    Asset,
    AuditEvent,
    GenerationAttempt,
    GenerationJob,
    Release,
    ReleaseVersion,
)
from gen_automation.domain.canonical import canonical_sha256
from gen_automation.domain.release_spec import (
    GenerationBatchSpecification,
    GenerationParameters,
    ReleaseCreate,
    ReleaseSpecification,
)
from gen_automation.services.generation import approve_and_expand_generation_plan
from gen_automation.services.releases import create_release
from gen_automation.storage.base import ObjectStore


def require(condition: object) -> None:
    if not condition:
        raise ValueError("Cannot prove exact missing images")


async def continue_missing(
    s: AsyncSession,
    store: ObjectStore,
    settings: Settings,
    actor: str,
    release_id: UUID,
    expected: int,
) -> list[str]:
    r = await s.get(Release, release_id, with_for_update=True)
    if r is None or r.phase not in ("reviewing", "cancelled") or r.health != "healthy":
        raise ValueError
    v = await s.scalar(
        select(ReleaseVersion)
        .where(ReleaseVersion.release_id == r.id, ReleaseVersion.version_no == r.current_version_no)
        .with_for_update()
    )
    if not v or canonical_sha256(v.specification) != v.specification_sha256:
        raise ValueError
    stop = await s.scalar(
        select(AuditEvent).where(
            AuditEvent.resource_id == r.id, AuditEvent.action == "release.generation_stopped"
        )
    )
    require(
        stop
        and stop.detail.get("release_version_id") == str(v.id)
        and stop.detail.get("safe_drain")
    )
    prior = await s.scalar(
        select(AuditEvent.id).where(
            AuditEvent.action.in_(("operator.continuation_verified", "studio.continued")),
            AuditEvent.detail["source_version"].as_string() == str(v.id),
        )
    )
    require(not prior)
    jobs = list(
        (
            await s.scalars(
                select(GenerationJob)
                .where(GenerationJob.release_version_id == v.id)
                .order_by(GenerationJob.parameters["ordinal"].as_integer())
                .with_for_update()
            )
        ).all()
    )
    require(len(jobs) == v.specification["planned_job_count"])
    ids = [j.id for j in jobs]
    require(
        not await s.scalar(
            select(GenerationAttempt.id).where(
                GenerationAttempt.job_id.in_(ids),
                GenerationAttempt.state.not_in(("succeeded", "cancelled", "failed")),
            )
        )
    )
    saved: set[tuple[UUID | None, int | None]] = set()
    assets = (
        await s.scalars(
            select(Asset)
            .where(Asset.generation_job_id.in_(ids), Asset.kind == "raw_master")
            .with_for_update()
        )
    ).all()
    for a in assets:
        if a.state == "available":
            saved.add((a.generation_job_id, a.output_index))
        else:
            require(
                a.state == "quarantined"
                and a.verification_error_code == "stopped_generation_upload_absent"
                and a.staging_object_key
                and not (a.object_key or a.sha256 or a.byte_size or a.verification_lease_owner)
                and a.storage_bucket == store.bucket
            )
            if a.staging_object_key:
                require(await store.head(a.staging_object_key) is None)
    missing: list[dict[str, Any]] = []
    for job in jobs:
        outputs = job.parameters.get("output_generations", [])
        require(
            job.state in ("cancelled", "succeeded")
            and canonical_sha256(job.parameters) == job.parameters_sha256
            and len(outputs) == job.expected_output_count
        )
        for index, output in enumerate(outputs):
            if (job.id, index) not in saved:
                require(job.state == "cancelled" and isinstance(output, dict))
                missing.append(output)
    require(
        expected == len(missing) > 0
        and expected + len(saved) == sum(j.expected_output_count for j in jobs)
    )

    target = []
    for offset in range(0, len(missing), 50):
        chunk = missing[offset : offset + 50]
        batches = [
            GenerationBatchSpecification(
                name=f"Recovered {i + 1 + offset}",
                image_count=1,
                generation=GenerationParameters.model_validate(o),
            )
            for i, o in enumerate(chunk)
        ]
        spec = ReleaseSpecification.model_validate(
            {
                **v.specification,
                "generation_batches": batches,
                "generation": batches[0].generation,
                "planned_job_count": len(chunk),
                "wildcard_versions": [],
            }
        )
        key = f"continue-{v.id.hex}-{offset}"
        cmd = ReleaseCreate(
            slug=key,
            title=r.title[:240] + f" · Missing {offset + 1}-{offset + len(chunk)}",
            desired_accepted_count=min(r.desired_accepted_count, len(chunk)),
            specification=spec,
        )
        created = await create_release(
            s, project_id=r.project_id, command=cmd, idempotency_key=key + ":release", actor=actor
        )
        require(not created.replayed)
        rid = created.response.id
        plan = await approve_and_expand_generation_plan(
            s, release_id=rid, idempotency_key=key + ":plan", settings=settings, actor=actor
        )
        require(not plan.replayed)
        expanded = (
            await s.scalars(
                select(GenerationJob)
                .where(GenerationJob.release_version_id == plan.response.release_version_id)
                .order_by(GenerationJob.parameters["ordinal"].as_integer())
            )
        ).all()
        require(len(expanded) == len(chunk))
        for item, source in zip(expanded, chunk, strict=True):
            require(
                item.parameters["output_generations"] == [source]
                and item.parameters["generation"] == source
                and all(
                    item.parameters[k] == v.specification[k]
                    for k in ("checkpoint", "workflow", "loras")
                )
            )
        target.append(str(rid))
    s.add(
        AuditEvent(
            action="studio.continued",
            resource_id=r.id,
            resource_type="release",
            actor=actor,
            correlation_id=f"continuation:{v.id}",
            occurred_at=datetime.now(UTC),
            detail={"source_version": str(v.id), "releases": target, "missing": len(missing)},
        )
    )
    await s.commit()
    return target
