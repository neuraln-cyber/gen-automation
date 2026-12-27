"""Resolve references by existing private master ID, never by a user-supplied URL."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from gen_automation.db.models import Asset
from gen_automation.domain.enums import AssetKind, AssetState


async def style_master(session: AsyncSession, asset_id: UUID) -> Asset:
    asset = await session.get(Asset, asset_id, populate_existing=True)
    if (
        not asset
        or asset.kind != AssetKind.RAW_MASTER
        or asset.state != AssetState.AVAILABLE
        or not asset.sha256
        or not asset.object_key
        or not asset.object_version_id
        or asset.object_version_id == "null"
        or not asset.byte_size
        or asset.byte_size > 25 * 1024 * 1024
        or not asset.width
        or not asset.height
        or asset.width * asset.height > 12_000_000
        or asset.content_type not in {"image/png", "image/jpeg", "image/webp"}
    ):
        raise ValueError("Choose an available, versioned image master from Review for SnapRef.")
    return asset
