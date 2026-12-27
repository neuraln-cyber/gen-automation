"""Private, request-scoped SnapRef input. Never pass a signed URL to Comfy."""

import asyncio
import hashlib
import io
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import HTTPException
from PIL import Image, ImageOps

from gen_automation.gpu_worker.models import (
    JsonObject,
    StyleReference,
    validate_upload_url,
)
from gen_automation.gpu_worker.runtime import PayloadDownloader, WorkerPayloadDownloadError


def verify_style_graph(
    workflow: JsonObject,
    reference: StyleReference | None,
    *,
    enabled: bool,
) -> None:
    loaders = [
        n for n in workflow.values() if isinstance(n, dict) and n.get("class_type") == "LoadImage"
    ]
    adapters = [
        n
        for n in workflow.values()
        if isinstance(n, dict) and n.get("class_type") == "SnapRefMossAdvanced"
    ]
    if not enabled:
        if loaders or adapters or reference is not None:
            raise ValueError("unexpected style reference")
        return
    if not reference or len(loaders) != 1 or len(adapters) != 1:
        raise ValueError("missing style reference")
    if workflow.get("12") != loaders[0] or loaders[0].get("inputs") != {
        "image": f"style-{reference.sha256}.png"
    }:
        raise ValueError("invalid style input")
    values = adapters[0].get("inputs")
    if (
        not isinstance(values, dict)
        or values.get("mode") != "Style"
        or values.get("background") != "keep"
        or values.get("image_1") != ["12", 0]
        or values.get("adapter") != "loras/snapref_moss_v4_fp8.safetensors"
    ):
        raise ValueError("invalid style adapter")


def _sanitize(body: bytes, reference: StyleReference) -> bytes:
    if len(body) != reference.byte_size or hashlib.sha256(body).hexdigest() != reference.sha256:
        raise ValueError("invalid master")
    with Image.open(io.BytesIO(body), formats=["PNG", "JPEG", "WEBP"]) as image:
        if image.width * image.height > 12_000_000 or getattr(image, "n_frames", 1) != 1:
            raise ValueError("invalid master")
        rgb = ImageOps.exif_transpose(image).convert("RGB")
        rgb.info.clear()
        rgb.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        rgb.save(output, format="PNG")
        return output.getvalue()


@asynccontextmanager
async def staged_style(
    reference: StyleReference | None,
    directory: Path | None,
    downloader: PayloadDownloader,
    origin: tuple[str, int],
) -> AsyncIterator[None]:
    if reference is None:
        yield
        return
    if directory is None:
        raise HTTPException(400, "invalid reference")
    path = directory / f"style-{reference.sha256}.png"
    owned = False
    try:
        try:
            validate_upload_url(reference.url, origin)
            body = await downloader.download(url=reference.url, expected_bytes=reference.byte_size)
            data = await asyncio.to_thread(_sanitize, body, reference)
            with path.open("xb") as target:
                owned = True
                target.write(data)
        except (WorkerPayloadDownloadError, ValueError, OSError, Image.DecompressionBombError):
            raise HTTPException(502, "style master unavailable") from None
        yield
    finally:
        if owned:
            path.unlink(missing_ok=True)
