"""Private, bounded, authenticated studio actions."""

import asyncio
import json
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from gen_automation.api.routes.new_set_dashboard import (
    _MANAGER_ROLES,
    Session,
    _form_csrf_token,
    _secure_response,
    templates,
)
from gen_automation.api.security import ReleaseManager, ReleaseReader
from gen_automation.db.models import (
    FinishedSetArchive,
    I2VJob,
    I2VOutput,
    MegaSetDelivery,
    Release,
    ReleaseVersion,
    SaladDeployment,
    StudioItem,
)
from gen_automation.integrations.salad.errors import SaladCloudError
from gen_automation.services import studio

router = APIRouter(prefix="/dashboard/studio", include_in_schema=False)


def guard(principal: ReleaseReader) -> None:
    if principal.role not in _MANAGER_ROLES:
        raise HTTPException(403, "Manager required")


def reply(request: Request, value: Any) -> Response:
    return _secure_response(request, JSONResponse(value))


@router.get("")
async def workspace(request: Request, principal: ReleaseReader) -> Response:
    guard(principal)
    return _secure_response(
        request,
        templates.TemplateResponse(
            request=request,
            name="dashboard/operations.html",
            context=dict(
                page_title="Operations",
                principal=principal,
                csrf_token=_form_csrf_token(request, principal),
            ),
        ),
    )


@router.get("/live")
async def live(request: Request, session: Session, principal: ReleaseReader) -> Response:
    guard(principal)
    return reply(request, await studio.live(session))


@router.post("/activity")
async def activity(request: Request, session: Session, principal: ReleaseManager) -> Response:
    guard(principal)
    name = await session.scalar(
        select(SaladDeployment.container_group_name).where(
            SaladDeployment.purpose == "image", SaladDeployment.is_current.is_(True)
        )
    )
    client = request.app.state.salad_client
    if not name or not client:
        return reply(request, dict(signal="No connected image worker."))
    try:
        async with asyncio.timeout(6):
            signal = await client.image_activity(name)
    except (SaladCloudError, TimeoutError, ValueError, TypeError, OverflowError):
        signal = "Activity unavailable. No action taken."
    return reply(request, dict(signal=signal))


class QueueChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["pause", "resume", "order"]
    version: UUID
    revision: str = Field(pattern="^[a-f0-9]{64}$")
    order: list[UUID] = Field(default_factory=list, max_length=1000)


@router.post("/queue")
async def move(
    request: Request, session: Session, principal: ReleaseManager, change: QueueChange
) -> Response:
    guard(principal)
    try:
        await studio.edit_queue(
            session, principal.user_id, change.version, change.action, change.revision, change.order
        )
    except (studio.QueueChangedError, IntegrityError) as err:
        await session.rollback()
        raise HTTPException(409, "Queue changed. Refresh first.") from err
    return reply(request, await studio.live(session))


@router.get("/statistics")
async def statistics(request: Request, session: Session, principal: ReleaseReader) -> Response:
    guard(principal)
    return reply(request, await studio.statistics(session))


class Save(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["draft", "character", "outfit", "snippet", "favorite"]
    name: str = Field(min_length=1, max_length=100)
    payload: dict[str, Any]


@router.get("/library")
async def library(request: Request, session: Session, principal: ReleaseReader) -> Response:
    guard(principal)
    rows = await session.execute(
        select(StudioItem.id, StudioItem.name, StudioItem.kind)
        .where(StudioItem.user_id == principal.user_id)
        .order_by(StudioItem.created_at.desc())
    )
    return reply(
        request,
        dict(
            csrf=_form_csrf_token(request, principal),
            items=[dict(id=str(x.id), kind=x.kind, name=x.name) for x in rows],
        ),
    )


@router.post("/library")
async def save(
    request: Request, session: Session, principal: ReleaseManager, data: Save
) -> Response:
    guard(principal)
    if not data.name.strip() or len(json.dumps(data.payload)) > 512000:
        raise HTTPException(422, "Choose a name and a smaller preset")
    item = StudioItem(
        user_id=principal.user_id, name=data.name.strip(), kind=data.kind, payload=data.payload
    )
    session.add(item)
    try:
        await session.flush()
        saved = str(item.id)
        await session.commit()
    except IntegrityError as err:
        await session.rollback()
        raise HTTPException(409, "Name already in use") from err
    return reply(request, dict(id=saved))


@router.get("/library/{key}")
async def load_item(
    request: Request, session: Session, principal: ReleaseReader, key: UUID
) -> Response:
    guard(principal)
    item = await session.scalar(
        select(StudioItem).where(StudioItem.user_id == principal.user_id, StudioItem.id == key)
    )
    if item is None:
        raise HTTPException(404)
    return reply(request, item.payload)


@router.delete("/library/{key}")
async def remove_item(
    request: Request, session: Session, principal: ReleaseManager, key: UUID
) -> Response:
    guard(principal)
    item = await session.scalar(
        select(StudioItem).where(StudioItem.user_id == principal.user_id, StudioItem.id == key)
    )
    if item is None:
        raise HTTPException(404)
    await session.delete(item)
    await session.commit()
    return reply(request, dict(deleted=True))


class VideoSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: datetime | None = None
    end: datetime | None = None
    q: str = Field("", max_length=100)
    page: int = Field(0, ge=0, le=1000000)


@router.post("/videos")
async def videos(
    request: Request,
    session: Session,
    principal: ReleaseManager,
    search: VideoSearch,
) -> Response:
    guard(principal)
    start, end, q, page = search.start, search.end, search.q, search.page
    stmt = (
        select(
            I2VOutput.id,
            I2VOutput.created_at,
            I2VOutput.width,
            I2VOutput.height,
            I2VOutput.duration_ms,
        )
        .join(I2VJob, I2VJob.id == I2VOutput.job_id)
        .where(I2VJob.created_by_user_id == principal.user_id)
    )
    if start:
        stmt = stmt.where(I2VOutput.created_at >= start)
    if end:
        stmt = stmt.where(I2VOutput.created_at < end)
    if q.strip():
        stmt = stmt.where(I2VJob.positive_prompt.icontains(q.strip(), autoescape=True))
    rows = (
        await session.execute(
            stmt.order_by(I2VOutput.created_at.desc(), I2VOutput.id.desc())
            .offset(page * 50)
            .limit(51)
        )
    ).all()
    return reply(
        request,
        dict(
            more=len(rows) > 50,
            items=[
                dict(
                    id=str(x.id),
                    created=x.created_at.isoformat(),
                    width=x.width,
                    height=x.height,
                    ms=x.duration_ms,
                )
                for x in rows[:50]
            ],
        ),
    )


@router.get("/transfers")
async def transfers(request: Request, session: Session, principal: ReleaseReader) -> Response:
    guard(principal)
    rows = await session.execute(
        select(
            Release.title,
            FinishedSetArchive.review_task_id,
            FinishedSetArchive.state,
            MegaSetDelivery.state.label("mega"),
            MegaSetDelivery.total_item_count,
            MegaSetDelivery.uploaded_item_count,
        )
        .select_from(FinishedSetArchive)
        .join(ReleaseVersion, ReleaseVersion.id == FinishedSetArchive.release_version_id)
        .join(Release, Release.id == ReleaseVersion.release_id)
        .outerjoin(
            MegaSetDelivery, MegaSetDelivery.finished_set_archive_id == FinishedSetArchive.id
        )
        .order_by(FinishedSetArchive.created_at.desc())
        .limit(75)
    )
    return reply(
        request,
        [
            dict(
                title=x.title,
                task=str(x.review_task_id),
                archive=x.state.value,
                mega=x.mega.value if x.mega else None,
                total=x.total_item_count,
                done=x.uploaded_item_count,
            )
            for x in rows
        ],
    )


@router.post("/continue/{release_id}")
async def continuation(
    request: Request,
    principal: ReleaseManager,
    release_id: UUID,
    expected: int = Query(ge=1, le=10000),
) -> Response:
    from sqlalchemy.ext.asyncio import AsyncSession

    from gen_automation.services.generation import GenerationPlanError
    from gen_automation.services.releases import ConflictError
    from gen_automation.services.studio_continuation import continue_missing

    guard(principal)
    settings = request.app.state.settings
    if (
        not settings.gpu_allocation_enabled
        or not settings.salad_enabled
        or not request.app.state.object_store
    ):
        raise HTTPException(409, "Generation unavailable")
    try:
        async with request.app.state.database.engine.begin() as conn:
            if conn.dialect.name == "sqlite":
                await conn.exec_driver_sql("BEGIN IMMEDIATE")
            async with AsyncSession(
                bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
            ) as s:
                targets = await continue_missing(
                    s,
                    request.app.state.object_store,
                    settings,
                    f"admin:{principal.user_id}",
                    release_id,
                    expected,
                )
    except (ConflictError, GenerationPlanError, ValueError, KeyError, IntegrityError) as err:
        raise HTTPException(
            409, "Already continued or an exact recovery could not be verified."
        ) from err
    return reply(request, dict(queued=targets))


@router.get("/favorites")
async def favorites(request: Request, session: Session, principal: ReleaseReader) -> Response:
    from gen_automation.db.models import Asset

    guard(principal)
    rows = await session.execute(
        select(StudioItem.id, StudioItem.name, StudioItem.payload)
        .where(StudioItem.user_id == principal.user_id, StudioItem.kind == "favorite")
        .order_by(StudioItem.created_at.desc())
    )
    picked = {}
    for row in rows:
        try:
            picked[UUID(row.name)] = row
        except ValueError:
            continue
    info = {
        aid: (rid, title)
        for aid, rid, title in await session.execute(
            select(Asset.id, Release.id, Release.title)
            .join(Release, Release.id == Asset.release_id)
            .where(
                Asset.id.in_(picked.keys()), Asset.kind == "raw_master", Asset.state == "available"
            )
        )
    }
    return reply(
        request,
        [
            dict(
                id=str(item.id),
                kind="favorite",
                label=f"{info[aid][1]} · {str(item.payload.get('label', ''))[:150]}",
                href=f"/dashboard/releases/{info[aid][0]}#asset-{aid}",
            )
            for aid, item in picked.items()
            if aid in info
        ],
    )
