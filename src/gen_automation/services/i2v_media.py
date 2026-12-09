"""Private media ingress and egress for the focused image-to-video workflow.

This module deliberately owns only media mechanics.  It validates image bytes,
binds direct uploads to the authenticated operator, promotes immutable inputs,
and creates short-lived output links.  It does not make content, character, or
licensing decisions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gen_automation.db.models import Asset, GenerationJob, Release, ReleaseVersion
from gen_automation.domain.enums import AssetKind, AssetState
from gen_automation.domain.i2v import (
    I2VAttemptSnapshot,
    I2VInputRegistration,
    I2VInputSnapshot,
    I2VInputSource,
    I2VJobSnapshot,
    I2VOutputRegistration,
    I2VOutputSnapshot,
)
from gen_automation.domain.ids import uuid7
from gen_automation.i2v_worker import eros_v1
from gen_automation.i2v_worker.h3_lokken import LOKKEN_RECIPE, lokken_geometry
from gen_automation.i2v_worker.h3_upscale import h3_base_canvas
from gen_automation.i2v_worker.media import MediaError, resolve_generation_settings
from gen_automation.i2v_worker.models import (
    GenerationSettings,
    ModelObject,
    OutputResult,
    source_resolution_canvas,
)
from gen_automation.integrations.runpod.models import JSONValue
from gen_automation.services.h3_loras import H3LoraUnavailableError, resolve_h3_loras
from gen_automation.services.i2v import register_i2v_input
from gen_automation.storage.base import (
    ObjectAlreadyExistsError,
    ObjectMetadata,
    ObjectNotFoundError,
    ObjectStore,
    ObjectStoreError,
    ObjectTooLargeError,
    PresignedUpload,
)
from gen_automation.storage.images import (
    ImageVerificationError,
    VerifiedImage,
    verify_image_bytes_isolated,
)


class I2VMediaError(Exception):
    """Base error for I2V media operations."""


class I2VMediaNotFoundError(I2VMediaError):
    pass


class I2VMediaConflictError(I2VMediaError):
    pass


class I2VMediaStorageError(I2VMediaError):
    pass


@dataclass(frozen=True, slots=True)
class I2VLibraryImage:
    asset_id: UUID
    display_name: str
    preview_url: str
    width: int
    height: int
    byte_size: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class I2VUploadIntent:
    upload_id: UUID
    display_name: str
    content_type: str
    max_bytes: int
    grant: PresignedUpload


@dataclass(frozen=True, slots=True)
class I2VSignedGrantBuilder:
    """Issue attempt-scoped S3 grants without persisting their signatures."""

    store: ObjectStore
    expires_in: int
    output_prefix: str = "i2v/outputs"
    model_store: ObjectStore | None = None
    sessions: async_sessionmaker[AsyncSession] | None = None

    async def build(
        self,
        *,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
    ) -> dict[str, JSONValue]:
        snapshot = job.input_snapshot
        if (
            snapshot.get("storage_backend") != self.store.backend
            or snapshot.get("storage_bucket") != self.store.bucket
            or not isinstance(snapshot.get("object_key"), str)
            or not isinstance(snapshot.get("object_version_id"), str)
        ):
            raise I2VMediaConflictError("I2V input is not an immutable object in this store")
        expires_at = datetime.now(UTC) + timedelta(seconds=self.expires_in)
        try:
            input_url = await self.store.presign_download(
                key=snapshot["object_key"],
                version_id=snapshot["object_version_id"],
                expires_in=self.expires_in,
            )
            output_key = f"{self.output_prefix}/{job.job_id}/{attempt.attempt_id}.mp4"
            output = await self.store.presign_put(
                key=output_key,
                content_type="video/mp4",
                metadata={
                    "i2v-job-id": str(job.job_id),
                    "i2v-attempt-id": str(attempt.attempt_id),
                    "request-sha256": job.request_sha256,
                },
                expires_in=self.expires_in,
            )
        except ObjectStoreError as error:
            raise I2VMediaStorageError("private I2V grants could not be issued") from error
        if output.method != "PUT" or output.fields:
            raise I2VMediaStorageError("private store did not issue a direct PUT grant")
        additions: dict[str, JSONValue] = {
            "input_grant": {
                "method": "GET",
                "url": input_url,
                "expires_at": expires_at.isoformat(),
            },
            "output_grant": {
                "method": "PUT",
                "url": output.url,
                "headers": cast(JSONValue, output.headers),
                "storage_backend": self.store.backend,
                "storage_bucket": self.store.bucket,
                "object_key": output_key,
                "expires_at": expires_at.isoformat(),
            },
        }
        if job.settings_snapshot.get("h3_save_base_video"):
            if job.settings_snapshot.get(
                "profile"
            ) != "minimax_h3" or not job.settings_snapshot.get("match_source_resolution"):
                raise I2VMediaConflictError(
                    "base-video diagnostics require H3 source-size delivery"
                )
            base_key = output_key[:-4] + ".base.mp4"
            try:
                base = await self.store.presign_put(
                    key=base_key,
                    content_type="video/mp4",
                    metadata={
                        "i2v-job-id": str(job.job_id),
                        "i2v-attempt-id": str(attempt.attempt_id),
                        "request-sha256": job.request_sha256,
                        "i2v-stage": "pre_upscale",
                    },
                    expires_in=self.expires_in,
                )
            except ObjectStoreError:
                raise I2VMediaStorageError("private diagnostic grant could not be issued") from None
            if base.method != "PUT" or base.fields:
                raise I2VMediaStorageError("private store did not issue a diagnostic PUT grant")
            additions["base_video_grant"] = {
                "method": "PUT",
                "url": base.url,
                "headers": cast(JSONValue, base.headers),
                "storage_backend": self.store.backend,
                "storage_bucket": self.store.bucket,
                "object_key": base_key,
                "expires_at": expires_at.isoformat(),
            }
        if job.settings_snapshot.get("h3_loras"):
            if self.model_store is None or self.sessions is None:
                raise I2VMediaStorageError("H3 LoRA private storage is unavailable")
            grants: list[JSONValue] = []
            try:
                async with self.sessions() as session:
                    rows = await resolve_h3_loras(
                        session,
                        job.settings_snapshot,
                        actor_user_id=job.created_by_user_id,
                        existing_job=True,
                    )
                    for row in rows:
                        if row.storage_bucket != self.model_store.bucket:
                            raise H3LoraUnavailableError("H3 LoRA storage identity changed")
                        url = await self.model_store.presign_download(
                            key=row.object_key,
                            version_id=row.object_version_id,
                            expires_in=self.expires_in,
                        )
                        grants.append(
                            {
                                "artifact_id": str(row.id),
                                "sha256": row.artifact_sha256,
                                "byte_size": row.byte_size,
                                "download": {
                                    "method": "GET",
                                    "url": url,
                                    "expires_at": expires_at.isoformat(),
                                },
                            }
                        )
            except H3LoraUnavailableError:
                raise
            except ObjectStoreError:
                raise I2VMediaStorageError("private H3 LoRA grants could not be issued") from None
            additions["h3_lora_grants"] = grants
        return additions

    async def verify_output(
        self,
        *,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
        output: I2VOutputRegistration,
    ) -> None:
        expected_key = f"{self.output_prefix}/{job.job_id}/{attempt.attempt_id}.mp4"
        if job.settings_snapshot.get("h3_model_variant") in ("eros_beta7_lokken", "eros_v1"):
            v1 = job.settings_snapshot["h3_model_variant"] == "eros_v1"
            try:
                recipe_settings = resolve_generation_settings(
                    GenerationSettings.model_validate(job.settings_snapshot),
                    source_width=int(job.input_snapshot["width"]),
                    source_height=int(job.input_snapshot["height"]),
                )
                geometry = (
                    eros_v1.geometry(recipe_settings) if v1 else lokken_geometry(recipe_settings)
                )
                if (
                    (output.width, output.height) != (geometry.output_width, geometry.output_height)
                    or output.frame_count != recipe_settings.frame_count
                    or output.fps != recipe_settings.fps
                    or output.metadata.get("workflow") != (eros_v1.RECIPE if v1 else LOKKEN_RECIPE)
                ):
                    raise ValueError
            except (ValueError, KeyError, TypeError, MediaError):
                raise I2VMediaConflictError(
                    f"{'Eros v1' if v1 else 'Lokken'} output does not match the frozen recipe"
                ) from None
        raw_base = output.metadata.get("h3_base_video")
        if bool(job.settings_snapshot.get("h3_save_base_video")) != (raw_base is not None):
            raise I2VMediaConflictError("diagnostic output does not match this job")
        await self._verify_media(job=job, attempt=attempt, output=output, expected_key=expected_key)
        if raw_base is not None:
            try:
                base = OutputResult.model_validate(raw_base)
                canvas = source_resolution_canvas(
                    job.input_snapshot["width"], job.input_snapshot["height"]
                )
            except (ValidationError, KeyError, ValueError, TypeError):
                raise I2VMediaConflictError("diagnostic output contract is invalid") from None
            if (
                (base.width, base.height) != h3_base_canvas(*canvas)
                or base.frame_count != output.frame_count
                or base.fps != output.fps
                or base.metadata != {"stage": "pre_upscale", "seed": output.metadata.get("seed")}
            ):
                raise I2VMediaConflictError("diagnostic output does not match the generation")
            await self._verify_media(
                job=job,
                attempt=attempt,
                output=I2VOutputRegistration.model_validate(base.model_dump()),
                expected_key=expected_key[:-4] + ".base.mp4",
                stage="pre_upscale",
            )

    async def _verify_media(
        self,
        *,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
        output: I2VOutputRegistration,
        expected_key: str,
        stage: str | None = None,
    ) -> None:
        if (
            output.storage_backend != self.store.backend
            or output.storage_bucket != self.store.bucket
            or output.object_key != expected_key
            or output.object_version_id is None
        ):
            raise I2VMediaConflictError("I2V output identity is invalid")
        try:
            metadata = await self.store.head(
                output.object_key,
                version_id=output.object_version_id,
            )
            if metadata is None:
                raise I2VMediaConflictError("I2V output object was not found")
            expected_metadata = {
                "i2v-job-id": str(job.job_id),
                "i2v-attempt-id": str(attempt.attempt_id),
                "request-sha256": job.request_sha256,
            }
            if stage is not None:
                expected_metadata["i2v-stage"] = stage
            if (
                metadata.byte_size != output.byte_size
                or metadata.content_type != "video/mp4"
                or any(
                    metadata.metadata.get(key) != value for key, value in expected_metadata.items()
                )
            ):
                raise I2VMediaConflictError("I2V output metadata is invalid")
            digest = await self.store.sha256(
                output.object_key,
                max_bytes=output.byte_size,
                version_id=output.object_version_id,
                etag=metadata.etag,
            )
            if digest.byte_size != output.byte_size or digest.sha256 != output.sha256:
                raise I2VMediaConflictError("I2V output checksum is invalid")
        except I2VMediaError:
            raise
        except ObjectStoreError as error:
            raise I2VMediaStorageError("private I2V output could not be verified") from error


@dataclass(frozen=True, slots=True)
class I2VRunPodGrantBuilder:
    """Issue input/output plus immutable model grants for one RunPod job."""

    store: ObjectStore
    model_store: ObjectStore
    expires_in: int
    model_objects: tuple[ModelObject, ...]
    output_prefix: str = "i2v/outputs"

    async def build(
        self,
        *,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
    ) -> dict[str, JSONValue]:
        base = I2VSignedGrantBuilder(
            store=self.store,
            expires_in=self.expires_in,
            output_prefix=self.output_prefix,
        )
        additions = await base.build(job=job, attempt=attempt)
        expires_at = datetime.now(UTC) + timedelta(seconds=self.expires_in)
        grants: list[JSONValue] = []
        try:
            for model in self.model_objects:
                if model.bucket != self.model_store.bucket:
                    raise I2VMediaConflictError(
                        "I2V model object is outside the configured private store"
                    )
                url = await self.model_store.presign_download(
                    key=model.key,
                    version_id=model.version_id,
                    expires_in=self.expires_in,
                )
                grants.append(
                    {
                        "role": model.role,
                        "method": "GET",
                        "url": url,
                        "expires_at": expires_at.isoformat(),
                        "byte_size": model.byte_size,
                        "sha256": model.sha256,
                    }
                )
        except ObjectStoreError as error:
            raise I2VMediaStorageError("private I2V model grants could not be issued") from error
        additions["model_grants"] = grants
        return additions

    async def verify_output(
        self,
        *,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
        output: I2VOutputRegistration,
    ) -> None:
        await I2VSignedGrantBuilder(
            store=self.store,
            expires_in=self.expires_in,
            output_prefix=self.output_prefix,
        ).verify_output(job=job, attempt=attempt, output=output)


_UPLOAD_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})


async def list_i2v_library_images(
    session: AsyncSession,
    *,
    limit: int = 100,
) -> tuple[I2VLibraryImage, ...]:
    """List recent, verified generation masters for the source picker."""

    if isinstance(limit, bool) or limit < 1 or limit > 200:
        raise ValueError("limit must be between 1 and 200")
    rows = (
        await session.execute(
            select(Asset, Release.title)
            .join(GenerationJob, GenerationJob.id == Asset.generation_job_id)
            .join(ReleaseVersion, ReleaseVersion.id == GenerationJob.release_version_id)
            .join(Release, Release.id == ReleaseVersion.release_id)
            .where(
                Asset.kind == AssetKind.RAW_MASTER,
                Asset.state == AssetState.AVAILABLE,
                Asset.sha256.is_not(None),
                Asset.width.is_not(None),
                Asset.height.is_not(None),
                Asset.byte_size.is_not(None),
            )
            .order_by(desc(Asset.available_at), desc(Asset.created_at), desc(Asset.id))
            .limit(limit)
        )
    ).all()
    return tuple(
        I2VLibraryImage(
            asset_id=asset.id,
            display_name=f"{title} · image {(asset.output_index or 0) + 1}",
            preview_url=_library_preview_url(
                asset_id=asset.id, source_sha256=_required_text(asset.sha256)
            ),
            width=_required_int(asset.width),
            height=_required_int(asset.height),
            byte_size=_required_int(asset.byte_size),
            created_at=asset.available_at or asset.created_at,
        )
        for asset, title in rows
    )


async def create_i2v_upload_intent(
    store: ObjectStore,
    *,
    actor_user_id: UUID,
    display_name: str,
    content_type: str,
    max_bytes: int,
    expires_in: int,
) -> I2VUploadIntent:
    normalized_name = _display_name(display_name)
    normalized_type = content_type.strip().lower()
    if normalized_type not in _UPLOAD_CONTENT_TYPES:
        raise I2VMediaConflictError("upload must be a JPEG, PNG, or WebP image")
    if isinstance(max_bytes, bool) or max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    if isinstance(expires_in, bool) or expires_in <= 0:
        raise ValueError("expires_in must be positive")
    upload_id = uuid7()
    key = _staging_key(actor_user_id=actor_user_id, upload_id=upload_id)
    metadata = {
        "i2v-upload-id": str(upload_id),
        "actor-user-id": str(actor_user_id),
        "declared-content-type": normalized_type,
    }
    try:
        grant = await store.presign_upload(
            key=key,
            content_type=normalized_type,
            metadata=metadata,
            expires_in=expires_in,
            max_bytes=max_bytes,
        )
    except ObjectStoreError as error:
        raise I2VMediaStorageError("private storage could not issue an upload") from error
    return I2VUploadIntent(
        upload_id=upload_id,
        display_name=normalized_name,
        content_type=normalized_type,
        max_bytes=max_bytes,
        grant=grant,
    )


async def complete_i2v_upload(
    session: AsyncSession,
    store: ObjectStore,
    *,
    actor_user_id: UUID,
    upload_id: UUID,
    display_name: str,
    max_bytes: int,
) -> I2VInputSnapshot:
    """Verify a direct upload and register an immutable I2V input."""

    staging_key = _staging_key(actor_user_id=actor_user_id, upload_id=upload_id)
    try:
        staging = await store.head(staging_key)
        if staging is None:
            raise I2VMediaNotFoundError("uploaded image was not found")
        _validate_staging(
            staging, actor_user_id=actor_user_id, upload_id=upload_id, max_bytes=max_bytes
        )
        body = await store.read_bytes(
            staging_key,
            max_bytes=max_bytes,
            version_id=staging.version_id,
            etag=staging.etag,
        )
        verified = await verify_image_bytes_isolated(body)
        declared_type = staging.metadata.get("declared-content-type")
        if staging.content_type != declared_type or verified.content_type != declared_type:
            raise I2VMediaConflictError("uploaded image type does not match the upload intent")
        destination_key, promoted = await _promote_input(
            store,
            source_key=staging_key,
            source=staging,
            verified=verified,
            actor_user_id=actor_user_id,
            upload_id=upload_id,
        )
        snapshot = await register_i2v_input(
            session,
            actor_user_id=actor_user_id,
            registration=I2VInputRegistration(
                source=I2VInputSource.UPLOAD,
                display_name=_display_name(display_name),
                storage_backend=store.backend,
                storage_bucket=store.bucket,
                object_key=destination_key,
                object_version_id=promoted.version_id,
                sha256=verified.sha256,
                content_type=verified.content_type,
                width=verified.width,
                height=verified.height,
                byte_size=verified.byte_size,
                metadata={"upload_id": str(upload_id)},
            ),
        )
    except I2VMediaError:
        raise
    except (ImageVerificationError, ObjectTooLargeError) as error:
        raise I2VMediaConflictError("uploaded image is invalid or unsafe") from error
    except (ObjectNotFoundError, ObjectStoreError) as error:
        raise I2VMediaStorageError("private storage could not verify the upload") from error

    # The immutable copy is registered before staging cleanup.  Cleanup failure
    # is harmless and must not turn a usable input into a failed request.
    try:
        await store.delete(staging_key, version_id=staging.version_id)
    except ObjectStoreError:
        pass
    return snapshot


async def register_i2v_generation_asset(
    session: AsyncSession,
    store: ObjectStore,
    *,
    actor_user_id: UUID,
    asset_id: UUID,
) -> I2VInputSnapshot:
    asset = await session.get(Asset, asset_id)
    if asset is None or asset.kind != AssetKind.RAW_MASTER:
        raise I2VMediaNotFoundError("generated image was not found")
    if (
        asset.state != AssetState.AVAILABLE
        or asset.object_key is None
        or asset.sha256 is None
        or asset.content_type is None
        or asset.width is None
        or asset.height is None
        or asset.byte_size is None
    ):
        raise I2VMediaConflictError("generated image is not available")
    if asset.storage_backend != store.backend or asset.storage_bucket != store.bucket:
        raise I2VMediaConflictError("generated image belongs to another private store")
    extension = _extension_for_content_type(asset.content_type)
    destination_key = _input_key(asset.sha256, extension)
    metadata = {
        "sha256": asset.sha256,
        "source-asset-id": str(asset.id),
        "actor-user-id": str(actor_user_id),
    }
    try:
        promoted = await _copy_or_match(
            store,
            source_key=asset.object_key,
            destination_key=destination_key,
            content_type=asset.content_type,
            metadata=metadata,
            source_version_id=asset.object_version_id,
            source_etag=None,
            expected_sha256=asset.sha256,
            expected_size=asset.byte_size,
        )
    except (ObjectNotFoundError, ObjectStoreError) as error:
        raise I2VMediaStorageError("private storage could not prepare the image") from error
    return await register_i2v_input(
        session,
        actor_user_id=actor_user_id,
        registration=I2VInputRegistration(
            source=I2VInputSource.GENERATION,
            asset_id=asset.id,
            display_name=f"Generated image {str(asset.id)[:8]}",
            storage_backend=store.backend,
            storage_bucket=store.bucket,
            object_key=destination_key,
            object_version_id=promoted.version_id,
            sha256=asset.sha256,
            content_type=asset.content_type,
            width=asset.width,
            height=asset.height,
            byte_size=asset.byte_size,
            metadata={"source_asset_id": str(asset.id)},
        ),
    )


def base_video_snapshot(output: I2VOutputSnapshot) -> I2VOutputSnapshot | None:
    """Read only a verified companion belonging to this exact final output."""
    raw = output.metadata.get("h3_base_video")
    if raw is None:
        return None
    try:
        base = OutputResult.model_validate(raw)
    except ValidationError:
        raise I2VMediaConflictError("diagnostic video metadata is invalid") from None
    if (
        base.storage_backend != output.storage_backend
        or base.storage_bucket != output.storage_bucket
        or base.object_key != output.object_key[:-4] + ".base.mp4"
        or base.object_version_id is None
        or base.metadata != {"stage": "pre_upscale", "seed": output.metadata.get("seed")}
    ):
        raise I2VMediaConflictError("diagnostic video identity is invalid")
    return output.model_copy(update=base.model_dump())


async def presign_i2v_output_download(
    store: ObjectStore,
    *,
    output: I2VOutputSnapshot,
    expires_in: int,
    attachment: bool = False,
    delivery_domain: str | None = None,
) -> str:
    if output.storage_backend != store.backend or output.storage_bucket != store.bucket:
        raise I2VMediaConflictError("video belongs to another private store")
    try:
        signed = await store.presign_download(
            key=output.object_key,
            expires_in=expires_in,
            # CloudFront rejects this signed response override on the current
            # private route. The dashboard saves a Blob with its local filename;
            # never silently turn an H3 attachment into paid direct-S3 egress.
            download_name=f"i2v-{output.job_id}.mp4"
            if attachment and not delivery_domain
            else None,
            version_id=output.object_version_id,
        )
        if delivery_domain:
            from urllib.parse import urlsplit

            parts = urlsplit(signed)
            if parts.scheme != "https" or parts.netloc != delivery_domain:
                raise I2VMediaStorageError("private video delivery is unavailable")
        return signed
    except (ObjectNotFoundError, ObjectStoreError) as error:
        raise I2VMediaStorageError("video download is temporarily unavailable") from error


def _staging_key(*, actor_user_id: UUID, upload_id: UUID) -> str:
    return f"i2v/staging/{actor_user_id}/{upload_id}"


def _library_preview_url(*, asset_id: UUID, source_sha256: str) -> str:
    return f"/api/v1/i2v/source-images/{asset_id}/preview/{source_sha256[:16]}.jpg"


def _input_key(sha256: str, extension: str) -> str:
    return f"i2v/inputs/sha256/{sha256[:2]}/{sha256}.{extension}"


def _display_name(value: str) -> str:
    normalized = Path(value.strip()).name
    if not normalized or len(normalized) > 255:
        raise I2VMediaConflictError("display name must contain 1 to 255 characters")
    return normalized


def _extension_for_content_type(content_type: str) -> str:
    try:
        return {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[content_type]
    except KeyError:
        raise I2VMediaConflictError("image type is not supported") from None


def _validate_staging(
    staging: ObjectMetadata,
    *,
    actor_user_id: UUID,
    upload_id: UUID,
    max_bytes: int,
) -> None:
    expected = {
        "i2v-upload-id": str(upload_id),
        "actor-user-id": str(actor_user_id),
    }
    if any(staging.metadata.get(name) != value for name, value in expected.items()):
        raise I2VMediaConflictError("upload identity does not match this request")
    if staging.byte_size < 1 or staging.byte_size > max_bytes:
        raise I2VMediaConflictError("uploaded image exceeds the configured image size")
    if staging.content_type not in _UPLOAD_CONTENT_TYPES:
        raise I2VMediaConflictError("uploaded image type is not supported")


async def _promote_input(
    store: ObjectStore,
    *,
    source_key: str,
    source: ObjectMetadata,
    verified: VerifiedImage,
    actor_user_id: UUID,
    upload_id: UUID,
) -> tuple[str, ObjectMetadata]:
    destination_key = _input_key(verified.sha256, verified.extension)
    promoted = await _copy_or_match(
        store,
        source_key=source_key,
        destination_key=destination_key,
        content_type=verified.content_type,
        metadata={
            "sha256": verified.sha256,
            "actor-user-id": str(actor_user_id),
            "source-upload-id": str(upload_id),
        },
        source_version_id=source.version_id,
        source_etag=source.etag,
        expected_sha256=verified.sha256,
        expected_size=verified.byte_size,
    )
    return destination_key, promoted


async def _copy_or_match(
    store: ObjectStore,
    *,
    source_key: str,
    destination_key: str,
    content_type: str,
    metadata: dict[str, str],
    source_version_id: str | None,
    source_etag: str | None,
    expected_sha256: str,
    expected_size: int,
) -> ObjectMetadata:
    try:
        result = await store.copy_if_absent(
            source_key=source_key,
            destination_key=destination_key,
            content_type=content_type,
            metadata=metadata,
            source_version_id=source_version_id,
            source_etag=source_etag,
        )
    except ObjectAlreadyExistsError:
        existing = await store.head(destination_key)
        if existing is None:
            raise I2VMediaStorageError("immutable input disappeared during promotion") from None
        if (
            existing.byte_size != expected_size
            or existing.content_type != content_type
            or existing.metadata.get("sha256") != expected_sha256
        ):
            raise I2VMediaConflictError(
                "immutable input destination contains different bytes"
            ) from None
        result = existing
    if result.byte_size != expected_size or result.content_type != content_type:
        raise I2VMediaConflictError("promoted image metadata does not match its source")
    return result


def _required_text(value: str | None) -> str:
    if value is None:
        raise RuntimeError("complete asset is missing text metadata")
    return value


def _required_int(value: int | None) -> int:
    if value is None:
        raise RuntimeError("complete asset is missing numeric metadata")
    return value
