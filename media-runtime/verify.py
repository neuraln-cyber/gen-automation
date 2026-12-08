"""CPU-only native library and codec contract; no device, input asset or clip."""

import ctypes
import os
import shutil
import ssl
import subprocess
import sys
from pathlib import Path


def verify() -> None:
    previous = os.environ.get("LD_LIBRARY_PATH")
    # Load TLS before either media binding, just as a long-lived API worker does.
    context = ssl.create_default_context()
    assert ssl.OPENSSL_VERSION.split()[:2] == ["OpenSSL", "3.6.5"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert ssl.get_default_verify_paths().cafile == "/etc/ssl/certs/ca-certificates.crt"
    assert context.cert_store_stats()["x509_ca"] > 0
    if sys.argv[1:] == ["torch-first"]:
        import torch
        import torchvision
        from PIL import features

        assert torchvision.__version__ and features.check_codec("jpg")

    import av
    import cv2
    import numpy
    import torch

    prefix = Path("/opt/worker-media")
    assert previous == os.environ.get("LD_LIBRARY_PATH")
    assert all(Path(m.__file__).resolve().is_relative_to(prefix) for m in (av, cv2))
    assert all(not Path(m.__file__).resolve().is_relative_to(prefix) for m in (numpy, torch))
    assert av.__version__ == "18.1.0" and cv2.__version__ == "5.1.0"
    assert cv2.videoio_registry.hasBackend(cv2.CAP_FFMPEG)
    assert av.Codec("libx264", "w").is_encoder and av.Codec("aac", "w").is_encoder
    assert av.library_versions["libavcodec"][0] == 63
    mapped = {
        Path(line.split()[-1]).resolve()
        for line in Path("/proc/self/maps").read_text().splitlines()
        if "/" in line and line.split()[-1].startswith("/")
    }
    libs = [p for p in mapped if p.name.startswith("libavutil.so.")]
    for soname in ("libssl.so.3", "libcrypto.so.3"):
        assert {p for p in mapped if p.name == soname} == {(prefix / "lib" / soname).resolve()}
    native_abis = ["libjpeg.so.8"]
    if sys.version_info[:2] == (3, 11):
        native_abis.extend(("libgcc_s.so.1", "libstdc++.so.6"))
    for soname in native_abis:
        assert {p for p in mapped if p.name.startswith(soname)} == {
            (prefix / "lib" / soname).resolve()
        }
    # Ask the process-wide loader; opening a new private handle by path
    # would not catch Comfy or Pillow selecting a conflicting base JPEG.
    assert ctypes.CDLL(None).jpeg12_write_raw_data
    assert len(libs) == 1 and libs[0].is_relative_to(prefix)
    native = ctypes.CDLL(str(libs[0])).av_version_info
    native.restype = ctypes.c_char_p
    assert native() in (b"9.1", b"9.1.0")
    for tool in ("ffmpeg", "ffprobe"):
        binary = prefix / "bin" / tool
        assert Path(shutil.which(tool) or "").resolve() == binary.resolve()
        # Both path and argument are fixed build inputs, never job parameters.
        result = subprocess.check_output([binary, "-version"], text=True).splitlines()[0]  # noqa: S603
        assert result.split()[:2] == [tool, "version"] and result.split()[2] in ("9.1", "9.1.0")


if __name__ == "__main__":
    verify()
