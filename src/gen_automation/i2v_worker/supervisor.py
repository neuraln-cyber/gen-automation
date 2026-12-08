from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import stat
import subprocess
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import cast

from gen_automation.domain.worker_media import comfy_media_environment
from gen_automation.i2v_worker.artifacts import S3ModelBootstrapper
from gen_automation.i2v_worker.comfy import ComfyClient
from gen_automation.i2v_worker.face_stabilizer import (
    FaceDetector,
    FaceStabilizationError,
    preflight_face_stabilizer,
)
from gen_automation.i2v_worker.rtx_preflight import verify_rtx_runtime
from gen_automation.i2v_worker.settings import (
    H3_COMFY_MEMORY_ARGS,
    H3_CUSTOM_NODES,
    H3_LOKKEN_CUSTOM_NODES,
    I2V_CUSTOM_NODES,
    I2VWorkerSettings,
)

_LOGGER = logging.getLogger(__name__)


class WorkerStartupError(Exception):
    pass


def _kill_process_group(pid: int, sig: int) -> None:
    killpg = cast(Callable[[int, int], None], os.__dict__["killpg"])
    killpg(pid, sig)


class WorkerSupervisor:
    def __init__(self, settings: I2VWorkerSettings) -> None:
        self.settings = settings
        self.comfy: subprocess.Popen[bytes] | None = None
        self.queue_worker: subprocess.Popen[bytes] | None = None
        self.comfy_client: ComfyClient | None = None
        self.face_detector: FaceDetector | None = None
        self.ready = False
        self.failed = False
        self.stage = "pending"
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._recovering = False
        self._recovery_lock = asyncio.Lock()

    async def start(self) -> None:
        if self._task is not None:
            raise WorkerStartupError("worker supervisor already started")
        self._task = asyncio.create_task(self._run(), name="i2v-worker-bootstrap")

    async def stop(self) -> None:
        self._stopping = True
        self.ready = False
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        for process in (self.queue_worker, self.comfy):
            if process is not None:
                await asyncio.to_thread(_stop_process, process)
        if self.comfy_client is not None:
            await self.comfy_client.close()
        self.face_detector = None

    async def _run(self) -> None:
        try:
            async with asyncio.timeout(self.settings.startup_timeout_seconds):
                await self._bootstrap()
            self.ready = True
            self._set_stage("ready")
            while not self._stopping:
                # Recovery deliberately replaces only ComfyUI. Keep the queue
                # consumer alive to receive the failed request's HTTP response.
                if self.failed:
                    return
                if self._recovering:
                    await asyncio.sleep(1)
                    continue
                if self.comfy is None or self.comfy.poll() is not None:
                    raise WorkerStartupError("worker child process exited")
                if not self.queue_ready:
                    self._set_stage("queue_consumer_exited")
                    raise WorkerStartupError("queue consumer exited")
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # This is the background-task boundary. An unhandled exception otherwise
            # leaves /health green and /ready false forever, hiding the dead task.
            # Never log exception text/tracebacks: bootstrap errors may include grants.
            _LOGGER.error(
                "i2v_startup_failed stage=%s error_type=%s",
                self.stage,
                type(error).__name__,
            )
            self.ready = False
            self.failed = True
            self.face_detector = None
            for process in (self.queue_worker, self.comfy):
                if process is not None:
                    await asyncio.to_thread(_stop_process, process)

    @property
    def queue_ready(self) -> bool:
        return not self.settings.queue_worker_enabled or (
            self.queue_worker is not None and self.queue_worker.poll() is None
        )

    def _set_stage(self, stage: str) -> None:
        self.stage = stage
        _LOGGER.info("i2v_startup stage=%s", stage)

    async def recover_comfy(self) -> bool:
        """Reset a poisoned CUDA context without redownloading or replaying a job."""
        async with self._recovery_lock:
            if self._stopping or self.failed:
                return False
            self._recovering = True
            self.ready = False
            self._set_stage("comfy_recovery")
            try:
                if self.comfy is not None:
                    await asyncio.to_thread(_stop_process, self.comfy)
                # A recovery deadline, not a generation time limit. Downloads
                # and GPU bootstrap are deliberately not repeated here.
                async with asyncio.timeout(120):
                    self.comfy = _start_process(
                        _comfy_command(self.settings),
                        cwd=self.settings.comfy_root,
                        environment=_comfy_environment(self.settings),
                    )
                    if self.comfy_client is None:
                        raise WorkerStartupError("ComfyUI client missing during recovery")
                    while not await self.comfy_client.ready():
                        if self.comfy.poll() is not None:
                            raise WorkerStartupError("ComfyUI exited during recovery")
                        await asyncio.sleep(2)
                    if not self.queue_ready:
                        raise WorkerStartupError("queue consumer exited during recovery")
                self.ready = True
                self._set_stage("ready")
                return True
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.failed = True
                self._set_stage("comfy_recovery_failed")
                _LOGGER.error("i2v_recovery_failed error_type=%s", type(error).__name__)
                if self.comfy is not None:
                    await asyncio.to_thread(_stop_process, self.comfy)
                return False
            finally:
                self._recovering = False

    async def _bootstrap(self) -> None:
        try:
            self._set_stage("directories")
            _ensure_directories(self.settings)
            self._set_stage("gpu_preflight")
            await asyncio.to_thread(_verify_gpu_runtime, self.settings)
            if self.settings.h3_model_variant == "eros_beta7_lokken":
                self._set_stage("rtx_preflight")
                await asyncio.to_thread(verify_rtx_runtime)
            if self.settings.profile == "wan22":
                self._set_stage("face_preflight")
                self.face_detector = await asyncio.to_thread(
                    preflight_face_stabilizer,
                    device="cpu",
                )
            if not self.settings.models_prepared:
                self._set_stage("model_download")
                await S3ModelBootstrapper(self.settings).bootstrap()
            self._set_stage("comfy_start")
            self.comfy = _start_process(
                _comfy_command(self.settings),
                cwd=self.settings.comfy_root,
                environment=_comfy_environment(self.settings),
            )
            self.comfy_client = ComfyClient(
                base_url=self.settings.comfy_base_url,
                request_timeout_seconds=self.settings.network_timeout_seconds,
                network_attempts=self.settings.network_attempts,
                poll_seconds=self.settings.comfy_poll_seconds,
                profile=self.settings.profile,
                h3_model_variant=self.settings.h3_model_variant,
                source_resolution_enabled=any(
                    item.role == "h3_latent_upscaler" for item in self.settings.model_objects
                ),
            )
            self._set_stage("comfy_readiness")
            while not await self.comfy_client.ready():
                if self.comfy.poll() is not None:
                    raise WorkerStartupError("ComfyUI exited during startup")
                await asyncio.sleep(2)
            if self.settings.queue_worker_enabled:
                self._set_stage("queue_consumer_start")
                self.queue_worker = _start_process(
                    (self.settings.queue_worker_path.as_posix(),),
                    cwd=self.settings.runtime_root,
                    environment=_queue_environment(),
                )
                if not self.queue_ready:
                    raise WorkerStartupError("queue consumer exited during startup")
        except asyncio.CancelledError:
            raise
        except FaceStabilizationError as error:
            _LOGGER.error(
                "face stabilizer startup failed: reason_code=%s",
                error.reason.name.lower(),
            )
            self.ready = False
            self.failed = True
            self.face_detector = None
        if self.failed:
            raise WorkerStartupError("worker startup failed")


def _ensure_directories(settings: I2VWorkerSettings) -> None:
    paths = (
        settings.comfy_root / "models/diffusion_models",
        settings.comfy_root / "models/text_encoders",
        settings.comfy_root / "models/vae/Wan",
        settings.comfy_root / "models/loras",
        settings.runtime_root / "input",
        settings.runtime_root / "output",
        settings.runtime_root / "temp",
        settings.runtime_root / "user",
        settings.runtime_root / "jobs",
    )
    for path in paths:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        metadata = path.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise WorkerStartupError("worker runtime path is invalid")


def _verify_gpu_runtime(settings: I2VWorkerSettings) -> None:
    # Only allowlisted hardware facts are logged. Never include exception text,
    # environment values, paths or tracebacks from the CUDA/Python runtime.
    check = "torch_import"
    reason = "runtime_query_failed"
    torch_version = "unavailable"
    cuda_version = "unavailable"
    device_count = -1
    gpu_name = "unavailable"
    vram_bytes = -1
    try:
        import torch  # type: ignore[import-not-found]

        check = "torch_version"
        version = torch.__version__.split("+", 1)[0]
        torch_version = _gpu_log_token(version, r"[0-9]+\.[0-9]+\.[0-9]+")
        cuda_version = _gpu_log_token(torch.version.cuda, r"[0-9]+\.[0-9]+")
        if version != "2.9.1":
            reason = "torch_version_mismatch"
            raise ValueError
        check = "cuda_available"
        if not torch.cuda.is_available():
            reason = "cuda_unavailable"
            raise ValueError
        check = "device_count"
        device_count = torch.cuda.device_count()
        if device_count != 1:
            reason = "device_count_mismatch"
            raise ValueError
        check = "gpu_name"
        name = torch.cuda.get_device_name(0)
        gpu_name = _gpu_log_token(
            name, r"NVIDIA (?:GeForce )?(?:RTX |Tesla )?[ALVTP]?[0-9]+[A-Z0-9 -]*"
        )
        if name not in settings.allowed_gpu_names:
            reason = "gpu_name_not_allowed"
            raise ValueError
        check = "gpu_vram"
        vram_bytes = torch.cuda.get_device_properties(0).total_memory
        if vram_bytes < settings.minimum_gpu_vram_bytes:
            reason = "insufficient_vram"
            raise ValueError
        if settings.h3_model_variant in {"eros_beta7", "eros_beta7_lokken", "eros_v1"}:
            check = "vsa_kernel"
            reason = "vsa_kernel_unavailable"
            import comfy_kitchen  # type: ignore[import-not-found]

            if not comfy_kitchen.sol_attn_is_available(torch.device("cuda:0")):
                raise ValueError
            # Check the installed CUDA extension on this device before model
            # downloads. This tiny synthetic probe loads no model or media.
            reason = "vsa_kernel_probe_failed"
            q = torch.zeros((1, 128, 1, 128), device="cuda:0", dtype=torch.bfloat16)
            sparse = comfy_kitchen.sol_attn(q, q, q, topk_ratio=0.1, tail=False, token_aug=0)
            if sparse.shape != q.shape or not bool(torch.isfinite(sparse).all().item()):
                raise ValueError
            torch.cuda.synchronize(0)
            del q, sparse
    except Exception as error:
        if check == "torch_import":
            reason = "torch_import_failed"
        _LOGGER.error(
            "i2v_gpu_preflight status=failed reason_code=%s check=%s error_type=%s "
            "torch_version=%s cuda_version=%s device_count=%d gpu_name=%s "
            "vram_bytes=%d minimum_vram_bytes=%d",
            reason,
            check,
            type(error).__name__,
            torch_version,
            cuda_version,
            device_count,
            gpu_name,
            vram_bytes,
            settings.minimum_gpu_vram_bytes,
        )
        raise WorkerStartupError("supported GPU runtime is unavailable") from None
    _LOGGER.info(
        "i2v_gpu_preflight status=passed torch_version=%s cuda_version=%s "
        "device_count=%d gpu_name=%s vram_bytes=%d minimum_vram_bytes=%d",
        torch_version,
        cuda_version,
        device_count,
        gpu_name,
        vram_bytes,
        settings.minimum_gpu_vram_bytes,
    )


def _gpu_log_token(value: object, pattern: str) -> str:
    if not isinstance(value, str) or len(value) > 80 or not re.fullmatch(pattern, value):
        return "unrecognized"
    return value.replace(" ", "_")


def _comfy_command(settings: I2VWorkerSettings) -> tuple[str, ...]:
    runtime = settings.runtime_root
    return (
        settings.comfy_python.as_posix(),
        settings.comfy_main.as_posix(),
        "--listen",
        "127.0.0.1",
        "--port",
        "8188",
        "--disable-auto-launch",
        "--disable-all-custom-nodes",
        "--whitelist-custom-nodes",
        *(
            ("GenAutomationH3V1Upscale",)
            if settings.h3_model_variant == "eros_v1"
            else H3_LOKKEN_CUSTOM_NODES
            if settings.h3_model_variant == "eros_beta7_lokken"
            else H3_CUSTOM_NODES
            if settings.profile == "minimax_h3"
            else I2V_CUSTOM_NODES
        ),
        "--disable-api-nodes",
        "--disable-metadata",
        "--base-directory",
        settings.comfy_root.as_posix(),
        "--input-directory",
        (runtime / "input").as_posix(),
        "--output-directory",
        (runtime / "output").as_posix(),
        "--temp-directory",
        (runtime / "temp").as_posix(),
        "--user-directory",
        (runtime / "user").as_posix(),
        "--database-url",
        f"sqlite:///{(runtime / 'user/comfyui.db').as_posix()}",
        "--preview-method",
        "none",
        "--log-stdout",
        # H3 + several LoRAs exhausted the async allocator's 32 GB pool. Keep
        # headroom for activations/patch buffers and discard previous graphs.
        *(H3_COMFY_MEMORY_ARGS if settings.profile == "minimax_h3" else ("--reserve-vram", "4")),
        # Fail closed rather than silently falling back from the author's backend.
        *(("--use-ck-attention",) if settings.profile == "minimax_h3" else ()),
    )


def _comfy_environment(settings: I2VWorkerSettings) -> dict[str, str]:
    environment = _child_environment()
    if settings.profile == "minimax_h3":
        allocator = "backend:native,expandable_segments:True"
        # Both aliases must agree; an inherited CUDA-async override must not
        # silently undo the reviewed H3 allocator choice.
        environment["PYTORCH_ALLOC_CONF"] = allocator
        environment["PYTORCH_CUDA_ALLOC_CONF"] = allocator
    return environment


def _child_environment() -> dict[str, str]:
    allowed = {
        "HOME",
        "LANG",
        "LC_ALL",
        "LD_LIBRARY_PATH",
        "PATH",
        "PYTHONPATH",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "TMPDIR",
    }
    prefixes = ("CUDA_", "NVIDIA_", "PYTORCH_", "TORCH_", "TRITON_")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key in allowed or key.startswith(prefixes)
    }
    environment.update(comfy_media_environment(os.environ, video=True))
    environment.update(
        {
            "DO_NOT_TRACK": "1",
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "NO_PROXY": "127.0.0.1,localhost,::1",
        }
    )
    return environment


def _queue_environment() -> dict[str, str]:
    # The SDK discovers its queue/configuration through Salad IMDS. It must not
    # inherit model grants, AWS credentials, or arbitrary proxy configuration.
    allowed = {"HOME", "LANG", "LC_ALL", "PATH", "SSL_CERT_DIR", "SSL_CERT_FILE"}
    environment = {
        key: value for key, value in os.environ.items() if key in allowed and "\x00" not in value
    }
    environment.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    environment["SALAD_LOG_LEVEL"] = "info"
    return environment


def _start_process(
    command: tuple[str, ...],
    *,
    cwd: Path,
    environment: dict[str, str],
) -> subprocess.Popen[bytes]:
    executable = Path(command[0])
    metadata = executable.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise WorkerStartupError("worker executable is invalid")
    return subprocess.Popen(  # noqa: S603
        command,
        cwd=cwd,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=None,
        stderr=None,
        close_fds=True,
        start_new_session=True,
    )


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            _kill_process_group(process.pid, signal.SIGTERM)
        else:
            process.terminate()
        process.wait(timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        with suppress(OSError):
            if os.name == "posix":
                _kill_process_group(
                    process.pid,
                    getattr(signal, "SIGKILL", signal.SIGTERM),
                )
            else:
                process.kill()
