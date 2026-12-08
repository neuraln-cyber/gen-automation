from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from gen_automation.i2v_worker import eros_v1
from gen_automation.i2v_worker.artifacts import ModelBootstrapError
from gen_automation.i2v_worker.comfy import ComfyError, ComfyLoraError, ComfyUnhealthyError
from gen_automation.i2v_worker.face_stabilizer import (
    FaceDetector,
    FaceStabilizationError,
    FaceStabilizationReason,
    SourceFaceAnalysis,
    face_stabilizer_capability,
    preflight_source_face,
    stabilize_face_frames,
)
from gen_automation.i2v_worker.h3_lokken import LOKKEN_RECIPE, lokken_geometry
from gen_automation.i2v_worker.h3_loras import materialize_h3_lora
from gen_automation.i2v_worker.h3_upscale import h3_base_canvas
from gen_automation.i2v_worker.h3_variants import h3_job_matches_variant
from gen_automation.i2v_worker.media import (
    MediaError,
    download_input,
    encode_video,
    finalize_native_video,
    prepare_input_image,
    resolve_generation_settings,
    upload_video,
)
from gen_automation.i2v_worker.models import I2VJob, I2VResult, OutputResult
from gen_automation.i2v_worker.settings import I2VWorkerSettings
from gen_automation.i2v_worker.supervisor import WorkerSupervisor
from gen_automation.i2v_worker.workflow import (
    WorkflowError,
    effective_negative_prompt,
    effective_positive_prompt,
    load_workflow_template,
    lora_provenance,
    render_workflow,
)

_LOGGER = logging.getLogger(__name__)


async def _bounded_body(request: Request, maximum: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > maximum or int(declared) < 0:
                raise HTTPException(status_code=413, detail="request body too large")
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid request") from None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > maximum:
            raise HTTPException(status_code=413, detail="request body too large")
        chunks.append(chunk)
    return b"".join(chunks)


def create_i2v_worker_app(
    settings: I2VWorkerSettings,
    *,
    supervisor: WorkerSupervisor | None = None,
) -> FastAPI:
    resolved_supervisor = supervisor or WorkerSupervisor(settings)
    execution_lock = asyncio.Lock()
    workflow = load_workflow_template(
        settings.effective_workflow_template, profile=settings.profile
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await resolved_supervisor.start()
        try:
            yield
        finally:
            await resolved_supervisor.stop()

    app = FastAPI(
        title="DaSiWa I2V Worker",
        version="1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.get("/health")
    async def health() -> JSONResponse:
        return JSONResponse(
            status_code=503 if resolved_supervisor.failed else 200,
            content={"status": "failed" if resolved_supervisor.failed else "ok"},
        )

    async def _readiness() -> tuple[bool, dict[str, object]]:
        comfy = resolved_supervisor.comfy_client
        is_ready = bool(
            resolved_supervisor.ready
            and (not settings.queue_worker_enabled or resolved_supervisor.queue_ready)
            and comfy is not None
            and (settings.profile == "minimax_h3" or resolved_supervisor.face_detector is not None)
            and await comfy.ready()
        )
        content: dict[str, object] = {
            "status": "ready" if is_ready else "not_ready",
        }
        if is_ready:
            content["capability"] = {
                "schema": "gen-automation/i2v-worker-capability/v1",
                "lora_worker_enabled": settings.lora_worker_enabled,
                "profile": settings.profile,
                "private_manifest_source_sha256": (settings.private_manifest_source_sha256),
                "model_objects_sha256": settings.model_objects_sha256,
                "artifact_identity_sha256": settings.artifact_identity_sha256,
                "model_roles": [item.role for item in settings.model_objects],
                "source_revision": settings.source_revision,
                "face_stabilizer": face_stabilizer_capability(),
            }
            if settings.profile == "minimax_h3":
                content["capability"]["managed_h3_loras"] = True  # type: ignore[index]
                content["capability"]["h3_model_variant"] = settings.h3_model_variant  # type: ignore[index]
        return is_ready, content

    @app.get("/ready")
    async def ready() -> JSONResponse:
        is_ready, content = await _readiness()
        return JSONResponse(
            status_code=200 if is_ready else 503,
            content=content,
        )

    @app.get("/ready/capability/{manifest_sha256}/{artifact_identity_sha256}/{source_revision}")
    async def exact_capability(
        manifest_sha256: str,
        artifact_identity_sha256: str,
        source_revision: str,
    ) -> JSONResponse:
        if (
            (not settings.lora_worker_enabled and settings.profile != "minimax_h3")
            or settings.private_manifest_source_sha256 is None
            or settings.source_revision is None
            or manifest_sha256 != settings.private_manifest_source_sha256
            or artifact_identity_sha256 != settings.artifact_identity_sha256
            or source_revision != settings.source_revision
        ):
            raise HTTPException(status_code=404, detail="worker capability not found")
        is_ready, content = await _readiness()
        return JSONResponse(
            status_code=200 if is_ready else 503,
            content=content,
        )

    @app.post("/jobs/i2v", response_model=I2VResult)
    async def generate(request: Request) -> I2VResult:
        content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if content_type != "application/json":
            raise HTTPException(status_code=415, detail="application/json required")
        if (
            not resolved_supervisor.ready
            or resolved_supervisor.comfy_client is None
            or (settings.profile == "wan22" and resolved_supervisor.face_detector is None)
        ):
            raise HTTPException(status_code=503, detail="worker not ready")
        try:
            body = await _bounded_body(request, settings.max_body_bytes)
            job = I2VJob.model_validate_json(body, strict=True)
        except (ValidationError, ValueError, json.JSONDecodeError):
            raise HTTPException(status_code=400, detail="invalid request") from None
        if job.settings_snapshot.profile != settings.profile:
            raise HTTPException(status_code=409, detail="job requires a different worker profile")
        if not h3_job_matches_variant(
            job.settings_snapshot.model_dump(), settings.h3_model_variant
        ):
            raise HTTPException(status_code=409, detail="job requires a different H3 checkpoint")
        if job.settings_snapshot.match_source_resolution and not any(
            item.role == "h3_latent_upscaler" for item in settings.model_objects
        ):
            raise HTTPException(status_code=409, detail="worker has no H3 source-size upscaler")
        if settings.require_private_delivery and (
            job.input_grant.url.scheme != "https"
            or job.input_grant.url.host != settings.model_delivery_domain
        ):
            raise HTTPException(status_code=409, detail="private input delivery is required")
        if job.settings_snapshot.loras and not settings.lora_worker_enabled:
            raise HTTPException(
                status_code=409,
                detail="reviewed LoRAs are not enabled for this worker profile",
            )
        try:
            effective_positive_prompt(job.positive_prompt, job.settings_snapshot)
        except WorkflowError:
            raise HTTPException(status_code=400, detail="invalid reviewed LoRA prompt") from None

        async with execution_lock:
            if not resolved_supervisor.ready or resolved_supervisor.failed:
                raise HTTPException(status_code=503, detail="worker not ready")
            try:
                async with asyncio.timeout(settings.execution_timeout_seconds):
                    return await _run_job(
                        job,
                        settings=settings,
                        supervisor=resolved_supervisor,
                        workflow=workflow,
                    )
            except TimeoutError:
                # Stop the actual inference process, not just its HTTP waiter.
                await resolved_supervisor.stop()
                resolved_supervisor.failed = True
                raise HTTPException(
                    status_code=500, detail="generation time limit exceeded"
                ) from None
            except FaceStabilizationError as error:
                status_code = 422 if error.is_contract_failure else 500
                _LOGGER.warning(
                    "stable-expression processing failed: reason_code=%s status=%d "
                    "job_id=%s attempt_id=%s",
                    error.reason.name.lower(),
                    status_code,
                    job.job_id,
                    job.attempt_id,
                )
                if error.is_contract_failure:
                    raise HTTPException(
                        status_code=422,
                        detail="stable-expression face contract failed",
                    ) from None
                raise HTTPException(status_code=500, detail="generation failed") from None
            except ComfyLoraError:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "A selected LoRA could not be applied. "
                        "Use H3-compatible model LoRAs or clear the selection."
                    ),
                ) from None
            except ComfyUnhealthyError as error:
                _LOGGER.error(
                    "i2v_inference_unhealthy error_type=%s job_id=%s attempt_id=%s",
                    type(error).__name__,
                    job.job_id,
                    job.attempt_id,
                )
                await resolved_supervisor.recover_comfy()
                # Always fail THIS execution, even if recovery succeeds. No
                # internal replay, forged output, or changed sampling settings.
                raise HTTPException(
                    status_code=500, detail="inference runtime failed; recovery attempted"
                ) from None
            except (ComfyError, MediaError, WorkflowError, ModelBootstrapError):
                raise HTTPException(status_code=500, detail="generation failed") from None

    app.state.supervisor = resolved_supervisor
    return app


async def _run_job(
    job: I2VJob,
    *,
    settings: I2VWorkerSettings,
    supervisor: WorkerSupervisor,
    workflow: dict[str, Any],
) -> I2VResult:
    job_root = settings.runtime_root / "jobs" / str(job.attempt_id)
    input_suffix = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
    }[job.input_snapshot.content_type]
    input_name = f"source-{job.attempt_id}{input_suffix}"
    input_path = settings.runtime_root / "input" / input_name
    prepared_name = f"prepared-{job.attempt_id}.png"
    prepared_path = settings.runtime_root / "input" / prepared_name
    guide_name = f"guide-{job.attempt_id}.png"
    guide_path = settings.runtime_root / "input" / guide_name
    allow_http = settings.environment == "test"
    stage = "input_preparation"
    try:
        job_root.mkdir(parents=True, exist_ok=False, mode=0o700)
        for selection, grant in zip(
            job.settings_snapshot.h3_loras, job.h3_lora_grants, strict=True
        ):
            if selection.strength != 0:
                await asyncio.to_thread(materialize_h3_lora, grant, settings)
        await download_input(
            job.input_grant,
            job.input_snapshot,
            input_path,
            timeout_seconds=settings.network_timeout_seconds,
            attempts=settings.network_attempts,
            allow_http=allow_http,
        )
        generation_settings = resolve_generation_settings(
            job.settings_snapshot,
            source_width=job.input_snapshot.width,
            source_height=job.input_snapshot.height,
        )
        await asyncio.to_thread(
            prepare_input_image,
            input_path,
            prepared_path,
            width=generation_settings.width,
            height=generation_settings.height,
            **(
                {"reference_image": True}
                if generation_settings.profile == "minimax_h3"
                and generation_settings.h3_model_variant
                in {"eros_beta5", "eros_beta7", "eros_beta7_lokken", "eros_v1"}
                else {}
            ),
            **(
                {"preserve_source_resolution": True}
                if generation_settings.match_source_resolution
                else {}
            ),
        )
        if (
            generation_settings.h3_image_mode == "first_frame"
            and generation_settings.h3_model_variant not in {"eros_beta7_lokken", "eros_v1"}
        ):
            guide_width, guide_height = generation_settings.width, generation_settings.height
            if generation_settings.match_source_resolution:
                guide_width, guide_height = h3_base_canvas(guide_width, guide_height)
            # AddGuide otherwise center-crops internally. Fit the whole source
            # to its base canvas first; the REF2VA image above stays unmodified.
            await asyncio.to_thread(
                prepare_input_image,
                input_path,
                guide_path,
                width=guide_width,
                height=guide_height,
            )
        face_detector: FaceDetector | None = None
        source_face: SourceFaceAnalysis | None = None
        if generation_settings.face_fidelity == "stable_expression":
            face_detector = supervisor.face_detector
            if face_detector is None:
                raise FaceStabilizationError(FaceStabilizationReason.UNAVAILABLE)
            source_face = await asyncio.to_thread(
                preflight_source_face,
                prepared_path,
                face_detector,
            )
        rendered, seed, _prefix = render_workflow(
            workflow,
            input_filename=prepared_name,
            guide_filename=(
                guide_name
                if generation_settings.h3_image_mode == "first_frame"
                and generation_settings.h3_model_variant not in {"eros_beta7_lokken", "eros_v1"}
                else None
            ),
            positive_prompt=job.positive_prompt,
            negative_prompt=job.negative_prompt,
            settings=generation_settings,
            job_id=job.job_id,
            attempt_id=job.attempt_id,
            model_paths={
                item.role: item.install_path.split("/", 2)[2] for item in settings.model_objects
            },
        )
        resolved_positive_prompt = effective_positive_prompt(
            job.positive_prompt,
            generation_settings,
        )
        resolved_negative_prompt = effective_negative_prompt(
            job.negative_prompt,
            generation_settings,
        )
        comfy = supervisor.comfy_client
        if comfy is None:
            raise MediaError("worker lost ComfyUI")
        stage = "inference"
        frames = await comfy.execute(rendered, settings.runtime_root / "output")
        base_result: OutputResult | None = None
        if generation_settings.h3_save_base_video:
            stage = "base_finalization"
            if len(frames) != 2 or job.base_video_grant is None:
                raise MediaError("base-video diagnostic output is missing")
            base_width, base_height = h3_base_canvas(
                generation_settings.width, generation_settings.height
            )
            base_settings = generation_settings.model_copy(
                update={
                    "width": base_width,
                    "height": base_height,
                    "match_source_resolution": False,
                    "match_source_aspect": False,
                    "h3_save_base_video": False,
                }
            )
            base_root = job_root / "base"
            base_root.mkdir(mode=0o700)
            base_video, base_metadata = await asyncio.to_thread(
                finalize_native_video,
                (frames[1],),
                base_settings,
                base_root,
                source_width=base_width,
                source_height=base_height,
            )
            stage = "base_upload"
            base_version, base_bytes, base_sha = await upload_video(
                base_video,
                job.base_video_grant,
                timeout_seconds=settings.network_timeout_seconds,
                attempts=settings.network_attempts,
                allow_http=allow_http,
            )
            base_result = OutputResult(
                storage_backend=job.base_video_grant.storage_backend,
                storage_bucket=job.base_video_grant.storage_bucket,
                object_key=job.base_video_grant.object_key,
                object_version_id=base_version,
                sha256=base_sha,
                width=base_metadata["width"],
                height=base_metadata["height"],
                frame_count=base_metadata["frame_count"],
                fps=base_metadata["fps"],
                duration_ms=base_metadata["duration_ms"],
                byte_size=base_bytes,
                metadata={"stage": "pre_upscale", "seed": seed},
            )
            frames = (frames[0],)
        face_metadata: dict[str, object] | None = None
        if generation_settings.face_fidelity == "stable_expression":
            if face_detector is None or source_face is None:
                raise FaceStabilizationError(FaceStabilizationReason.UNAVAILABLE)
            stabilized = await asyncio.to_thread(
                stabilize_face_frames,
                prepared_path,
                frames,
                job_root / "face-stabilized-frames",
                detector=face_detector,
                source_analysis=source_face,
            )
            frames = stabilized.frames
            face_metadata = stabilized.metadata
        stage = "final_finalization"
        video, metadata = await asyncio.to_thread(
            finalize_native_video if generation_settings.profile == "minimax_h3" else encode_video,
            frames,
            generation_settings,
            job_root,
            source_width=job.input_snapshot.width,
            source_height=job.input_snapshot.height,
        )
        stage = "final_upload"
        version_id, byte_size, sha256 = await upload_video(
            video,
            job.output_grant,
            timeout_seconds=settings.network_timeout_seconds,
            attempts=settings.network_attempts,
            allow_http=allow_http,
        )
        output_metadata: dict[str, Any] = {
            "workflow": (
                (
                    {
                        "fl2va_int8": "minimax-h3-native-i2v",
                        "eros_beta5": "minimax-h3-eros-ref2va",
                        "eros_beta7": "minimax-h3-eros-beta7-ref2va-vsa",
                        "eros_beta7_lokken": "lokken-simple-v5-hq-20261101",
                        "eros_v1": eros_v1.RECIPE,
                    }.get(generation_settings.h3_model_variant or "", "dasiwa-minimax-h3-i2v-v1")
                )
                if settings.profile == "minimax_h3"
                else "dasiwa-wan22-i2v-v1"
            ),
            "audio": settings.profile == "minimax_h3",
            "seed": seed,
            "codec": metadata["codec"],
            "pixel_format": metadata["pixel_format"],
            "faststart": metadata["faststart"],
            "native_width": metadata["native_width"],
            "native_height": metadata["native_height"],
            "upscale": metadata["upscale"],
            "loop_mode": metadata["loop_mode"],
            "loop_count": metadata["loop_count"],
            "source_fit": metadata["source_fit"],
            "match_source_aspect": metadata["match_source_aspect"],
            "match_source_resolution": generation_settings.match_source_resolution,
            "loras": lora_provenance(generation_settings),
            "effective_positive_prompt": resolved_positive_prompt,
            "effective_negative_prompt": resolved_negative_prompt,
            "face_fidelity": generation_settings.face_fidelity,
        }
        if face_metadata is not None:
            output_metadata["face_stabilization"] = face_metadata
        if generation_settings.h3_model_variant in {
            "eros_beta5",
            "eros_beta7",
            "eros_beta7_lokken",
        }:
            output_metadata["h3_image_mode"] = generation_settings.h3_image_mode
            output_metadata["h3_attention_backend"] = generation_settings.h3_attention_backend
            output_metadata["h3_latent_contrast"] = generation_settings.h3_latent_contrast
            output_metadata["h3_refine_steps"] = generation_settings.h3_refine_steps
            if generation_settings.h3_model_variant in {"eros_beta7", "eros_beta7_lokken"}:
                output_metadata["h3_sparse_attention_recipe"] = "vsa_10_percent_start_zero"
        if base_result is not None:
            output_metadata["h3_base_video"] = base_result.model_dump(mode="json")
        if generation_settings.h3_v1 is not None:
            output_metadata["h3_v1"] = generation_settings.h3_v1.model_dump(mode="json")
            output_metadata["geometry"] = asdict(eros_v1.geometry(generation_settings))
        if generation_settings.h3_lokken is not None:
            output_metadata["h3_lokken"] = {
                "recipe": LOKKEN_RECIPE,
                "settings": generation_settings.h3_lokken.model_dump(mode="json"),
                "geometry": asdict(lokken_geometry(generation_settings)),
                "audio_source": "first_pass_denoised",
                "grain_seeded": False,
            }
        return I2VResult(
            job_id=job.job_id,
            attempt_id=job.attempt_id,
            request_sha256=job.request_sha256,
            output=OutputResult(
                storage_backend=job.output_grant.storage_backend,
                storage_bucket=job.output_grant.storage_bucket,
                object_key=job.output_grant.object_key,
                object_version_id=version_id,
                sha256=sha256,
                width=metadata["width"],
                height=metadata["height"],
                frame_count=metadata["frame_count"],
                fps=metadata["fps"],
                duration_ms=metadata["duration_ms"],
                byte_size=byte_size,
                metadata=output_metadata,
            ),
        )
    except MediaError as error:
        # Never log exception messages, FFmpeg stderr, paths, prompts or grants.
        _LOGGER.warning(
            "i2v_media_failed stage=%s reason_code=%s job_id=%s attempt_id=%s",
            stage,
            error.reason.value,
            job.job_id,
            job.attempt_id,
        )
        raise
    finally:
        input_path.unlink(missing_ok=True)
        prepared_path.unlink(missing_ok=True)
        guide_path.unlink(missing_ok=True)
        shutil.rmtree(job_root, ignore_errors=True)
        output_attempt = (
            settings.runtime_root / "output/i2v" / str(job.job_id) / str(job.attempt_id)
        )
        shutil.rmtree(output_attempt, ignore_errors=True)
