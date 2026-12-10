"""Model-free CPU smoke in the built image. Never exercise inconsistent CUDA settings."""

import os
import subprocess
import sys
import tempfile


def main() -> None:
    if sys.argv[1:] == ["--child"]:
        # Check before either torch or Ultralytics is imported. The second check
        # exercises the real pinned detector constructor, not a local mock.
        assert os.environ["CUBLAS_WORKSPACE_CONFIG"] == ":4096:8"
        from ultralytics import YOLO

        YOLO("yolo11n.yaml", task="detect", verbose=False)
        assert os.environ["CUBLAS_WORKSPACE_CONFIG"] == ":4096:8"
        return

    from gen_automation.gpu_worker.main import build_comfy_environment

    env = build_comfy_environment(os.environ)
    with tempfile.TemporaryDirectory() as tmp:
        env.update(CUDA_VISIBLE_DEVICES="", YOLO_CONFIG_DIR=tmp)
        subprocess.run([sys.executable, __file__, "--child"], env=env, check=True)  # noqa: S603


if __name__ == "__main__":
    main()
