import re
import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MEDIA = ROOT / "media-runtime"


@pytest.mark.parametrize(
    ("abi", "dockerfile", "pip_lock"),
    [
        (311, "Dockerfile.i2v-worker", "requirements-i2v-worker.lock"),
        (312, "Dockerfile.worker", "requirements-comfy.lock"),
    ],
)
def test_workers_ship_one_media_stack_with_pinned_python_abi(abi, dockerfile, pip_lock):
    packages = runpy.run_path(str(MEDIA / "build.py"))["pins"](MEDIA / f"linux-cp{abi}.explicit")
    assert len(packages) == 197
    assert packages["ffmpeg-9.1.0-gpl_h6aad29e_901.conda"] == (
        "bb14c5a43e5cc988a7a8e616892d59eba364140067e96b85c9d96acb1fca2c66"
    )
    assert packages["py-opencv-5.1.0-headless_h413394a_1.conda"] == (
        "a72c1fac7078050d2fc7d269169a299faa5064dd7746c71732434c435240ded8"
    )
    assert sum(name.startswith(f"av-18.1.0-py{abi}") for name in packages) == 1
    assert sum(name.startswith("ffmpeg-") for name in packages) == 1
    assert not any(name.startswith(("cuda-", "pytorch-", "cudnn-", "torch-")) for name in packages)
    assert not re.search(
        r"^(?:av|opencv-python(?:-headless)?)==", (ROOT / pip_lock).read_text(), re.M
    )
    docker = (ROOT / dockerfile).read_text()
    assert f"COPY media-runtime/linux-cp{abi}.explicit" in docker
    assert "COPY --from=verified-media /opt/worker-media /opt/worker-media" in docker
    assert "tools/verify.py torch-first" in docker
    assert "/opt/worker-media/bin:" not in docker and "/opt/worker-media/lib:" not in docker
    assert packages["openssl-3.6.5-h781a0a9_0.conda"] == (
        "9c1533f1cf784f0e250919c0c9762d0b0e6bc727a79290ffb7cea1ceca1d038c"
    )
    assert [
        line.split("=", 1)[1].split()[0]
        for line in docker.splitlines()
        if line.startswith("ENV LD_PRELOAD=")
    ] == ["/opt/worker-media/lib/libcrypto.so.3:/opt/worker-media/lib/libssl.so.3"]
    assert "SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt" in docker


@pytest.mark.parametrize(
    "line",
    [
        "https://example.com/a.conda#" + "a" * 64,
        "https://conda.anaconda.org/conda-forge/linux-64/a.conda",
        "https://conda.anaconda.org/conda-forge/linux-64/..%2fa.conda#" + "a" * 64,
        ("https://conda.anaconda.org/conda-forge/linux-64/a.conda#" + "a" * 64 + "\n") * 2,
    ],
)
def test_explicit_lock_rejects_bad_origin_hash_or_duplicate(tmp_path, line):
    lock = tmp_path / "lock"
    lock.write_text("@EXPLICIT\n" + line)
    with pytest.raises(ValueError):
        runpy.run_path(str(MEDIA / "build.py"))["pins"](lock)
