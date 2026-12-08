"""Expose only cv2 and av to the application venv. Keep its CUDA/Python/NumPy stack."""

import json
import shutil
import sys
import sysconfig
from pathlib import Path

PREFIX = Path("/opt/worker-media")


def bind() -> None:
    venv = Path(sys.prefix)
    if venv not in (Path("/opt/i2v-venv"), Path("/opt/worker-venv")):
        raise RuntimeError("expected the worker virtual environment")
    packages = Path(sysconfig.get_path("purelib"))
    native = PREFIX / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}"
    native /= "site-packages"
    for pattern in (
        "av-*.dist-info",
        "opencv_python-*.dist-info",
        "opencv_python_headless-*.dist-info",
    ):
        (source,) = native.glob(pattern)
        (packages / source.name).symlink_to(source)
    # OpenCV's Linux bootstrap prepends its entire environment to child-process
    # LD_LIBRARY_PATH. Preserve its real native loader, but scope that side effect
    # to the import so CUDA driver and encoder lookup remain owned by the worker.
    for package in ("av", "cv2"):
        destination = packages / package
        destination.mkdir()
        shutil.copyfile(Path(__file__).with_name("native_loader.py"), destination / "__init__.py")
    for binary in ("ffmpeg", "ffprobe"):
        (venv / "bin" / binary).symlink_to(PREFIX / "bin" / binary)
    (record,) = (PREFIX / "conda-meta").glob("py-opencv-*.json")
    if json.loads(record.read_bytes())["sha256"] != (
        "a72c1fac7078050d2fc7d269169a299faa5064dd7746c71732434c435240ded8"
    ):
        raise ValueError("face stabilizer OpenCV identity mismatch")


if __name__ == "__main__":
    bind()
