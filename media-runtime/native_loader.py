"""Load av or cv2 at its real ELF location without adding the whole media prefix."""

import importlib.util
import os
import sys
from pathlib import Path


def _load():
    if __name__ not in {"av", "cv2"}:
        raise ImportError("unexpected native media package")
    location = (
        Path("/opt/worker-media/lib")
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
        / __name__
        / "__init__.py"
    )
    spec = importlib.util.spec_from_file_location(__name__, location)
    if spec is None or spec.loader is None:
        raise ImportError("verified native media distribution not found")
    module = importlib.util.module_from_spec(spec)
    sys.modules[__name__] = module
    previous = os.environ.get("LD_LIBRARY_PATH")
    try:
        spec.loader.exec_module(module)
    finally:
        if previous is None:
            os.environ.pop("LD_LIBRARY_PATH", None)
        else:
            os.environ["LD_LIBRARY_PATH"] = previous


_load()
