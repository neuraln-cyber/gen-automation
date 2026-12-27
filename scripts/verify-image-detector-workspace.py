"""Model-free CPU smoke in the built image. Never exercise inconsistent CUDA settings."""

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx2


def verify_comfy_nodes(env: dict[str, str], root: Path) -> None:
    """Boot the exact worker command on CPU, offline, with no models or prompts."""
    from gen_automation.gpu_worker.main import _ComfyLaunchSettings, build_comfy_command
    from gen_automation.gpu_worker.models import DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES

    for folder in ("input", "output", "temp", "user"):
        (root / folder).mkdir()
    settings = _ComfyLaunchSettings(
        comfy_base_url="http://127.0.0.1:8188",
        comfy_python=Path(sys.executable),
        comfy_main=Path("/opt/comfyui/main.py"),
        comfy_runtime_root=root,
        checkpoint_root=Path("/opt/comfyui/models/checkpoints"),
        worker_log_level="warning",
        fp32_vae=True,
        snapref=True,
    )
    command = (*build_comfy_command(settings), "--cpu")
    with subprocess.Popen(command, cwd=settings.comfy_main.parent, env=env) as server:  # noqa: S603
        try:
            deadline = time.monotonic() + 120
            with httpx2.Client(
                base_url=settings.comfy_base_url, trust_env=False, timeout=15
            ) as api:
                while time.monotonic() < deadline:
                    if server.poll() is not None:
                        raise RuntimeError(f"ComfyUI exited early ({server.returncode})")
                    try:
                        response = api.get("/object_info")
                    except httpx2.ConnectError:
                        time.sleep(0.5)
                        continue
                    response.raise_for_status()
                    # The bundled templates use SaveImage. Websocket output is
                    # a legacy transport, not a node shipped in these templates.
                    required = DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES - {"SaveImageWebsocket"}
                    missing = required.difference(response.json())
                    if missing:
                        raise RuntimeError(f"Missing image nodes: {sorted(missing)}")
                    print(f"Verified {len(required)} offline image workflow nodes")
                    return
                raise TimeoutError("ComfyUI did not become ready")
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()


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
        verify_comfy_nodes(env, Path(tmp))


if __name__ == "__main__":
    main()
