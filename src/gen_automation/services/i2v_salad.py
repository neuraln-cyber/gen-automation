"""Small, strict SaladCloud adapter for the fresh I2V lane.

This module uses only the typed low-level Salad client.  It intentionally has no
dependency on the retired ``SaladDeployment`` or ``video_generation_*`` models.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from re import fullmatch
from time import monotonic
from typing import Protocol
from uuid import UUID

from gen_automation.domain.i2v import I2VOutputRegistration, I2VWorkerDeploymentState
from gen_automation.i2v_worker.models import I2V_JOB_SCHEMA, I2V_RESULT_SCHEMA
from gen_automation.integrations.salad.client import SALAD_QUEUE_JOB_PAGE_SIZE
from gen_automation.integrations.salad.errors import SaladAPIError, SaladProtocolError
from gen_automation.integrations.salad.models import (
    JSONObject,
    JSONValue,
    SaladContainerGroup,
    SaladContainerGroupInstance,
    SaladContainerGroupInstanceState,
    SaladContainerGroupPage,
    SaladGpuClass,
    SaladJobStatus,
    SaladQueue,
    SaladQueueJob,
    SaladQueueJobPage,
)

I2V_SALAD_GPU_CLASS_NAME = "RTX 5090 (32 GB)"
I2V_SALAD_SUBMISSION_SCHEMA = "i2v-salad-submission/v1"
# Salad forwards the HTTP input unchanged; use the actual worker wire contract.
I2V_SALAD_JOB_SCHEMA = I2V_JOB_SCHEMA
I2V_WORKER_OUTPUT_SCHEMA = I2V_RESULT_SCHEMA
_PINNED_IMAGE_PATTERN = r"[^\s@]+@sha256:[0-9a-f]{64}"


class I2VSaladError(Exception):
    """Base error for the clean I2V Salad lane."""


class I2VSaladConfigurationError(I2VSaladError):
    pass


class I2VSaladConflictError(I2VSaladError):
    pass


class I2VInfrastructureMutation(StrEnum):
    NONE = "none"
    QUEUE_CREATED = "queue_created"
    GROUP_CREATED = "group_created"
    GROUP_CONTRACT_REPAIRED = "group_contract_repaired"


@dataclass(frozen=True)
class I2VSaladConfig:
    queue_name: str
    container_group_name: str
    worker_image: str
    gpu_class_id: UUID
    gpu_class_name: str = I2V_SALAD_GPU_CLASS_NAME
    prefetch: int = 3
    worker_lease_seconds: int = 86_400
    warm_idle_seconds: int | None = 900
    cpu: int = 8
    memory_mb: int = 32_768
    storage_bytes: int = 268_435_456_000
    priority: str = "high"
    max_replicas: int = 1
    worker_port: int = 8000
    worker_path: str = "/jobs/i2v"
    readiness_probe_path: str = "/ready"
    runtime_bindings: Mapping[str, str] = field(default_factory=dict)
    environment_variables: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for label, text_value in (
            ("queue name", self.queue_name),
            ("container group name", self.container_group_name),
        ):
            if not text_value or text_value != text_value.strip() or len(text_value) > 200:
                raise I2VSaladConfigurationError(f"I2V Salad {label} is invalid")
        if fullmatch(_PINNED_IMAGE_PATTERN, self.worker_image) is None:
            raise I2VSaladConfigurationError(
                "I2V worker image must be an immutable repository@sha256 reference"
            )
        if self.gpu_class_name != I2V_SALAD_GPU_CLASS_NAME:
            raise I2VSaladConfigurationError(
                f"I2V requires the exact {I2V_SALAD_GPU_CLASS_NAME} GPU class"
            )
        for label, numeric_value in (
            ("prefetch", self.prefetch),
            ("worker lease", self.worker_lease_seconds),
            ("CPU", self.cpu),
            ("memory", self.memory_mb),
            ("storage", self.storage_bytes),
            ("maximum replicas", self.max_replicas),
            ("worker port", self.worker_port),
        ):
            if (
                not isinstance(numeric_value, int)
                or isinstance(numeric_value, bool)
                or numeric_value <= 0
            ):
                raise I2VSaladConfigurationError(f"I2V Salad {label} must be positive")
        if self.warm_idle_seconds is not None and (
            not isinstance(self.warm_idle_seconds, int)
            or isinstance(self.warm_idle_seconds, bool)
            or self.warm_idle_seconds < 0
        ):
            raise I2VSaladConfigurationError("I2V warm idle seconds must be nonnegative or null")
        if self.priority not in {"low", "medium", "high", "batch"}:
            raise I2VSaladConfigurationError("I2V Salad priority is invalid")
        for label, path in (
            ("worker", self.worker_path),
            ("readiness probe", self.readiness_probe_path),
        ):
            if (
                not path.startswith("/")
                or len(path) > 512
                or any(character.isspace() for character in path)
            ):
                raise I2VSaladConfigurationError(f"I2V {label} path is invalid")
        for collection_name, collection in (
            ("runtime binding", self.runtime_bindings),
            ("environment variable", self.environment_variables),
        ):
            for key, value in collection.items():
                if (
                    not isinstance(key, str)
                    or not key
                    or key != key.strip()
                    or not isinstance(value, str)
                    or not value
                ):
                    raise I2VSaladConfigurationError(f"I2V Salad {collection_name} is invalid")

    def container_configuration(self) -> JSONObject:
        configuration: JSONObject = {
            "name": self.container_group_name,
            "display_name": "Image to video - RTX 5090",
            # Salad's current create contract requires this field. Keep the
            # group stopped until fresh runtime credentials are patched in.
            "autostart_policy": False,
            "container": {
                "image": self.worker_image,
                "resources": {
                    "cpu": self.cpu,
                    "memory": self.memory_mb,
                    "storage_amount": self.storage_bytes,
                    "gpu_classes": [str(self.gpu_class_id)],
                },
                "image_caching": True,
                "priority": self.priority,
            },
            "replicas": 0,
            "restart_policy": "on_failure",
            "startup_probe": _http_probe(path="/health", period=5, timeout=5, failure_threshold=20),
            "readiness_probe": _http_probe(
                path=self.readiness_probe_path,
                period=5,
                timeout=3,
                failure_threshold=3,
            ),
            "liveness_probe": _http_probe(
                path="/health", period=30, timeout=5, failure_threshold=3
            ),
            "queue_connection": {
                "queue_name": self.queue_name,
                "path": self.worker_path,
                "port": self.worker_port,
            },
            # A started group stays warm until this controller explicitly applies
            # the configured idle policy.  This avoids provider-side scale-down
            # racing a sequence of queued generations.
            "queue_autoscaler": self.queue_autoscaler_configuration(),
        }
        if self.runtime_bindings:
            configuration["runtime_bindings"] = [
                {"name": name, "reference": reference}
                for name, reference in sorted(self.runtime_bindings.items())
            ]
        if self.environment_variables:
            container = configuration["container"]
            assert isinstance(container, dict)
            container["environment_variables"] = dict(sorted(self.environment_variables.items()))
        return configuration

    def queue_autoscaler_configuration(self) -> JSONObject:
        scale_rate = min(self.max_replicas, 100)
        return {
            "min_replicas": 1,
            "max_replicas": self.max_replicas,
            "desired_queue_length": 1,
            "polling_period": 15,
            # Use Salad's maximum permitted rate unless the replica cap is
            # lower. The live one-replica deployment therefore reads back 1.
            "max_upscale_per_minute": scale_rate,
            "max_downscale_per_minute": scale_rate,
        }


class I2VSaladClient(Protocol):
    async def list_gpu_classes(self) -> tuple[SaladGpuClass, ...]: ...

    async def get_queue(self, queue_name: str) -> SaladQueue: ...

    async def create_queue(
        self,
        name: str,
        *,
        display_name: str | None = None,
        description: str | None = None,
    ) -> SaladQueue: ...

    async def get_container_group(self, container_group_name: str) -> SaladContainerGroup: ...

    async def list_container_groups(self) -> SaladContainerGroupPage: ...

    async def create_container_group(
        self, configuration: Mapping[str, JSONValue]
    ) -> SaladContainerGroup: ...

    async def update_container_group(
        self,
        container_group_name: str,
        patch: Mapping[str, JSONValue],
    ) -> SaladContainerGroup: ...

    async def list_container_group_instances(self, container_group_name: str) -> object: ...

    async def start_container_group(self, container_group_name: str) -> None: ...

    async def stop_container_group(self, container_group_name: str) -> None: ...

    async def create_job(
        self,
        queue_name: str,
        *,
        input: JSONValue,
        metadata: Mapping[str, JSONValue] | None = None,
        webhook: str | None = None,
    ) -> SaladQueueJob: ...

    async def get_job(self, queue_name: str, job_id: UUID | str) -> SaladQueueJob: ...

    async def list_jobs(
        self,
        queue_name: str,
        *,
        page: int = 1,
        page_size: int = SALAD_QUEUE_JOB_PAGE_SIZE,
    ) -> SaladQueueJobPage: ...

    async def cancel_job(self, queue_name: str, job_id: UUID | str) -> None: ...


@dataclass(frozen=True)
class I2VInfrastructureStep:
    mutation: I2VInfrastructureMutation
    queue: SaladQueue | None
    group: SaladContainerGroup | None

    @property
    def changed(self) -> bool:
        return self.mutation != I2VInfrastructureMutation.NONE


@dataclass(frozen=True)
class I2VProviderObservation:
    group_id: str
    state: I2VWorkerDeploymentState
    provider_status: str
    replicas: int
    instance_id: str | None
    machine_id: str | None
    instance_version: int | None
    instance_state: str | None
    ready: bool | None
    instances: tuple[JSONObject, ...]


def _http_probe(*, path: str, period: int, timeout: int, failure_threshold: int) -> JSONObject:
    return {
        "http": {"headers": [], "path": path, "port": 8000, "scheme": "http"},
        "initial_delay_seconds": 0,
        "period_seconds": period,
        "timeout_seconds": timeout,
        "success_threshold": 1,
        "failure_threshold": failure_threshold,
    }


def i2v_submission_metadata(
    *,
    job_id: UUID,
    attempt_id: UUID,
    submission_key: str,
    request_sha256: str,
) -> JSONObject:
    return {
        "schema": I2V_SALAD_SUBMISSION_SCHEMA,
        "i2v_job_id": str(job_id),
        "i2v_attempt_id": str(attempt_id),
        "submission_key": submission_key,
        "request_sha256": request_sha256,
    }


async def ensure_i2v_infrastructure_step(
    client: I2VSaladClient,
    config: I2VSaladConfig,
) -> I2VInfrastructureStep:
    """Inspect the deterministic infrastructure and perform at most one mutation."""

    await _require_exact_gpu(client, config)
    queue: SaladQueue | None
    try:
        queue = await client.get_queue(config.queue_name)
    except SaladAPIError as error:
        if error.status_code != 404:
            raise
        queue = await client.create_queue(
            config.queue_name,
            display_name="Image to video",
            description="Durable DaSiWa WAN 2.2 image-to-video queue",
        )
        return I2VInfrastructureStep(
            mutation=I2VInfrastructureMutation.QUEUE_CREATED,
            queue=queue,
            group=None,
        )
    if queue.name != config.queue_name:
        raise I2VSaladConflictError("Salad returned a different I2V queue")

    try:
        group = await client.get_container_group(config.container_group_name)
    except SaladAPIError as error:
        if error.status_code != 404:
            raise
        # A list is an ambiguity check: if a preceding create POST reached Salad
        # but its response was lost, never issue a second create under another ID.
        groups = await client.list_container_groups()
        matches = tuple(item for item in groups.items if item.name == config.container_group_name)
        if len(matches) > 1:
            raise I2VSaladConflictError("multiple deterministic I2V groups exist") from error
        if matches:
            group = matches[0]
        else:
            group = await client.create_container_group(config.container_configuration())
            validate_i2v_group_contract(group, config)
            return I2VInfrastructureStep(
                mutation=I2VInfrastructureMutation.GROUP_CREATED,
                queue=queue,
                group=group,
            )
    _validate_group_base_identity(group, config)
    repair_patch = _group_contract_repair_patch(group, config)
    if repair_patch:
        group = await client.update_container_group(
            config.container_group_name,
            repair_patch,
        )
        validate_i2v_group_contract(group, config)
        return I2VInfrastructureStep(
            mutation=I2VInfrastructureMutation.GROUP_CONTRACT_REPAIRED,
            queue=queue,
            group=group,
        )
    validate_i2v_group_contract(group, config)
    return I2VInfrastructureStep(
        mutation=I2VInfrastructureMutation.NONE,
        queue=queue,
        group=group,
    )


async def observe_i2v_provider(
    client: I2VSaladClient,
    config: I2VSaladConfig,
    *,
    active_job_count: int,
) -> I2VProviderObservation:
    group = await client.get_container_group(config.container_group_name)
    validate_i2v_group_contract(group, config)
    page = await client.list_container_group_instances(config.container_group_name)
    raw_instances = getattr(page, "instances", None)
    if not isinstance(raw_instances, tuple):
        raise SaladProtocolError("I2V container instance response is invalid")
    instances = tuple(raw_instances)
    if any(not isinstance(item, SaladContainerGroupInstance) for item in instances):
        raise SaladProtocolError("I2V container instance response is invalid")
    ordered = sorted(instances, key=_instance_preference, reverse=True)
    primary = ordered[0] if ordered else None
    state = _truthful_deployment_state(
        group,
        instances,
        active_job_count=active_job_count,
    )
    summaries: tuple[JSONObject, ...] = tuple(
        {
            "id": instance.id,
            "machine_id": instance.machine_id,
            "state": instance.state.value,
            "ready": instance.ready,
            "started": instance.started,
            "version": instance.version,
            "update_time": instance.update_time.isoformat(),
        }
        for instance in sorted(instances, key=lambda item: (item.update_time, item.id))
    )
    return I2VProviderObservation(
        group_id=str(group.id),
        state=state,
        provider_status=group.status,
        replicas=group.replicas,
        instance_id=primary.id if primary is not None else None,
        machine_id=primary.machine_id if primary is not None else None,
        instance_version=primary.version if primary is not None else None,
        instance_state=primary.state.value if primary is not None else None,
        ready=primary.ready if primary is not None else None,
        instances=summaries,
    )


@dataclass
class I2VSubmissionScan:
    """One exhaustive lookup. Keep only IDs between bounded controller cycles."""

    submission_key: str
    page_number: int = 1
    seen: set[UUID] = field(default_factory=set)
    match_id: UUID | None = None

    async def advance(
        self, client: I2VSaladClient, *, queue_name: str
    ) -> tuple[bool, SaladQueueJob | None]:
        # The controller has a 120s cycle deadline shared with other API calls.
        # A partial scan is never proof of absence. Resume at the next unread
        # page, including after a transport timeout. Restart from zero on reboot.
        deadline = monotonic() + 20
        while True:
            page = await client.list_jobs(
                queue_name, page=self.page_number, page_size=SALAD_QUEUE_JOB_PAGE_SIZE
            )
            ids = {job.id for job in page.items}
            if len(ids) != len(page.items) or self.seen.intersection(ids):
                raise SaladProtocolError("Salad queue pagination repeated a job")
            match = None
            for job in page.items:
                if job.metadata.get("submission_key") == self.submission_key:
                    if self.match_id is not None:
                        raise I2VSaladConflictError(
                            "an I2V submission key matched multiple provider jobs"
                        )
                    self.match_id = job.id
                    match = job
            if len(page.items) < SALAD_QUEUE_JOB_PAGE_SIZE:
                if self.match_id is not None and match is None:
                    # An earlier page may now be stale. Re-read only that job.
                    match = await client.get_job(queue_name, self.match_id)
                    if (
                        match.id != self.match_id
                        or match.metadata.get("submission_key") != self.submission_key
                    ):
                        raise I2VSaladConflictError("I2V submission identity changed during scan")
                return True, match
            self.seen.update(ids)
            self.page_number += 1
            if monotonic() >= deadline:
                return False, None


async def find_i2v_submission(
    client: I2VSaladClient,
    *,
    queue_name: str,
    submission_key: str,
) -> SaladQueueJob | None:
    """Exhaust an identity lookup for callers without a controller cycle budget."""

    scan = I2VSubmissionScan(submission_key)
    while True:
        complete, match = await scan.advance(client, queue_name=queue_name)
        if complete:
            return match


def parse_i2v_worker_output(value: JSONValue) -> I2VOutputRegistration:
    if not isinstance(value, dict):
        raise SaladProtocolError("I2V worker output must be an object")
    payload: object = value
    if value.get("schema") in (I2V_WORKER_OUTPUT_SCHEMA, "i2v-salad-result/v1"):
        payload = value.get("output")
    if not isinstance(payload, dict):
        raise SaladProtocolError("I2V worker output payload must be an object")
    try:
        return I2VOutputRegistration.model_validate(payload)
    except ValueError as error:
        raise SaladProtocolError("I2V worker output media contract is invalid") from error


def provider_job_has_started_inference(job: SaladQueueJob) -> bool:
    """Only Salad's RUNNING state is evidence that inference may have started."""

    return job.status in {
        SaladJobStatus.RUNNING,
        SaladJobStatus.SUCCEEDED,
        SaladJobStatus.FAILED,
    }


async def _require_exact_gpu(client: I2VSaladClient, config: I2VSaladConfig) -> None:
    classes = await client.list_gpu_classes()
    matches = tuple(item for item in classes if item.id == config.gpu_class_id)
    if len(matches) != 1 or matches[0].name != I2V_SALAD_GPU_CLASS_NAME:
        raise I2VSaladConfigurationError(
            f"configured GPU class is not the exact {I2V_SALAD_GPU_CLASS_NAME}; no fallback allowed"
        )


def _validate_group_base_identity(group: SaladContainerGroup, config: I2VSaladConfig) -> None:
    if group.name != config.container_group_name:
        raise I2VSaladConflictError("Salad returned a different I2V container group")
    container = group.raw.get("container")
    if not isinstance(container, dict):
        raise I2VSaladConflictError("I2V container group omitted its container contract")
    if container.get("image") != config.worker_image:
        raise I2VSaladConflictError("I2V worker image differs from the pinned image")
    resources = container.get("resources")
    if not isinstance(resources, dict) or resources.get("gpu_classes") != [
        str(config.gpu_class_id)
    ]:
        raise I2VSaladConflictError("I2V group is not pinned to the exact RTX 5090 class")
    queue_connection = group.raw.get("queue_connection")
    if (
        not isinstance(queue_connection, dict)
        or queue_connection.get("queue_name") != config.queue_name
    ):
        raise I2VSaladConflictError("I2V group is connected to the wrong queue")


def validate_i2v_group_contract(
    group: SaladContainerGroup,
    config: I2VSaladConfig,
) -> None:
    """Fail closed unless Salad read-back matches the scheduling contract."""

    _validate_group_base_identity(group, config)
    if _group_contract_repair_patch(group, config):
        raise I2VSaladConflictError(
            "I2V group omitted or drifted its priority or queue autoscaler contract"
        )


def _group_contract_repair_patch(
    group: SaladContainerGroup,
    config: I2VSaladConfig,
) -> JSONObject:
    patch: JSONObject = {}
    # Salad accepts priority inside ``container`` on writes and exposes the
    # effective priority at group level on reads.
    if group.raw.get("priority") != config.priority:
        patch["container"] = {"priority": config.priority}
    autoscaler = group.raw.get("queue_autoscaler")
    desired_autoscaler = config.queue_autoscaler_configuration()
    if not _matches_exact_autoscaler(autoscaler, desired_autoscaler):
        patch["queue_autoscaler"] = desired_autoscaler
    readiness_probe = group.raw.get("readiness_probe")
    desired_readiness_probe = _http_probe(
        path=config.readiness_probe_path,
        period=5,
        timeout=3,
        failure_threshold=3,
    )
    if readiness_probe is not None and readiness_probe != desired_readiness_probe:
        patch["readiness_probe"] = desired_readiness_probe
    elif readiness_probe is None and config.readiness_probe_path != "/ready":
        patch["readiness_probe"] = desired_readiness_probe
    return patch


def _matches_exact_autoscaler(observed: JSONValue, expected: JSONObject) -> bool:
    if not isinstance(observed, dict):
        return False
    if any(observed.get(key) != value for key, value in expected.items()):
        return False
    # Salad may expose optional rate-limit properties as null even when they
    # were omitted. A non-null extension changes scaling behavior and is drift.
    return all(key in expected or value is None for key, value in observed.items())


def _instance_preference(instance: SaladContainerGroupInstance) -> tuple[int, int, object, str]:
    rank = {
        SaladContainerGroupInstanceState.STOPPING: 0,
        SaladContainerGroupInstanceState.ALLOCATING: 1,
        SaladContainerGroupInstanceState.DOWNLOADING: 2,
        SaladContainerGroupInstanceState.CREATING: 3,
        SaladContainerGroupInstanceState.RUNNING: 4,
    }[instance.state]
    return (rank, int(instance.ready is True), instance.update_time, instance.id)


def _truthful_deployment_state(
    group: SaladContainerGroup,
    instances: tuple[SaladContainerGroupInstance, ...],
    *,
    active_job_count: int,
) -> I2VWorkerDeploymentState:
    status = group.status.lower()
    if "fail" in status or "error" in status:
        return I2VWorkerDeploymentState.FAILED
    if any(instance.state == SaladContainerGroupInstanceState.STOPPING for instance in instances):
        return I2VWorkerDeploymentState.DRAINING
    ready = tuple(
        instance
        for instance in instances
        if instance.state == SaladContainerGroupInstanceState.RUNNING and instance.ready is True
    )
    if ready:
        return (
            I2VWorkerDeploymentState.BUSY
            if active_job_count > 0
            else I2VWorkerDeploymentState.READY
        )
    if any(
        instance.state
        in {SaladContainerGroupInstanceState.CREATING, SaladContainerGroupInstanceState.RUNNING}
        for instance in instances
    ):
        return I2VWorkerDeploymentState.STARTING
    if any(
        instance.state
        in {
            SaladContainerGroupInstanceState.ALLOCATING,
            SaladContainerGroupInstanceState.DOWNLOADING,
        }
        for instance in instances
    ):
        return I2VWorkerDeploymentState.PROVISIONING
    # `replicas` is the desired count retained across stop/start, not a live
    # instance count. Salad returns stopped groups with replicas=1.
    if status == "stopped":
        return I2VWorkerDeploymentState.STOPPED
    # A provider-level running/pending group with no ready instance is not ready.
    return I2VWorkerDeploymentState.PROVISIONING
