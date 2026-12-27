import asyncio
import base64
import binascii
import hashlib
import hmac
import io
import json
import math
import re
import sys
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import httpx2
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from PIL import Image, UnidentifiedImageError
from pydantic import TypeAdapter, ValidationError

from gen_automation.domain.deliverability import require_comfy_workflow_deliverability
from gen_automation.gpu_worker.diagnostics import log_generation_failure
from gen_automation.gpu_worker.models import (
    BinaryComfyOutput,
    ComfyOutput,
    GenerateEnvelope,
    GenerateFailureResponse,
    GeneratePayload,
    GenerateResponse,
    GenerateWorkerResponse,
    JsonObject,
    SignedGenerateEnvelope,
    UploadedOutput,
    UploadGrant,
    WorkerSettings,
    validate_approved_workflow,
    validate_upload_url,
)
from gen_automation.gpu_worker.runtime import (
    ComfyExecutor,
    HttpxMultipartUploader,
    HttpxPayloadDownloader,
    MultipartUploader,
    PayloadDownloader,
    WorkerPayloadDownloadError,
)
from gen_automation.gpu_worker.security import AuthorizationError, verify_authorization
from gen_automation.gpu_worker.style import staged_style, verify_style_graph

MAX_JSON_DEPTH = 64
MAX_JSON_ITEMS = 50_000
_OUTPUTS_ADAPTER = TypeAdapter(list[ComfyOutput])
_ENVELOPE_ADAPTER: TypeAdapter[SignedGenerateEnvelope] = TypeAdapter(SignedGenerateEnvelope)
_OUTPUT_BRANCH_PATTERN = re.compile(r"^output-(\d{2})-")
_EXPECTED_FORMATS = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/webp": "WEBP",
}


class WorkerRequestError(Exception):
    pass


class WorkerOutputError(Exception):
    pass


class WorkerNotReadyError(Exception):
    pass


@dataclass
class _AttemptProgress:
    expires_at: int
    signature: str
    uploaded: list[UploadedOutput] = field(default_factory=list)
    total_output_bytes: int = 0
    cache_reset_attempted: bool = False
    response: GenerateWorkerResponse | None = None


async def _upload_and_record(
    uploader: MultipartUploader,
    grant: UploadGrant,
    content: bytes,
    media_type: str,
    attempt_id: str,
    progress: _AttemptProgress,
) -> None:
    try:
        await uploader.upload(grant=grant, content=content, media_type=media_type)
    except Exception as error:
        log_generation_failure(
            phase="upload",
            attempt_id=attempt_id,
            output_index=grant.output_index,
            uploaded_count=len(progress.uploaded),
            error=error,
        )
        raise HTTPException(status_code=502, detail="upload failed") from None
    progress.total_output_bytes += len(content)
    progress.uploaded.append(
        UploadedOutput(
            asset_id=grant.asset_id,
            upload_attempt_id=grant.upload_attempt_id,
            output_index=grant.output_index,
        )
    )


async def _overlap_one(
    upload: Coroutine[Any, Any, None],
    start_next: Callable[[], asyncio.Future[object]],
) -> asyncio.Future[object] | None:
    """Complete one ordered upload and return at most one speculative render."""

    async def pair() -> asyncio.Future[object] | None:
        transfer = asyncio.create_task(upload)
        await asyncio.sleep(0)
        if transfer.done():
            transfer.result()
            return None
        try:
            render = start_next()
        except Exception:
            await transfer
            raise
        await asyncio.gather(transfer, render, return_exceptions=True)
        transfer.result()  # Discard the speculative render if the preceding upload failed.
        return render  # Render failures go through the normal execute error handler.

    pair_task = asyncio.create_task(pair())
    try:
        return await asyncio.shield(pair_task)
    except asyncio.CancelledError:
        # Keep the attempt lock until both the GPU and any acknowledged upload settle.
        await asyncio.gather(pair_task, return_exceptions=True)
        raise


def _progressive_workflows(
    workflow: JsonObject,
    *,
    expected_count: int,
) -> list[tuple[int | None, JsonObject]]:
    """Split controller-rendered multi-prompt graphs into ordered image graphs.

    Shared loader nodes remain in each graph and are cached by ComfyUI. A legacy
    batched graph without the deterministic ``output-NN-`` branches keeps its
    original all-at-once execution behavior.
    """

    if expected_count <= 1:
        return [(None, workflow)]

    shared: JsonObject = {}
    branches: dict[int, JsonObject] = {}
    saw_prefixed_node = False
    for node_id, node in workflow.items():
        match = _OUTPUT_BRANCH_PATTERN.match(node_id)
        if match is None:
            if node_id.startswith("output-"):
                raise WorkerRequestError("invalid request")
            shared[node_id] = node
            continue
        saw_prefixed_node = True
        output_index = int(match.group(1))
        branches.setdefault(output_index, {})[node_id] = node

    if not saw_prefixed_node:
        return [(None, workflow)]
    if set(branches) != set(range(expected_count)):
        raise WorkerRequestError("invalid request")
    return [
        (output_index, {**shared, **branches[output_index]})
        for output_index in range(expected_count)
    ]


def _execute_if_ready(executor: ComfyExecutor, workflow: JsonObject) -> object:
    if not executor.is_ready():
        raise WorkerNotReadyError
    return executor.execute(workflow)


def _validate_json(
    value: object,
    *,
    depth: int = 0,
    counter: list[int] | None = None,
) -> object:
    if counter is None:
        counter = [0]
    counter[0] += 1
    if counter[0] > MAX_JSON_ITEMS:
        raise WorkerRequestError("invalid request")
    if depth > MAX_JSON_DEPTH:
        raise WorkerRequestError("invalid request")
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise WorkerRequestError("invalid request")
        return value
    if isinstance(value, list):
        return [_validate_json(item, depth=depth + 1, counter=counter) for item in value]
    if isinstance(value, dict):
        result: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise WorkerRequestError("invalid request")
            result[key] = _validate_json(item, depth=depth + 1, counter=counter)
        return result
    raise WorkerRequestError("invalid request")


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise WorkerRequestError("invalid request")
        result[key] = value
    return result


async def _read_bounded_body(request: Request, max_body_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError:
            raise WorkerRequestError("invalid request") from None
        if declared_length < 0:
            raise WorkerRequestError("invalid request")
        if declared_length > max_body_bytes:
            raise HTTPException(status_code=413, detail="request body too large")

    parts: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_body_bytes:
            raise HTTPException(status_code=413, detail="request body too large")
        parts.append(chunk)
    return b"".join(parts)


def _parse_envelope(body: bytes) -> SignedGenerateEnvelope:
    try:
        raw: Any = json.loads(body, object_pairs_hook=_unique_json_object)
        validated = _validate_json(raw)
        if not isinstance(validated, dict):
            raise WorkerRequestError("invalid request")
        return _ENVELOPE_ADAPTER.validate_python(validated, strict=True)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError, ValidationError):
        raise WorkerRequestError("invalid request") from None


def _parse_generate_payload(body: bytes) -> GeneratePayload:
    try:
        raw: Any = json.loads(body, object_pairs_hook=_unique_json_object)
        validated = _validate_json(raw)
        if not isinstance(validated, dict):
            raise WorkerRequestError("invalid request")
        return GeneratePayload.model_validate(validated, strict=True)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError, ValidationError):
        raise WorkerRequestError("invalid request") from None


async def _resolve_generate_payload(
    envelope: SignedGenerateEnvelope,
    *,
    settings: WorkerSettings,
    downloader: PayloadDownloader,
) -> GeneratePayload:
    if isinstance(envelope, GenerateEnvelope):
        return envelope.payload
    reference = envelope.payload
    try:
        validate_upload_url(reference.url, settings.upload_origin)
    except ValueError:
        raise WorkerRequestError("invalid request") from None
    try:
        body = await downloader.download(
            url=reference.url,
            expected_bytes=reference.byte_size,
        )
    except WorkerPayloadDownloadError:
        raise
    if len(body) != reference.byte_size or not hmac.compare_digest(
        hashlib.sha256(body).hexdigest(), reference.sha256
    ):
        raise WorkerRequestError("invalid request")
    payload = _parse_generate_payload(body)
    if payload.job_id != reference.job_id or payload.attempt_id != reference.attempt_id:
        raise WorkerRequestError("invalid request")
    return payload


def _decode_and_verify_outputs(
    raw_outputs: object,
    *,
    expected_count: int,
    max_output_bytes: int,
    max_total_output_bytes: int,
    max_image_dimension: int,
    max_image_pixels: int,
) -> list[tuple[ComfyOutput | BinaryComfyOutput, bytes, bool]]:
    outputs: list[BinaryComfyOutput] | list[ComfyOutput]
    if isinstance(raw_outputs, list) and all(
        isinstance(output, BinaryComfyOutput) for output in raw_outputs
    ):
        outputs = raw_outputs
    else:
        try:
            outputs = _OUTPUTS_ADAPTER.validate_python(raw_outputs, strict=True)
        except ValidationError:
            raise WorkerOutputError("generation output invalid") from None

    if len(outputs) != expected_count:
        raise WorkerOutputError("generation output invalid")
    indices = [output.output_index for output in outputs]
    if len(indices) != len(set(indices)) or set(indices) != set(range(expected_count)):
        raise WorkerOutputError("generation output invalid")

    decoded: list[tuple[ComfyOutput | BinaryComfyOutput, bytes, bool]] = []
    total_bytes = 0
    for output in outputs:
        if isinstance(output, BinaryComfyOutput):
            content = output.content
        else:
            maximum_encoded = ((max_output_bytes + 2) // 3) * 4
            if len(output.data_base64) > maximum_encoded:
                raise WorkerOutputError("generation output invalid")
            try:
                content = base64.b64decode(output.data_base64, validate=True)
            except (binascii.Error, ValueError):
                raise WorkerOutputError("generation output invalid") from None
        if not content or len(content) > max_output_bytes:
            raise WorkerOutputError("generation output invalid")
        total_bytes += len(content)
        if total_bytes > max_total_output_bytes:
            raise WorkerOutputError("generation output invalid")

        try:
            with Image.open(io.BytesIO(content)) as image:
                if (
                    image.format != _EXPECTED_FORMATS[output.media_type]
                    or image.width > max_image_dimension
                    or image.height > max_image_dimension
                    or image.width * image.height > max_image_pixels
                    or image.width < 1
                    or image.height < 1
                    or getattr(image, "n_frames", 1) != 1
                ):
                    raise WorkerOutputError("generation output invalid")
                image.load()
                if image.mode == "RGB":
                    exact_zero = image.getbbox() is None
                else:
                    with image.convert("RGB") as rgb_image:
                        exact_zero = rgb_image.getbbox() is None
        except WorkerOutputError:
            raise
        except (
            Image.DecompressionBombError,
            UnidentifiedImageError,
            OSError,
            ValueError,
            SyntaxError,
        ):
            raise WorkerOutputError("generation output invalid") from None
        decoded.append((output, content, exact_zero))
    return decoded


def create_worker_app(
    *,
    settings: WorkerSettings,
    executor: ComfyExecutor,
    uploader: MultipartUploader | None = None,
    payload_downloader: PayloadDownloader | None = None,
    style_directory: Path | None = None,
    worker_restart_event: asyncio.Event | None = None,
    worker_recycle_event: asyncio.Event | None = None,
    now: Callable[[], float] = time.time,
) -> FastAPI:
    if settings is None or executor is None:
        raise RuntimeError("worker settings and executor are required")

    owned_client: httpx2.AsyncClient | None = None
    execution_lock = asyncio.Lock()
    execution_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gpu-work")
    readiness_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gpu-ready")
    replay_cache: OrderedDict[str, _AttemptProgress] = OrderedDict()
    recovery_event = worker_recycle_event or worker_restart_event
    resolved_uploader = uploader
    resolved_payload_downloader = payload_downloader
    if resolved_uploader is None:
        owned_client = httpx2.AsyncClient(
            follow_redirects=False,
            trust_env=False,
        )
        resolved_uploader = HttpxMultipartUploader(
            client=owned_client,
            timeout_seconds=settings.upload_timeout_seconds,
        )
    if resolved_payload_downloader is None:
        if owned_client is None:
            owned_client = httpx2.AsyncClient(
                follow_redirects=False,
                trust_env=False,
            )
        resolved_payload_downloader = HttpxPayloadDownloader(
            client=owned_client,
            timeout_seconds=settings.upload_timeout_seconds,
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):  # type: ignore[no-untyped-def]
        try:
            yield
        finally:
            await asyncio.to_thread(
                execution_pool.shutdown,
                wait=True,
                cancel_futures=True,
            )
            await asyncio.to_thread(
                readiness_pool.shutdown,
                wait=True,
                cancel_futures=True,
            )
            if owned_client is not None:
                await owned_client.aclose()

    app = FastAPI(
        title="Generation GPU Worker",
        version="1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": "v1"}

    @app.get("/ready")
    async def ready() -> JSONResponse:
        try:
            loop = asyncio.get_running_loop()
            is_ready = await asyncio.wait_for(
                loop.run_in_executor(readiness_pool, executor.is_ready),
                timeout=settings.readiness_timeout_seconds,
            )
        except Exception:
            is_ready = False
        status_code = 200 if is_ready else 503
        status = "ready" if is_ready else "not_ready"
        return JSONResponse(status_code=status_code, content={"status": status, "version": "v1"})

    @app.post("/jobs/generate", response_model=GenerateWorkerResponse)
    async def generate(request: Request) -> GenerateWorkerResponse:
        if recovery_event is not None and recovery_event.is_set():
            raise HTTPException(status_code=503, detail="worker recovery in progress")
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise HTTPException(status_code=415, detail="application/json required")

        try:
            body = await _read_bounded_body(request, settings.max_body_bytes)
            envelope = _parse_envelope(body)
        except WorkerRequestError:
            raise HTTPException(status_code=400, detail="invalid request") from None

        try:
            verify_authorization(envelope, settings, now=now)
        except AuthorizationError:
            raise HTTPException(status_code=401, detail="invalid authorization") from None

        try:
            payload = await _resolve_generate_payload(
                envelope,
                settings=settings,
                downloader=resolved_payload_downloader,
            )
        except WorkerPayloadDownloadError:
            raise HTTPException(status_code=502, detail="request payload unavailable") from None
        except WorkerRequestError:
            raise HTTPException(status_code=400, detail="invalid request") from None

        if (
            not hmac.compare_digest(
                payload.artifact_manifest_sha256,
                settings.artifact_manifest_sha256,
            )
            or not hmac.compare_digest(
                payload.runtime_admission_id,
                settings.runtime_admission_id,
            )
            or not hmac.compare_digest(
                payload.runtime_worker_instance_id,
                settings.runtime_worker_instance_id,
            )
        ):
            raise HTTPException(status_code=400, detail="invalid request")
        if len(payload.uploads) > settings.max_outputs:
            raise HTTPException(status_code=400, detail="invalid request")
        try:
            for grant in payload.uploads:
                validate_upload_url(grant.url, settings.upload_origin)
            validate_approved_workflow(
                payload.workflow,
                settings.approved_workflow_node_classes,
            )
            require_comfy_workflow_deliverability(payload.workflow)
            progressive_workflows = _progressive_workflows(
                payload.workflow,
                expected_count=len(payload.uploads),
            )
            for _output_index, workflow in progressive_workflows:
                verify_style_graph(
                    workflow, payload.style_reference, enabled=style_directory is not None
                )
                validate_approved_workflow(
                    workflow,
                    settings.approved_workflow_node_classes,
                )
                require_comfy_workflow_deliverability(workflow)
        except (ValueError, WorkerRequestError):
            raise HTTPException(status_code=400, detail="invalid request") from None

        # One worker owns one GPU execution lane. Serializing here also makes the
        # bounded replay cache race-free. Retain acknowledged uploads even if a
        # later branch fails, so an identical retry can resume progressive work.
        # Only response metadata is cached, never generated image bytes.
        async with execution_lock, AsyncExitStack() as resources:
            current_time = int(now())
            expired = [
                attempt_id
                for attempt_id, progress in replay_cache.items()
                if progress.expires_at < current_time
            ]
            for attempt_id in expired:
                replay_cache.pop(attempt_id, None)

            progress = replay_cache.get(payload.attempt_id)
            if progress is not None:
                if progress.signature != envelope.signature:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "request conflicts with completed attempt"
                            if progress.response is not None
                            else "request conflicts with existing attempt"
                        ),
                    )
                replay_cache.move_to_end(payload.attempt_id)
                if progress.response is not None:
                    return progress.response
            else:
                while len(replay_cache) >= settings.max_replay_entries:
                    replay_cache.popitem(last=False)
                progress = _AttemptProgress(
                    expires_at=envelope.expires_at + settings.clock_skew_seconds,
                    signature=envelope.signature,
                )
                replay_cache[payload.attempt_id] = progress

            loop = asyncio.get_running_loop()
            if payload.style_reference is not None:
                await resources.enter_async_context(
                    staged_style(
                        payload.style_reference,
                        style_directory,
                        resolved_payload_downloader,
                        settings.upload_origin,
                    )
                )
            grants_by_index = {grant.output_index: grant for grant in payload.uploads}
            uploaded_indices = {output.output_index for output in progress.uploaded}
            remaining = deque(progressive_workflows)
            prefetched: asyncio.Future[object] | None = None
            while remaining:
                branch_output_index, workflow = remaining.popleft()
                if branch_output_index is not None and branch_output_index in uploaded_indices:
                    continue
                try:
                    if prefetched is None:
                        raw_outputs = await loop.run_in_executor(
                            execution_pool,
                            _execute_if_ready,
                            executor,
                            workflow,
                        )
                    else:
                        ready, prefetched = prefetched, None
                        raw_outputs = await ready
                except WorkerNotReadyError:
                    raise HTTPException(status_code=503, detail="worker not ready") from None
                except Exception as error:
                    log_generation_failure(
                        phase="execute",
                        attempt_id=payload.attempt_id,
                        output_index=branch_output_index,
                        uploaded_count=len(progress.uploaded),
                        error=error,
                    )
                    raise HTTPException(status_code=502, detail="generation failed") from None

                expected_branch_count = len(payload.uploads) if branch_output_index is None else 1
                try:
                    outputs = await loop.run_in_executor(
                        execution_pool,
                        partial(
                            _decode_and_verify_outputs,
                            raw_outputs,
                            expected_count=expected_branch_count,
                            max_output_bytes=settings.max_output_bytes,
                            max_total_output_bytes=(
                                settings.max_total_output_bytes
                                if branch_output_index is None
                                else settings.max_total_output_bytes - progress.total_output_bytes
                            ),
                            max_image_dimension=settings.max_image_dimension,
                            max_image_pixels=settings.max_image_pixels,
                        ),
                    )
                except WorkerOutputError:
                    log_generation_failure(
                        phase="validate_output",
                        attempt_id=payload.attempt_id,
                        output_index=branch_output_index,
                        uploaded_count=len(progress.uploaded),
                    )
                    raise HTTPException(
                        status_code=502,
                        detail="generation output invalid",
                    ) from None

                for output, content, exact_zero in sorted(
                    outputs,
                    key=lambda item: item[0].output_index,
                ):
                    output_index = (
                        output.output_index if branch_output_index is None else branch_output_index
                    )
                    if output_index in uploaded_indices:
                        continue
                    grant = grants_by_index[output_index]
                    if (
                        output.media_type != grant.content_type
                        or progress.total_output_bytes + len(content)
                        > settings.max_total_output_bytes
                    ):
                        log_generation_failure(
                            phase="validate_output",
                            attempt_id=payload.attempt_id,
                            output_index=output_index,
                            uploaded_count=len(progress.uploaded),
                        )
                        raise HTTPException(
                            status_code=502,
                            detail="generation output invalid",
                        )
                    if exact_zero:
                        # Do not publish a blank as a master. Reset at most once per signed
                        # attempt and rerender the same frozen workflow, including its seed.
                        # On legacy batched re-execution the prefix is never uploaded twice.
                        if not progress.cache_reset_attempted:
                            progress.cache_reset_attempted = True
                            try:
                                await loop.run_in_executor(
                                    execution_pool, executor.reset_model_and_node_cache, workflow
                                )
                            except Exception:
                                reset_ok = False
                            else:
                                reset_ok = True
                            # Do not log prompts, seeds, media, or exception messages.
                            try:
                                print(
                                    f"Exact-zero output: output_index={output_index} "
                                    f"cache_reset_ok={reset_ok}",
                                    file=sys.stderr,
                                    flush=True,
                                )
                            except OSError:
                                pass
                            if reset_ok:
                                remaining.appendleft((branch_output_index, workflow))
                                break
                        failure = GenerateFailureResponse(
                            job_id=payload.job_id,
                            attempt_id=payload.attempt_id,
                            failed_output_index=output_index,
                            outputs=list(progress.uploaded),
                        )
                        progress.response = failure
                        return failure
                    transfer = _upload_and_record(
                        resolved_uploader,
                        grant,
                        content,
                        output.media_type,
                        payload.attempt_id,
                        progress,
                    )
                    if (
                        branch_output_index is not None
                        and remaining
                        and remaining[0][0] not in uploaded_indices
                    ):
                        prefetched = await _overlap_one(
                            transfer,
                            partial(
                                loop.run_in_executor,
                                execution_pool,
                                _execute_if_ready,
                                executor,
                                remaining[0][1],
                            ),
                        )
                    else:
                        await transfer
                    uploaded_indices.add(output_index)

            response = GenerateResponse(
                job_id=payload.job_id,
                attempt_id=payload.attempt_id,
                outputs=progress.uploaded,
            )
            progress.response = response
            return response

    return app
