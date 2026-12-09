"""Pass only the worker's fixed native media ABI to its restricted ComfyUI process."""

from collections.abc import Mapping

_TLS = "/opt/worker-media/lib/libcrypto.so.3:/opt/worker-media/lib/libssl.so.3"
_JPEG = ":/opt/worker-media/lib/libjpeg.so.8"
IMAGE_MEDIA_PRELOAD = _TLS + _JPEG
I2V_MEDIA_PRELOAD = (
    _TLS + ":/opt/worker-media/lib/libgcc_s.so.1:/opt/worker-media/lib/libstdc++.so.6" + _JPEG
)


def comfy_media_environment(source: Mapping[str, str], *, video: bool = False) -> dict[str, str]:
    # Never make LD_PRELOAD generally inheritable or forward it to the queue SDK.
    fixed = I2V_MEDIA_PRELOAD if video else IMAGE_MEDIA_PRELOAD
    if source.get("LD_PRELOAD") == fixed:
        return {"LD_PRELOAD": fixed}
    return {}
