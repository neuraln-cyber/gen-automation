from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from time import monotonic
from typing import NoReturn, cast
from uuid import UUID, uuid4

import structlog
from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gen_automation.config import Settings
from gen_automation.db.models import (
    AuditEvent,
    ExperimentWarmLease,
    GenerationAttempt,
    GenerationJob,
    OutboxEvent,
    ProviderBudgetGuard,
    Release,
    ReleaseVersion,
    SaladDeployment,
    ScoringRun,
)
from gen_automation.domain.enums import (
    BudgetState,
    DesiredDeploymentState,
    ExperimentWarmLeaseState,
    GenerationAttemptState,
    GenerationState,
    OutboxStatus,
    ReleasePhase,
    ResourceHealth,
    SaladDeploymentPurpose,
    SaladDeploymentState,
    ScoringRunState,
)
from gen_automation.domain.runtime_bindings import (
    WORKER_MODEL_MANIFEST_JSON_BINDING,
    WORKER_MODEL_MANIFEST_SHA256_BINDING,
    WORKER_RUNTIME_ADMISSION_ID_BINDING,
)
from gen_automation.integrations.civitai.client import CivitaiClient
from gen_automation.integrations.mega import MegaCmdClient
from gen_automation.integrations.patreon import PatreonPublicationDriver
from gen_automation.integrations.runpod.protocol import RunPodProvider
from gen_automation.integrations.salad.client import SALAD_QUEUE_JOB_PAGE_SIZE, SaladClient
from gen_automation.integrations.salad.models import JSONValue
from gen_automation.integrations.semantic_vlm import SemanticVlmClient
from gen_automation.quality import DEFAULT_QUALITY_CONFIG
from gen_automation.semantic import SemanticAssessmentResult
from gen_automation.services.budgets import ensure_budget_guard, preflight_attempt_budget
from gen_automation.services.collection import (
    ClaimedCollectionJob,
    claim_collection_jobs,
    collect_generation_job,
    collect_next_ready_running_asset,
)
from gen_automation.services.derivative_isolation import DerivativeIsolationPolicy
from gen_automation.services.derivative_runtime import run_derivative_cycle
from gen_automation.services.experiment_warm_leases import (
    activate_ready_experiment_warm_leases,
    complete_ending_experiment_warm_leases,
    expire_experiment_warm_leases,
    load_live_experiment_warm_lease_for_update,
    mark_experiment_warm_runtime_refreshed_locked,
    next_starting_experiment_warm_lease_id,
    touch_completed_experiment_warm_leases,
    touch_experiment_warm_lease_locked,
)
from gen_automation.services.finished_set_archives import run_finished_set_archive_cycle
from gen_automation.services.generation_control import (
    GENERATION_STOP_REQUESTED_ACTION,
    GENERATION_STOPPED_ACTION,
    settle_stopped_generation_once,
)
from gen_automation.services.i2v_environment import (
    I2VRuntimeEnvironment,
    i2v_runtime_config_from_settings,
    i2v_salad_runtime_config_from_settings,
    i2v_worker_model_objects,
)
from gen_automation.services.i2v_media import I2VRunPodGrantBuilder, I2VSignedGrantBuilder
from gen_automation.services.i2v_runpod_runtime import I2VRunPodRuntime
from gen_automation.services.i2v_runtime import I2V_SINGLETON_WORKER_ID, I2VRuntime
from gen_automation.services.lora_runtime import LoraRuntime
from gen_automation.services.managed_artifact_manifest import (
    EffectiveArtifactManifest,
    ManagedArtifactManifestError,
    default_checkpoint_sha256_from_settings,
    effective_artifact_manifest_from_settings,
)
from gen_automation.services.mega_set_delivery import (
    MegaSetDeliveryClient,
    run_mega_set_delivery_cycle,
)
from gen_automation.services.outbox import (
    GENERATION_ATTEMPT_AGGREGATE,
    SALAD_JOB_SUBMIT_TOPIC,
    ClaimedOutboxEvent,
    ExternalEffect,
    OutboxError,
    claim_outbox_events,
    defer_staged_runtime_admission_outbox_event,
    defer_unstarted_outbox_event,
    fail_outbox_event,
    succeed_outbox_event,
)
from gen_automation.services.publication_runtime import (
    XOAuthProvider,
    run_publication_cycle,
)
from gen_automation.services.quality import create_manual_review_run
from gen_automation.services.quality_isolation import QualityIsolationPolicy
from gen_automation.services.quality_runtime import run_quality_cycle
from gen_automation.services.runtime_secrets import (
    RuntimeSecretResolver,
    configured_runtime_binding_references,
)
from gen_automation.services.salad import (
    MutationEffect,
    SaladDeploymentConfig,
    SaladUploadIntentProvider,
    SubmissionDisposition,
    SubmissionResult,
    create_deployment_version,
    fail_definitely_unstarted_submission,
    fence_stale_prepared_attempt,
    reconcile_generation_attempt,
    submit_prepared_attempt,
)
from gen_automation.services.salad_deployments import (
    SaladRuntimeAdmissionUnavailableError,
    container_group_runtime_admission_ready,
    effective_worker_min_replicas,
    ensure_container_group_queue_admission,
    preflight_container_group_runtime_refresh,
    provision_deployment_step,
    read_container_group_runtime_admission_identity,
    reconcile_deployment,
    refresh_container_group_runtime,
)
from gen_automation.services.salad_inbox import (
    ClaimedSaladWebhook,
    SaladInboxError,
    claim_salad_webhook_receipts,
    fail_salad_webhook_receipt,
    process_salad_webhook_receipt,
)
from gen_automation.services.scheduling import (
    dispatch_generation_jobs,
    has_dispatchable_generation_job,
)
from gen_automation.services.semantic_anatomy import (
    SemanticAssessmentProfile,
    run_semantic_assessment_cycle,
)
from gen_automation.services.semantic_learning import run_semantic_learning_cycle
from gen_automation.services.semantic_review_reconciliation import (
    reconcile_one_completed_semantic_review,
)
from gen_automation.services.worker_inputs import SaladWorkerJobInputProvider
from gen_automation.storage.base import ObjectStore
from gen_automation.storage.model_artifacts import ModelArtifactStore

logger = structlog.get_logger(__name__)

type LoopCycle = Callable[[], Awaitable[bool]]
type StartupHook = Callable[[], Awaitable[None]]
type JitterSource = Callable[[], float]

_MAX_DELAY_JITTER_MULTIPLIER = 1.2
_STOP_SETTLEMENT_CANDIDATE_LIMIT = 16
_IMAGE_RECONCILIATION_JOB_SCAN_LIMIT = 500
_RECONCILABLE_ATTEMPT_STATES = (
    GenerationAttemptState.UNKNOWN,
    GenerationAttemptState.SUBMITTED,
    GenerationAttemptState.RUNNING,
    GenerationAttemptState.CANCEL_REQUESTED,
)
_RUNTIME_REFRESH_BLOCKING_ATTEMPT_STATES = (
    GenerationAttemptState.SUBMITTING,
    GenerationAttemptState.SUBMITTED,
    GenerationAttemptState.RUNNING,
    GenerationAttemptState.UNKNOWN,
    GenerationAttemptState.CANCEL_REQUESTED,
)
_RUNTIME_REFRESH_REMOTE_OR_AMBIGUOUS_STATES = (
    GenerationAttemptState.SUBMITTED,
    GenerationAttemptState.RUNNING,
    GenerationAttemptState.UNKNOWN,
    GenerationAttemptState.CANCEL_REQUESTED,
)
_TERMINAL_GENERATION_JOB_STATES = (
    GenerationState.SUCCEEDED,
    GenerationState.FAILED,
    GenerationState.DEAD_LETTER,
    GenerationState.CANCELLED,
)
_DEPLOYMENT_WORK_STATES = (
    SaladDeploymentState.PLANNED,
    SaladDeploymentState.PROVISIONING,
    SaladDeploymentState.ACTIVE,
    SaladDeploymentState.DEGRADED,
    SaladDeploymentState.DRAINING,
    SaladDeploymentState.UNKNOWN,
    SaladDeploymentState.FAILED,
)


class _RuntimeArtifactManifestBusyError(RuntimeError):
    """A different immutable worker manifest is still serving active work."""


class _RuntimeAdmissionPendingError(RuntimeError):
    """The exact replacement worker is not yet the sole ready queue consumer."""


class _RuntimeAdmissionDeferredError(RuntimeError):
    """The runtime target and outbox deferral were committed atomically."""


@dataclass(frozen=True, slots=True)
class _RuntimeAdmissionTarget:
    provider_group_version: int
    artifact_manifest_sha256: str
    rollout_id: str
    worker_instance_id: str | None = None


@dataclass(frozen=True, slots=True)
class _RuntimeAdmissionRefreshPlan:
    provider_group_version_before_refresh: int
    artifact_manifest_sha256: str
    rollout_id: str


_RUNTIME_ADMISSION_METADATA_KEY = "runtime_admission"
_RUNTIME_ADMISSION_METADATA_VERSION = "v1"
_RUNTIME_ADMISSION_REFRESH_PLAN_METADATA_KEY = "runtime_admission_refresh_plan"


def _runtime_admission_target(attempt: GenerationAttempt) -> _RuntimeAdmissionTarget | None:
    raw = attempt.request_metadata.get(_RUNTIME_ADMISSION_METADATA_KEY)
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {
        "version",
        "provider_group_version",
        "artifact_manifest_sha256",
        "rollout_id",
        "worker_instance_id",
    }:
        raise RuntimeError("generation attempt runtime admission metadata is invalid")
    provider_group_version = raw.get("provider_group_version")
    artifact_manifest_sha256 = raw.get("artifact_manifest_sha256")
    rollout_id = raw.get("rollout_id")
    worker_instance_id = raw.get("worker_instance_id")
    if (
        raw.get("version") != _RUNTIME_ADMISSION_METADATA_VERSION
        or not isinstance(provider_group_version, int)
        or isinstance(provider_group_version, bool)
        or provider_group_version <= 0
        or not isinstance(artifact_manifest_sha256, str)
        or len(artifact_manifest_sha256) != 64
        or artifact_manifest_sha256 != artifact_manifest_sha256.lower()
        or any(character not in "0123456789abcdef" for character in artifact_manifest_sha256)
        or not isinstance(rollout_id, str)
        or len(rollout_id) != 32
        or rollout_id != rollout_id.lower()
        or any(character not in "0123456789abcdef" for character in rollout_id)
        or (
            worker_instance_id is not None
            and (
                not isinstance(worker_instance_id, str)
                or not 1 <= len(worker_instance_id) <= 128
                or any(
                    character
                    not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._:-"
                    for character in worker_instance_id
                )
            )
        )
    ):
        raise RuntimeError("generation attempt runtime admission metadata is invalid")
    return _RuntimeAdmissionTarget(
        provider_group_version=provider_group_version,
        artifact_manifest_sha256=artifact_manifest_sha256,
        rollout_id=rollout_id,
        worker_instance_id=worker_instance_id,
    )


def _record_runtime_admission_target(
    attempt: GenerationAttempt,
    target: _RuntimeAdmissionTarget,
) -> None:
    metadata = dict(attempt.request_metadata)
    metadata[_RUNTIME_ADMISSION_METADATA_KEY] = {
        "version": _RUNTIME_ADMISSION_METADATA_VERSION,
        "provider_group_version": target.provider_group_version,
        "artifact_manifest_sha256": target.artifact_manifest_sha256,
        "rollout_id": target.rollout_id,
        "worker_instance_id": target.worker_instance_id,
    }
    metadata.pop(_RUNTIME_ADMISSION_REFRESH_PLAN_METADATA_KEY, None)
    attempt.request_metadata = metadata
    attempt.lock_version += 1


def _runtime_admission_refresh_plan(
    attempt: GenerationAttempt,
) -> _RuntimeAdmissionRefreshPlan | None:
    raw = attempt.request_metadata.get(_RUNTIME_ADMISSION_REFRESH_PLAN_METADATA_KEY)
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {
        "version",
        "provider_group_version_before_refresh",
        "artifact_manifest_sha256",
        "rollout_id",
    }:
        raise RuntimeError("generation attempt runtime admission refresh plan is invalid")
    provider_group_version = raw.get("provider_group_version_before_refresh")
    artifact_manifest_sha256 = raw.get("artifact_manifest_sha256")
    rollout_id = raw.get("rollout_id")
    if (
        raw.get("version") != _RUNTIME_ADMISSION_METADATA_VERSION
        or not isinstance(provider_group_version, int)
        or isinstance(provider_group_version, bool)
        or provider_group_version <= 0
        or not isinstance(artifact_manifest_sha256, str)
        or len(artifact_manifest_sha256) != 64
        or artifact_manifest_sha256 != artifact_manifest_sha256.lower()
        or any(character not in "0123456789abcdef" for character in artifact_manifest_sha256)
        or not isinstance(rollout_id, str)
        or len(rollout_id) != 32
        or rollout_id != rollout_id.lower()
        or any(character not in "0123456789abcdef" for character in rollout_id)
    ):
        raise RuntimeError("generation attempt runtime admission refresh plan is invalid")
    return _RuntimeAdmissionRefreshPlan(
        provider_group_version_before_refresh=provider_group_version,
        artifact_manifest_sha256=artifact_manifest_sha256,
        rollout_id=rollout_id,
    )


def _record_runtime_admission_refresh_plan(
    attempt: GenerationAttempt,
    plan: _RuntimeAdmissionRefreshPlan,
) -> None:
    metadata = dict(attempt.request_metadata)
    metadata[_RUNTIME_ADMISSION_REFRESH_PLAN_METADATA_KEY] = {
        "version": _RUNTIME_ADMISSION_METADATA_VERSION,
        "provider_group_version_before_refresh": (plan.provider_group_version_before_refresh),
        "artifact_manifest_sha256": plan.artifact_manifest_sha256,
        "rollout_id": plan.rollout_id,
    }
    attempt.request_metadata = metadata
    attempt.lock_version += 1


async def _runtime_admission_demand_attempts(
    session: AsyncSession,
    *,
    salad_deployment_id: UUID,
    excluding_attempt_id: UUID,
) -> tuple[GenerationAttempt, ...]:
    return tuple(
        (
            await session.scalars(
                select(GenerationAttempt)
                .join(GenerationJob, GenerationJob.id == GenerationAttempt.job_id)
                .join(
                    ReleaseVersion,
                    ReleaseVersion.id == GenerationJob.release_version_id,
                )
                .join(Release, Release.id == ReleaseVersion.release_id)
                .join(
                    OutboxEvent,
                    and_(
                        OutboxEvent.aggregate_id == GenerationAttempt.id,
                        OutboxEvent.topic == SALAD_JOB_SUBMIT_TOPIC,
                        OutboxEvent.aggregate_type == GENERATION_ATTEMPT_AGGREGATE,
                    ),
                )
                .where(
                    GenerationAttempt.salad_deployment_id == salad_deployment_id,
                    GenerationAttempt.id != excluding_attempt_id,
                    GenerationAttempt.provider == "salad",
                    GenerationAttempt.state == GenerationAttemptState.CREATED,
                    GenerationJob.state == GenerationState.CLAIMED,
                    GenerationJob.attempt_count == GenerationAttempt.attempt_no,
                    Release.phase.in_((ReleasePhase.READY, ReleasePhase.GENERATING)),
                    Release.health == ResourceHealth.HEALTHY,
                    Release.current_version_no == ReleaseVersion.version_no,
                    OutboxEvent.attempts < OutboxEvent.max_attempts,
                    OutboxEvent.status.in_((OutboxStatus.PENDING, OutboxStatus.PROCESSING)),
                    ~exists(
                        select(AuditEvent.id).where(
                            AuditEvent.resource_type == "release",
                            AuditEvent.resource_id == Release.id,
                            AuditEvent.action == GENERATION_STOP_REQUESTED_ACTION,
                        )
                    ),
                )
                .order_by(GenerationAttempt.created_at, GenerationAttempt.id)
            )
        ).all()
    )


async def _pending_runtime_admission_target(
    session: AsyncSession,
    *,
    salad_deployment_id: UUID,
    excluding_attempt_id: UUID,
) -> _RuntimeAdmissionTarget | None:
    attempts = await _runtime_admission_demand_attempts(
        session,
        salad_deployment_id=salad_deployment_id,
        excluding_attempt_id=excluding_attempt_id,
    )
    targets = tuple(
        target for attempt in attempts if (target := _runtime_admission_target(attempt)) is not None
    )
    return _coalesced_runtime_admission_target(
        targets,
        conflict_error="deployment has conflicting runtime admission targets",
    )


async def _pending_runtime_admission_refresh_plan(
    session: AsyncSession,
    *,
    salad_deployment_id: UUID,
    excluding_attempt_id: UUID,
) -> _RuntimeAdmissionRefreshPlan | None:
    attempts = await _runtime_admission_demand_attempts(
        session,
        salad_deployment_id=salad_deployment_id,
        excluding_attempt_id=excluding_attempt_id,
    )
    plans = tuple(
        plan
        for attempt in attempts
        if (plan := _runtime_admission_refresh_plan(attempt)) is not None
    )
    if not plans:
        return None
    first = plans[0]
    if any(plan != first for plan in plans[1:]):
        raise RuntimeError("deployment has conflicting runtime admission refresh plans")
    return first


async def _runtime_refresh_blocking_attempts(
    session: AsyncSession,
    *,
    salad_deployment_id: UUID,
) -> tuple[GenerationAttempt, ...]:
    """Return work that makes a deployment-wide runtime refresh unsafe.

    Remote and ambiguous attempt states always win over a stale parent lifecycle.
    The sole row that can be ignored is an inconsistent SUBMITTING attempt whose
    parent is terminal and which carries none of the durable submission markers
    written before the provider request can begin.
    """

    return tuple(
        (
            await session.scalars(
                select(GenerationAttempt)
                .join(GenerationJob, GenerationJob.id == GenerationAttempt.job_id)
                .where(
                    GenerationAttempt.salad_deployment_id == salad_deployment_id,
                    GenerationAttempt.provider == "salad",
                    GenerationAttempt.state.in_(_RUNTIME_REFRESH_BLOCKING_ATTEMPT_STATES),
                    or_(
                        GenerationJob.state.not_in(_TERMINAL_GENERATION_JOB_STATES),
                        GenerationAttempt.state.in_(_RUNTIME_REFRESH_REMOTE_OR_AMBIGUOUS_STATES),
                        and_(
                            GenerationAttempt.state == GenerationAttemptState.SUBMITTING,
                            or_(
                                GenerationAttempt.provider_external_id.is_not(None),
                                GenerationAttempt.submit_started_at.is_not(None),
                                GenerationAttempt.submitted_at.is_not(None),
                                GenerationAttempt.started_at.is_not(None),
                                GenerationAttempt.last_observed_at.is_not(None),
                                GenerationAttempt.unknown_since.is_not(None),
                                GenerationAttempt.provider_state.is_not(None),
                                GenerationAttempt.response_metadata.is_not(None),
                                GenerationAttempt.cost_reservation_microusd > 0,
                                GenerationAttempt.reservation_released_at.is_not(None),
                            ),
                        ),
                    ),
                )
                .order_by(GenerationAttempt.created_at, GenerationAttempt.id)
            )
        ).all()
    )


async def _runtime_refresh_blocking_attempt_id(
    session: AsyncSession,
    *,
    salad_deployment_id: UUID,
) -> UUID | None:
    attempts = await _runtime_refresh_blocking_attempts(
        session,
        salad_deployment_id=salad_deployment_id,
    )
    return attempts[0].id if attempts else None


def _active_runtime_admission_target(
    attempts: Sequence[GenerationAttempt],
) -> _RuntimeAdmissionTarget | None:
    if not attempts:
        return None
    targets: list[_RuntimeAdmissionTarget] = []
    for attempt in attempts:
        target = _runtime_admission_target(attempt)
        if target is None:
            raise RuntimeError("active generation attempt is missing runtime admission metadata")
        targets.append(target)
    return _coalesced_runtime_admission_target(
        targets,
        conflict_error="active generation attempts have conflicting runtime admissions",
    )


def _coalesced_runtime_admission_target(
    targets: Sequence[_RuntimeAdmissionTarget],
    *,
    conflict_error: str,
) -> _RuntimeAdmissionTarget | None:
    if not targets:
        return None
    first = targets[0]
    if any(
        target.artifact_manifest_sha256 != first.artifact_manifest_sha256
        or target.rollout_id != first.rollout_id
        for target in targets[1:]
    ):
        raise RuntimeError(conflict_error)
    provider_group_version = max(target.provider_group_version for target in targets)
    candidate_instance_ids = {
        target.worker_instance_id
        for target in targets
        if target.provider_group_version == provider_group_version
        and target.worker_instance_id is not None
    }
    worker_instance_id = (
        next(iter(candidate_instance_ids)) if len(candidate_instance_ids) == 1 else None
    )
    return _RuntimeAdmissionTarget(
        provider_group_version=provider_group_version,
        artifact_manifest_sha256=first.artifact_manifest_sha256,
        rollout_id=first.rollout_id,
        worker_instance_id=worker_instance_id,
    )


def _required_lora_sha256s(parameters: Mapping[str, object]) -> frozenset[str]:
    raw_loras = parameters.get("loras")
    if not isinstance(raw_loras, list):
        raise RuntimeError("generation LoRA parameters are invalid")
    hashes: set[str] = set()
    for raw_lora in raw_loras:
        if not isinstance(raw_lora, dict):
            raise RuntimeError("generation LoRA parameters are invalid")
        sha256 = raw_lora.get("sha256")
        if (
            not isinstance(sha256, str)
            or len(sha256) != 64
            or sha256 != sha256.lower()
            or any(character not in "0123456789abcdef" for character in sha256)
        ):
            raise RuntimeError("generation LoRA identity is invalid")
        hashes.add(sha256)
    return frozenset(hashes)


def _required_checkpoint_sha256(parameters: Mapping[str, object]) -> str:
    raw_checkpoint = parameters.get("checkpoint")
    if not isinstance(raw_checkpoint, dict):
        raise RuntimeError("generation primary model parameters are invalid")
    sha256 = raw_checkpoint.get("sha256")
    if (
        not isinstance(sha256, str)
        or len(sha256) != 64
        or sha256 != sha256.lower()
        or any(character not in "0123456789abcdef" for character in sha256)
    ):
        raise RuntimeError("generation primary model identity is invalid")
    return sha256


def _resident_managed_lora_sha256s(value: object) -> frozenset[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or any(
        not isinstance(item, str)
        or len(item) != 64
        or item != item.lower()
        or any(character not in "0123456789abcdef" for character in item)
        for item in value
    ):
        raise RuntimeError("stored worker LoRA manifest identity is invalid")
    if len(set(value)) != len(value) or value != sorted(value):
        raise RuntimeError("stored worker LoRA manifest identity is not canonical")
    return frozenset(value)


def salad_deployment_config_from_settings(settings: Settings) -> SaladDeploymentConfig:
    """Build the immutable, secret-free Salad deployment intent."""

    required_names = (
        settings.salad_organization,
        settings.salad_project,
        settings.salad_queue_name,
        settings.salad_container_group_name,
        settings.salad_worker_image,
    )
    if (
        not settings.salad_enabled
        or not settings.gpu_allocation_enabled
        or any(value is None for value in required_names)
        or not settings.salad_gpu_class_ids
    ):
        raise ValueError("validated Salad GPU bootstrap settings are incomplete")

    organization, project, queue, container_group, worker_image = required_names
    assert organization is not None
    assert project is not None
    assert queue is not None
    assert container_group is not None
    assert worker_image is not None

    runtime_bindings = configured_runtime_binding_references(settings)
    provider_configuration: dict[str, JSONValue] = {
        "container": {
            "resources": {
                "cpu": settings.salad_container_cpu,
                "memory": settings.salad_container_memory_mb,
                "storage_amount": settings.salad_container_storage_bytes,
                "gpu_classes": [str(gpu_class_id) for gpu_class_id in settings.salad_gpu_class_ids],
            },
            "image_caching": True,
            "priority": settings.salad_container_priority.value,
        },
        "replicas": 0,
        "queue_connection": {},
        # SaladCloud supports a minimum 15-second queue polling period. Use it
        # so scale-to-zero workers notice the first queued image job as soon as
        # the provider allows, without keeping a GPU replica running while idle.
        "queue_autoscaler": {"polling_period": 15},
        "runtime_bindings": [
            {"name": name, "reference": reference} for name, reference in runtime_bindings.items()
        ],
    }
    return SaladDeploymentConfig(
        organization_name=organization,
        project_name=project,
        queue_name=queue,
        container_group_name=container_group,
        worker_image_digest=worker_image,
        max_hourly_cost_microusd=int(settings.salad_max_hourly_cost_usd * 1_000_000),
        provider_configuration=provider_configuration,
        min_replicas=0,
        max_replicas=settings.salad_max_replicas,
        # This is the provider's per-replica autoscaling target, not the
        # controller's bounded prefetch runway. One queued job should be enough
        # to keep the single allowed replica allocated.
        desired_queue_length=1,
        purpose=SaladDeploymentPurpose.IMAGE,
    )


class RuntimeStatus(StrEnum):
    STARTING = "starting"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    STOPPED = "stopped"


@dataclass(frozen=True)
class LoopSpec:
    name: str
    cycle: LoopCycle
    idle_interval_seconds: float
    timeout_seconds: float
    requires_initial_success_for_readiness: bool = True

    def __post_init__(self) -> None:
        if not self.name or len(self.name) > 100:
            raise ValueError("controller loop name is invalid")
        if self.idle_interval_seconds <= 0:
            raise ValueError("controller loop interval must be positive")
        if self.timeout_seconds <= 0:
            raise ValueError("controller loop timeout must be positive")


@dataclass(frozen=True)
class LoopSnapshot:
    name: str
    task_alive: bool
    iterations: int
    consecutive_failures: int
    last_success_at: datetime | None
    last_failure_at: datetime | None
    last_error_type: str | None
    stale: bool


@dataclass(frozen=True)
class ControllerRuntimeSnapshot:
    instance_id: str
    status: RuntimeStatus
    ready: bool
    started_at: datetime | None
    loops: tuple[LoopSnapshot, ...]
    live: bool

    @property
    def failed_loops(self) -> tuple[str, ...]:
        return tuple(
            loop.name
            for loop in self.loops
            if not loop.task_alive or loop.consecutive_failures > 0 or loop.stale
        )


@dataclass
class _LoopState:
    iterations: int = 0
    consecutive_failures: int = 0
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    last_error_type: str | None = None
    last_completion_monotonic: float | None = None


@dataclass
class _SubmissionProgress:
    provider_post_started: bool = False

    def mark_provider_post_started(self) -> None:
        self.provider_post_started = True


class ControllerRuntime:
    """Supervise bounded controller loops without allowing silent task death."""

    def __init__(
        self,
        *,
        instance_id: str,
        loops: Sequence[LoopSpec],
        startup: StartupHook | None = None,
        error_backoff_max_seconds: float = 60,
        shutdown_grace_seconds: float = 30,
        shutdown_cancel_seconds: float = 5,
        readiness_failure_threshold: int = 3,
        liveness_failure_threshold: int = 10,
        stale_after_seconds: float = 900,
        jitter: JitterSource | None = None,
    ) -> None:
        if not instance_id or len(instance_id) > 120:
            raise ValueError("controller instance ID is invalid")
        if error_backoff_max_seconds <= 0:
            raise ValueError("controller error backoff must be positive")
        if shutdown_grace_seconds <= 0:
            raise ValueError("controller shutdown grace must be positive")
        if shutdown_cancel_seconds <= 0:
            raise ValueError("controller shutdown cancellation timeout must be positive")
        if readiness_failure_threshold <= 0:
            raise ValueError("controller readiness failure threshold must be positive")
        if liveness_failure_threshold < readiness_failure_threshold:
            raise ValueError(
                "controller liveness failure threshold cannot be lower than readiness threshold"
            )
        if stale_after_seconds <= 0:
            raise ValueError("controller loop staleness threshold must be positive")
        maximum_completion_interval = (
            max(
                (
                    loop.timeout_seconds
                    + (
                        _MAX_DELAY_JITTER_MULTIPLIER
                        * max(loop.idle_interval_seconds, error_backoff_max_seconds)
                    )
                )
                for loop in loops
            )
            if loops
            else 0
        )
        if stale_after_seconds <= maximum_completion_interval:
            raise ValueError(
                "controller loop staleness threshold must exceed every loop timeout "
                "plus its maximum jittered delay"
            )
        names = [loop.name for loop in loops]
        if len(names) != len(set(names)):
            raise ValueError("controller loop names must be unique")

        self.instance_id = instance_id
        self._loop_specs = tuple(loops)
        self._startup = startup
        self._error_backoff_max_seconds = error_backoff_max_seconds
        self._shutdown_grace_seconds = shutdown_grace_seconds
        self._shutdown_cancel_seconds = shutdown_cancel_seconds
        self._readiness_failure_threshold = readiness_failure_threshold
        self._liveness_failure_threshold = liveness_failure_threshold
        self._stale_after_seconds = stale_after_seconds
        system_random = random.SystemRandom()
        self._jitter = jitter or system_random.random
        self._stop_event = asyncio.Event()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._states = {loop.name: _LoopState() for loop in self._loop_specs}
        self._started_at: datetime | None = None
        self._started_monotonic: float | None = None
        self._stopping = False
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        if any(not task.done() for task in self._tasks.values()):
            raise RuntimeError("controller runtime has loops left over from an incomplete shutdown")
        self._stop_event.clear()
        self._stopping = False
        if self._startup is not None:
            await self._startup()
        self._started_at = datetime.now(UTC)
        self._started_monotonic = monotonic()
        self._states = {loop.name: _LoopState() for loop in self._loop_specs}
        self._tasks = {}
        self._started = True
        for spec in self._loop_specs:
            task = asyncio.create_task(
                self._run_loop(spec),
                name=f"controller:{spec.name}:{self.instance_id}",
            )
            task.add_done_callback(partial(self._task_done, spec.name))
            self._tasks[spec.name] = task
        logger.info(
            "controller_runtime_started",
            controller_instance_id=self.instance_id,
            loop_count=len(self._loop_specs),
        )

    async def stop(self) -> None:
        if not self._started and not any(not task.done() for task in self._tasks.values()):
            return
        self._stopping = True
        self._stop_event.set()
        cleanup_task = asyncio.create_task(
            self._stop_tasks(),
            name=f"controller:shutdown:{self.instance_id}",
        )
        caller_cancelled = False
        lingering: tuple[str, ...] = ()
        try:
            while True:
                try:
                    lingering = await asyncio.shield(cleanup_task)
                    break
                except asyncio.CancelledError:
                    if cleanup_task.done():
                        # This is cancellation of the cleanup task itself rather
                        # than its caller; propagate it instead of spinning.
                        await cleanup_task
                        raise
                    current_task = asyncio.current_task()
                    if current_task is not None:
                        current_task.uncancel()
                    caller_cancelled = True
                    # The caller may be cancelled during ASGI teardown. The loop
                    # cleanup remains shielded and has its own hard deadlines.
        finally:
            self._started = False
            self._stopping = False
        if lingering:
            logger.critical(
                "controller_runtime_shutdown_incomplete",
                controller_instance_id=self.instance_id,
                lingering_loops=lingering,
                cancellation_timeout_seconds=self._shutdown_cancel_seconds,
            )
        logger.info(
            "controller_runtime_stopped",
            controller_instance_id=self.instance_id,
            lingering_loop_count=len(lingering),
        )
        if caller_cancelled:
            raise asyncio.CancelledError

    async def _stop_tasks(self) -> tuple[str, ...]:
        tasks = tuple(self._tasks.values())
        if not tasks:
            return ()
        completed, pending = await asyncio.wait(
            tasks,
            timeout=self._shutdown_grace_seconds,
        )
        for task in pending:
            task.cancel()
        if pending:
            cancelled, lingering = await asyncio.wait(
                pending,
                timeout=self._shutdown_cancel_seconds,
            )
            completed.update(cancelled)
        else:
            lingering = set()
        if completed:
            await asyncio.gather(*completed, return_exceptions=True)
        for task in lingering:
            # Reassert cancellation before detaching. asyncio cannot forcibly
            # terminate a coroutine that deliberately suppresses cancellation.
            task.cancel()
        return tuple(sorted(name for name, task in self._tasks.items() if task in lingering))

    def snapshot(self) -> ControllerRuntimeSnapshot:
        now_monotonic = monotonic()
        freshness_baseline = self._started_monotonic
        loops = tuple(
            LoopSnapshot(
                name=spec.name,
                task_alive=((task := self._tasks.get(spec.name)) is not None and not task.done()),
                iterations=self._states[spec.name].iterations,
                consecutive_failures=self._states[spec.name].consecutive_failures,
                last_success_at=self._states[spec.name].last_success_at,
                last_failure_at=self._states[spec.name].last_failure_at,
                last_error_type=self._states[spec.name].last_error_type,
                stale=self._is_stale(
                    self._states[spec.name],
                    now_monotonic=now_monotonic,
                    freshness_baseline=freshness_baseline,
                ),
            )
            for spec in self._loop_specs
        )
        all_alive = all(loop.task_alive for loop in loops)
        all_initialized = all(
            loop.last_success_at is not None or not spec.requires_initial_success_for_readiness
            for spec, loop in zip(self._loop_specs, loops, strict=True)
        )
        readiness_failed = any(
            loop.stale or loop.consecutive_failures >= self._readiness_failure_threshold
            for loop in loops
        )
        liveness_failed = any(
            loop.stale or loop.consecutive_failures >= self._liveness_failure_threshold
            for loop in loops
        )
        ready = (
            self._started
            and not self._stopping
            and all_alive
            and all_initialized
            and not readiness_failed
        )
        live = self._started and not self._stopping and all_alive and not liveness_failed
        if self._stopping:
            status = RuntimeStatus.STOPPING
        elif not self._started:
            status = RuntimeStatus.STOPPED
        elif any(
            not loop.task_alive or loop.consecutive_failures > 0 or loop.stale for loop in loops
        ):
            status = RuntimeStatus.DEGRADED
        elif not all_initialized:
            status = RuntimeStatus.STARTING
        else:
            status = RuntimeStatus.HEALTHY
        return ControllerRuntimeSnapshot(
            instance_id=self.instance_id,
            status=status,
            ready=ready,
            started_at=self._started_at,
            loops=loops,
            live=live,
        )

    async def _run_loop(self, spec: LoopSpec) -> None:
        state = self._states[spec.name]
        while not self._stop_event.is_set():
            worked = False
            try:
                async with asyncio.timeout(spec.timeout_seconds):
                    worked = await spec.cycle()
            except TimeoutError:
                self._record_failure(state, "TimeoutError")
                logger.error(
                    "controller_loop_timed_out",
                    controller_instance_id=self.instance_id,
                    loop=spec.name,
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._record_failure(state, type(error).__name__)
                logger.exception(
                    "controller_loop_failed",
                    controller_instance_id=self.instance_id,
                    loop=spec.name,
                    error_type=type(error).__name__,
                )
            else:
                state.iterations += 1
                state.consecutive_failures = 0
                state.last_success_at = datetime.now(UTC)
                state.last_error_type = None
                state.last_completion_monotonic = monotonic()

            if self._stop_event.is_set():
                return
            if state.consecutive_failures:
                base_delay = min(
                    spec.idle_interval_seconds * (2 ** min(state.consecutive_failures - 1, 8)),
                    self._error_backoff_max_seconds,
                )
            elif worked:
                await asyncio.sleep(0)
                continue
            else:
                base_delay = spec.idle_interval_seconds
            delay = base_delay * (0.8 + (0.4 * self._bounded_jitter()))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except TimeoutError:
                pass

    def _record_failure(self, state: _LoopState, error_type: str) -> None:
        state.iterations += 1
        state.consecutive_failures += 1
        state.last_failure_at = datetime.now(UTC)
        state.last_error_type = error_type
        state.last_completion_monotonic = monotonic()

    def _is_stale(
        self,
        state: _LoopState,
        *,
        now_monotonic: float,
        freshness_baseline: float | None,
    ) -> bool:
        if not self._started or freshness_baseline is None:
            return False
        last_completion = state.last_completion_monotonic or freshness_baseline
        return now_monotonic - last_completion > self._stale_after_seconds

    def _bounded_jitter(self) -> float:
        return min(max(self._jitter(), 0.0), 1.0)

    def _task_done(self, loop_name: str, task: asyncio.Task[None]) -> None:
        if task.cancelled() or self._stopping or self._stop_event.is_set():
            return
        error = task.exception()
        error_type = type(error).__name__ if error is not None else "UnexpectedExit"
        self._record_failure(self._states[loop_name], error_type)
        logger.error(
            "controller_loop_exited",
            controller_instance_id=self.instance_id,
            loop=loop_name,
            error_type=error_type,
        )


class ControllerWorkloads:
    """One bounded unit of durable work for each controller loop."""

    def __init__(
        self,
        *,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
        instance_id: str,
        salad_client: SaladClient | None,
        object_store: ObjectStore | None,
        runpod_client: RunPodProvider | None = None,
        secret_resolver: RuntimeSecretResolver | None = None,
        x_oauth_provider: XOAuthProvider | None = None,
        mega_client: MegaSetDeliveryClient | None = None,
        semantic_vlm_client: SemanticVlmClient | None = None,
        patreon_driver: PatreonPublicationDriver | None = None,
        model_artifact_store: ModelArtifactStore | None = None,
        civitai_client: CivitaiClient | None = None,
    ) -> None:
        self.settings = settings
        self.sessions = sessions
        self.instance_id = instance_id
        self.salad_client = salad_client
        self.runpod_client = runpod_client
        self.object_store = object_store
        self.secret_resolver = secret_resolver
        self.x_oauth_provider = x_oauth_provider
        self.mega_client = mega_client
        self.semantic_vlm_client = semantic_vlm_client
        self.patreon_driver = patreon_driver
        self.i2v_runtime = (
            I2VRunPodRuntime(
                config=i2v_runtime_config_from_settings(settings),
                sessions=sessions,
                runpod_client=runpod_client,
                input_builder=I2VRunPodGrantBuilder(
                    store=object_store,
                    model_store=model_artifact_store.store,
                    expires_in=settings.i2v_object_grant_ttl_seconds,
                    model_objects=i2v_worker_model_objects(settings),
                    output_prefix=settings.i2v_output_prefix,
                ),
            )
            if settings.i2v_enabled
            and settings.i2v_runpod_enabled
            and runpod_client is not None
            and object_store is not None
            and model_artifact_store is not None
            else (
                I2VRuntime(
                    config=i2v_salad_runtime_config_from_settings(settings),
                    sessions=sessions,
                    salad_client=salad_client,
                    worker_id=I2V_SINGLETON_WORKER_ID,
                    input_builder=I2VSignedGrantBuilder(
                        store=object_store,
                        expires_in=settings.i2v_object_grant_ttl_seconds,
                        output_prefix=settings.i2v_output_prefix,
                        model_store=model_artifact_store.store if model_artifact_store else None,
                        sessions=sessions,
                    ),
                    environment_provider=I2VRuntimeEnvironment(
                        settings=settings,
                        resolver=secret_resolver,
                    ),
                )
                if settings.i2v_enabled
                and not settings.i2v_runpod_enabled
                and salad_client is not None
                and object_store is not None
                and secret_resolver is not None
                else None
            )
        )
        if settings.i2v_enabled and self.i2v_runtime is None:
            raise RuntimeError("validated I2V runtime dependencies are unavailable")
        self.lora_runtime = (
            LoraRuntime(
                settings=settings,
                sessions=sessions,
                store=model_artifact_store,
                civitai=civitai_client,
                worker_id=f"{instance_id}:lora-manager",
            )
            if settings.lora_manager_enabled
            and model_artifact_store is not None
            and civitai_client is not None
            else None
        )
        if settings.lora_manager_enabled and self.lora_runtime is None:
            raise RuntimeError("validated LoRA runtime dependencies are unavailable")
        self._next_attempt_reconciliation: dict[UUID, float] = {}
        self._generation_stop_settlement_cursor: UUID | None = None

    async def _effective_artifact_manifest(
        self,
        session: AsyncSession,
        *,
        required_checkpoint_sha256: str,
        required_lora_sha256s: Sequence[str] = (),
    ) -> EffectiveArtifactManifest:
        return await effective_artifact_manifest_from_settings(
            session,
            settings=self.settings,
            required_checkpoint_sha256=required_checkpoint_sha256,
            required_lora_sha256s=required_lora_sha256s,
        )

    @staticmethod
    def _manifest_environment(
        effective: EffectiveArtifactManifest,
        *,
        runtime_admission_id: str | None = None,
    ) -> dict[str, str]:
        environment = {
            WORKER_MODEL_MANIFEST_JSON_BINDING: effective.manifest_json,
            WORKER_MODEL_MANIFEST_SHA256_BINDING: effective.sha256,
        }
        if runtime_admission_id is not None:
            environment[WORKER_RUNTIME_ADMISSION_ID_BINDING] = runtime_admission_id
        return environment

    async def initialize(self) -> None:
        if self.salad_client is None:
            return
        async with self.sessions() as session:
            now = datetime.now(UTC)
            await ensure_budget_guard(
                session,
                provider="salad",
                daily_limit_usd=self.settings.salad_daily_budget_usd,
                monthly_limit_usd=self.settings.salad_monthly_budget_usd,
            )
            budget_guard = await self._lock_budget_guard(session)
            if self.settings.salad_enabled and self.settings.gpu_allocation_enabled:
                await create_deployment_version(
                    session,
                    salad_deployment_config_from_settings(self.settings),
                    actor=self._worker_id("bootstrap"),
                    now=now,
                    replace_stopped_replay_reasons=(
                        frozenset({"gpu_allocation_disabled"})
                        if budget_guard is not None and budget_guard.state == BudgetState.OPEN
                        else frozenset()
                    ),
                )
            else:
                await self._disable_gpu_allocations(session, now=now)
            await self._retire_legacy_video_allocations(session, now=now)
            await session.commit()

    async def budget_once(self) -> bool:
        if self.salad_client is None:
            return False
        async with self.sessions() as session:
            await ensure_budget_guard(
                session,
                provider="salad",
                daily_limit_usd=self.settings.salad_daily_budget_usd,
                monthly_limit_usd=self.settings.salad_monthly_budget_usd,
            )
            await session.commit()
        return False

    async def i2v_once(self) -> bool:
        if self.i2v_runtime is None:
            return False
        return await self.i2v_runtime.cycle_once()

    async def lora_import_once(self) -> bool:
        if self.lora_runtime is None:
            return False
        return await self.lora_runtime.import_once()

    async def lora_lifecycle_once(self) -> bool:
        if self.lora_runtime is None:
            return False
        return await self.lora_runtime.lifecycle_once()

    async def deployment_once(self) -> bool:
        if self.salad_client is None:
            return False
        selected_id: UUID | None = None

        async def operation() -> bool:
            nonlocal selected_id
            now = datetime.now(UTC)
            remote_complete = and_(
                SaladDeployment.provider_queue_id.is_not(None),
                SaladDeployment.provider_container_group_id.is_not(None),
            )
            due = or_(
                SaladDeployment.reconcile_after.is_(None),
                SaladDeployment.reconcile_after <= now,
            )
            reconcilable = and_(
                SaladDeployment.state.in_(_DEPLOYMENT_WORK_STATES),
                remote_complete,
            )
            stoppable = and_(
                SaladDeployment.desired_state == DesiredDeploymentState.STOPPED,
                SaladDeployment.state.in_(_DEPLOYMENT_WORK_STATES),
                SaladDeployment.stopped_at.is_(None),
            )
            predicates = [reconcilable, stoppable]
            if self.settings.gpu_allocation_enabled:
                predicates.append(
                    and_(
                        SaladDeployment.state.in_(_DEPLOYMENT_WORK_STATES),
                        SaladDeployment.desired_state == DesiredDeploymentState.ACTIVE,
                        ~remote_complete,
                    )
                )

            async with self.sessions() as session:
                await self._lock_budget_guard(session)
                disabled_count = await self._disable_gpu_allocations(session, now=now)
                retired_video_count = await self._retire_legacy_video_allocations(
                    session,
                    now=now,
                )
                deployment = await session.scalar(
                    select(SaladDeployment)
                    .where(due, or_(*predicates))
                    .order_by(
                        SaladDeployment.reconcile_after,
                        SaladDeployment.version_no,
                    )
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                if deployment is None:
                    if disabled_count or retired_video_count:
                        await session.commit()
                        return True
                    await session.rollback()
                    return False
                selected_id = deployment.id
                if (
                    deployment.provider_queue_id is not None
                    and deployment.provider_container_group_id is not None
                ):
                    await reconcile_deployment(
                        session,
                        deployment_id=deployment.id,
                        client=self.salad_client,  # type: ignore[arg-type]
                        now=now,
                        billing_observation_clock=lambda: datetime.now(UTC),
                    )
                else:
                    await provision_deployment_step(
                        session,
                        deployment_id=deployment.id,
                        client=self.salad_client,  # type: ignore[arg-type]
                        secret_resolver=self.secret_resolver,
                        now=now,
                        billing_observation_clock=lambda: datetime.now(UTC),
                    )
                from gen_automation.services.studio import slow_pull
                from gen_automation.services.studio_rescue import rescue_pull

                candidate = (
                    self.settings.gpu_allocation_enabled
                    and deployment.purpose == "image"
                    and slow_pull(deployment.studio_observation or {}, datetime.now(UTC))
                )
                await session.commit()
                if candidate and self.salad_client is not None:
                    await rescue_pull(session, self.salad_client, selected_id)
                return True

        try:
            async with asyncio.timeout(self.settings.background_deployment_timeout_seconds):
                return await operation()
        except asyncio.CancelledError:
            if selected_id is not None:
                await self._mark_deployment_unknown(
                    selected_id,
                    error_code="controller_shutdown_during_provider_operation",
                )
            raise
        except TimeoutError:
            if selected_id is not None:
                await self._mark_deployment_unknown(
                    selected_id,
                    error_code="controller_provider_operation_timed_out",
                )
            raise
        except Exception:
            if selected_id is not None:
                await self._mark_deployment_unknown(
                    selected_id,
                    error_code="controller_provider_operation_failed",
                )
            raise

    async def _retire_legacy_video_allocations(
        self,
        session: AsyncSession,
        *,
        now: datetime,
    ) -> int:
        """Keep every deployment from the removed video subsystem stopped."""

        deployments = list(
            (
                await session.scalars(
                    select(SaladDeployment)
                    .where(
                        SaladDeployment.purpose == SaladDeploymentPurpose.VIDEO,
                        SaladDeployment.desired_state != DesiredDeploymentState.STOPPED,
                    )
                    .order_by(SaladDeployment.version_no)
                    .with_for_update()
                )
            ).all()
        )
        for deployment in deployments:
            previous_desired_state = deployment.desired_state
            deployment.desired_state = DesiredDeploymentState.STOPPED
            deployment.administrative_stop_reason = "legacy_video_retired"
            deployment.reconcile_after = now
            deployment.last_error_code = "legacy_video_retired"
            deployment.last_error_detail = (
                "The retired video subsystem may not allocate provider capacity."
            )
            deployment.lock_version += 1
            session.add(
                AuditEvent(
                    actor=self._worker_id("legacy-video-retirement"),
                    action="salad_deployment.legacy_video_retired",
                    resource_type="salad_deployment",
                    resource_id=deployment.id,
                    correlation_id=f"salad-deployment:{deployment.id}",
                    detail={"previous_desired_state": previous_desired_state.value},
                    occurred_at=now,
                )
            )
        await session.flush()
        return len(deployments)

    async def dispatch_once(self) -> bool:
        if self.salad_client is None or not self.settings.gpu_allocation_enabled:
            return False
        async with self.sessions() as session:
            deployment_id = await session.scalar(
                select(SaladDeployment.id)
                .where(
                    SaladDeployment.is_current.is_(True),
                    SaladDeployment.purpose == SaladDeploymentPurpose.IMAGE,
                    or_(
                        SaladDeployment.state == SaladDeploymentState.ACTIVE,
                        and_(
                            SaladDeployment.state == SaladDeploymentState.PROVISIONING,
                            SaladDeployment.last_error_code == "provider_start_pending",
                        ),
                        and_(
                            SaladDeployment.state == SaladDeploymentState.DEGRADED,
                            SaladDeployment.last_error_code == "provider_start_stalled",
                        ),
                    ),
                    SaladDeployment.desired_state == DesiredDeploymentState.ACTIVE,
                )
                .limit(1)
            )
            if deployment_id is None:
                await session.rollback()
                return False
            result = await dispatch_generation_jobs(
                session,
                salad_deployment_id=deployment_id,
                gpu_allocation_enabled=True,
                max_inflight=self.settings.salad_max_queued_jobs,
                limit=self.settings.salad_max_queued_jobs,
                actor=self._worker_id("dispatch"),
            )
            return bool(result.dispatched)

    async def experiment_warm_once(self) -> bool:
        """Reconcile bounded warm holds without issuing a separate provider rollout."""

        if self.salad_client is None or not self.settings.gpu_allocation_enabled:
            return False
        now = datetime.now(UTC)
        async with self.sessions() as session:
            await self._lock_budget_guard(session)
            # A newly completed provider job earns the full idle editing window,
            # even when the generation itself lasted longer than the idle TTL.
            touched = await touch_completed_experiment_warm_leases(
                session,
                actor=self._worker_id("experiment-warm"),
                now=now,
            )
            expired = await expire_experiment_warm_leases(
                session,
                actor=self._worker_id("experiment-warm"),
                now=now,
            )
            activated = await activate_ready_experiment_warm_leases(
                session,
                actor=self._worker_id("experiment-warm"),
                now=now,
            )
            ended = await complete_ending_experiment_warm_leases(
                session,
                actor=self._worker_id("experiment-warm"),
                now=now,
            )
            await session.commit()
        housekeeping_worked = bool(touched or expired or activated or ended)

        async with self.sessions() as session:
            candidate_id = await next_starting_experiment_warm_lease_id(
                session,
                now=now,
            )
            await session.rollback()
        if candidate_id is None:
            return housekeeping_worked

        async with self.sessions() as session:
            await self._lock_budget_guard(session)
            deployment_id = await session.scalar(
                select(ExperimentWarmLease.salad_deployment_id).where(
                    ExperimentWarmLease.id == candidate_id
                )
            )
            if deployment_id is None:
                await session.rollback()
                return housekeeping_worked
            deployment = await session.scalar(
                select(SaladDeployment).where(SaladDeployment.id == deployment_id).with_for_update()
            )
            lease = await session.scalar(
                select(ExperimentWarmLease)
                .where(
                    ExperimentWarmLease.id == candidate_id,
                    ExperimentWarmLease.state == ExperimentWarmLeaseState.STARTING,
                    ExperimentWarmLease.provider_version.is_(None),
                    ExperimentWarmLease.hard_expires_at > now,
                )
                .with_for_update()
            )
            if deployment is None or lease is None:
                await session.rollback()
                return housekeeping_worked
            active_attempt_id = await _runtime_refresh_blocking_attempt_id(
                session,
                salad_deployment_id=deployment.id,
            )
            if active_attempt_id is not None:
                await session.rollback()
                return housekeeping_worked
            pending_parameters = await session.scalar(
                select(GenerationJob.parameters)
                .join(GenerationAttempt, GenerationAttempt.job_id == GenerationJob.id)
                .where(
                    GenerationAttempt.salad_deployment_id == deployment.id,
                    GenerationAttempt.state == GenerationAttemptState.CREATED,
                )
                .order_by(GenerationAttempt.created_at, GenerationAttempt.id)
                .limit(1)
            )
            if pending_parameters is None and await has_dispatchable_generation_job(
                session,
                scheduled_at=now,
            ):
                await session.rollback()
                return housekeeping_worked
            required_lora_sha256s = (
                _required_lora_sha256s(pending_parameters)
                if pending_parameters is not None
                else frozenset(lease.requested_lora_sha256s or ())
            )
            required_checkpoint_sha256 = (
                _required_checkpoint_sha256(pending_parameters)
                if pending_parameters is not None
                else (
                    lease.requested_checkpoint_sha256
                    or default_checkpoint_sha256_from_settings(self.settings)
                )
            )
            effective_manifest = await self._effective_artifact_manifest(
                session,
                required_checkpoint_sha256=required_checkpoint_sha256,
                required_lora_sha256s=tuple(sorted(required_lora_sha256s)),
            )
            warm_preflight = await preflight_container_group_runtime_refresh(
                deployment,
                self.salad_client,
            )
            warm_runtime_admission_id = uuid4().hex
            refreshed = await refresh_container_group_runtime(
                deployment,
                self.salad_client,
                self.secret_resolver,
                environment_overrides=self._manifest_environment(
                    effective_manifest,
                    runtime_admission_id=warm_runtime_admission_id,
                ),
                expected_provider_version=warm_preflight.version,
                runtime_admission_id=warm_runtime_admission_id,
                effective_min_replicas=1,
            )
            deployment.runtime_artifact_manifest_sha256 = effective_manifest.sha256
            deployment.runtime_managed_lora_sha256s = sorted(
                effective_manifest.managed_lora_sha256s
            )
            mark_experiment_warm_runtime_refreshed_locked(
                session,
                lease,
                provider_version=refreshed.version,
                actor=self._worker_id("experiment-warm"),
                now=now,
            )
            # Require a fresh provider observation after the rollout before the
            # idle timer begins; the previous ready count is now stale.
            deployment.ready_replicas = 0
            deployment.reconcile_after = now
            await session.commit()
        return True

    async def submit_once(self) -> bool:
        if (
            self.salad_client is None
            or not self.settings.gpu_allocation_enabled
            or self.object_store is None
        ):
            return False
        worker_id = self._worker_id("submit")
        async with self.sessions() as session:
            events = await claim_outbox_events(
                session,
                worker_id=worker_id,
                limit=1,
                lease_seconds=self.settings.background_outbox_lease_seconds,
                topics=(SALAD_JOB_SUBMIT_TOPIC,),
            )
        if not events:
            return False
        event = events[0]
        if event.aggregate_type != GENERATION_ATTEMPT_AGGREGATE:
            await self._fail_submit_lease(
                event,
                worker_id=worker_id,
                error_code="invalid_submit_event_contract",
                external_effect=ExternalEffect.DEFINITELY_NOT_STARTED,
                retry_not_before=None,
            )
            return True

        progress = _SubmissionProgress()
        try:
            async with asyncio.timeout(self.settings.background_submit_timeout_seconds):
                result = await self._submit_event(
                    event,
                    progress=progress,
                    durable_runtime_admission_defer=True,
                )
                await self._transition_submit_result(
                    event,
                    result=result,
                    worker_id=worker_id,
                )
        except _RuntimeArtifactManifestBusyError:
            async with self.sessions() as session:
                await defer_unstarted_outbox_event(
                    session,
                    event_id=event.id,
                    worker_id=worker_id,
                    retry_not_before=(
                        datetime.now(UTC)
                        + timedelta(seconds=self.settings.background_retry_delay_seconds)
                    ),
                    reason_code="worker_artifact_manifest_busy",
                )
            logger.info(
                "salad_submission_deferred_for_worker_artifacts",
                salad_generation_attempt_id=str(event.aggregate_id),
            )
        except _RuntimeAdmissionDeferredError:
            logger.info(
                "salad_submission_deferred_for_runtime_admission",
                salad_generation_attempt_id=str(event.aggregate_id),
            )
        except _RuntimeAdmissionPendingError:
            async with self.sessions() as session:
                await defer_unstarted_outbox_event(
                    session,
                    event_id=event.id,
                    worker_id=worker_id,
                    retry_not_before=(
                        datetime.now(UTC)
                        + timedelta(
                            seconds=min(
                                5,
                                max(1, self.settings.background_retry_delay_seconds),
                            )
                        )
                    ),
                    reason_code="worker_runtime_admission_pending",
                )
            logger.info(
                "salad_submission_deferred_for_runtime_admission",
                salad_generation_attempt_id=str(event.aggregate_id),
            )
        except asyncio.CancelledError:
            if progress.provider_post_started:
                await self._fail_submit_lease(
                    event,
                    worker_id=worker_id,
                    error_code="controller_shutdown_during_submission",
                    external_effect=ExternalEffect.MAY_HAVE_STARTED,
                    retry_not_before=None,
                )
            elif not await self._defer_staged_runtime_admission_if_safe(
                event,
                worker_id=worker_id,
                reason_code="worker_runtime_admission_controller_shutdown",
            ):
                await self._resolve_definitely_unstarted_submit(
                    event,
                    worker_id=worker_id,
                    error_code="controller_shutdown_before_submission",
                )
            raise
        except TimeoutError:
            if progress.provider_post_started:
                await self._fail_submit_lease(
                    event,
                    worker_id=worker_id,
                    error_code="controller_submission_timed_out",
                    external_effect=ExternalEffect.MAY_HAVE_STARTED,
                    retry_not_before=None,
                )
            elif not await self._defer_staged_runtime_admission_if_safe(
                event,
                worker_id=worker_id,
                reason_code="worker_runtime_admission_controller_timeout",
            ):
                await self._resolve_definitely_unstarted_submit(
                    event,
                    worker_id=worker_id,
                    error_code="controller_submission_pre_post_timed_out",
                )
            raise
        except Exception:
            if progress.provider_post_started:
                await self._fail_submit_lease(
                    event,
                    worker_id=worker_id,
                    error_code="controller_submission_failed",
                    external_effect=ExternalEffect.MAY_HAVE_STARTED,
                    retry_not_before=None,
                )
            else:
                await self._resolve_definitely_unstarted_submit(
                    event,
                    worker_id=worker_id,
                    error_code="controller_submission_failed_before_post",
                )
            raise
        return True

    async def inbox_once(self) -> bool:
        if self.salad_client is None:
            return False
        worker_id = self._worker_id("inbox")
        async with self.sessions() as session:
            receipts = await claim_salad_webhook_receipts(
                session,
                worker_id=worker_id,
                limit=1,
                lease_seconds=self.settings.background_inbox_lease_seconds,
            )
        if not receipts:
            return False
        receipt = receipts[0]
        try:
            async with asyncio.timeout(self.settings.background_inbox_timeout_seconds):
                async with self.sessions() as session:
                    await process_salad_webhook_receipt(
                        session,
                        receipt_id=receipt.receipt_id,
                        worker_id=worker_id,
                        retry_delay_seconds=self.settings.background_retry_delay_seconds,
                    )
        except asyncio.CancelledError:
            await self._fail_inbox_lease(receipt, worker_id=worker_id)
            raise
        except TimeoutError:
            await self._fail_inbox_lease(receipt, worker_id=worker_id)
            raise
        except Exception:
            await self._fail_inbox_lease(receipt, worker_id=worker_id)
            raise
        return True

    async def reconcile_attempt_once(self) -> bool:
        if self.salad_client is None:
            return False
        now_monotonic = monotonic()
        self._next_attempt_reconciliation = {
            attempt_id: due_at
            for attempt_id, due_at in self._next_attempt_reconciliation.items()
            if due_at > now_monotonic
        }
        suppressed_ids = tuple(self._next_attempt_reconciliation)

        async def operation() -> bool:
            async with self.sessions() as session:
                await self._lock_budget_guard(session)
                stop_requested = exists(
                    select(AuditEvent.id).where(
                        AuditEvent.resource_type == "release",
                        AuditEvent.resource_id == Release.id,
                        AuditEvent.action == GENERATION_STOP_REQUESTED_ACTION,
                    )
                )
                query = (
                    select(GenerationAttempt)
                    .join(GenerationJob, GenerationJob.id == GenerationAttempt.job_id)
                    .join(
                        SaladDeployment,
                        SaladDeployment.id == GenerationAttempt.salad_deployment_id,
                    )
                    .join(
                        ReleaseVersion,
                        ReleaseVersion.id == GenerationJob.release_version_id,
                    )
                    .join(Release, Release.id == ReleaseVersion.release_id)
                    .where(
                        GenerationAttempt.provider == "salad",
                        GenerationAttempt.state.in_(_RECONCILABLE_ATTEMPT_STATES),
                    )
                    .order_by(
                        stop_requested.desc(),
                        and_(
                            SaladDeployment.is_current.is_(False),
                            SaladDeployment.desired_state == DesiredDeploymentState.STOPPED,
                        ).desc(),
                        GenerationAttempt.last_observed_at,
                        GenerationAttempt.created_at,
                        GenerationAttempt.id,
                    )
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                if suppressed_ids:
                    query = query.where(GenerationAttempt.id.not_in(suppressed_ids))
                attempt = await session.scalar(query)
                if attempt is None:
                    await session.rollback()
                    return False
                self._next_attempt_reconciliation[attempt.id] = (
                    monotonic() + self.settings.background_reconciliation_interval_seconds
                )
                await reconcile_generation_attempt(
                    session,
                    self.salad_client,  # type: ignore[arg-type]
                    generation_attempt_id=attempt.id,
                    max_list_pages=(
                        _IMAGE_RECONCILIATION_JOB_SCAN_LIMIT // SALAD_QUEUE_JOB_PAGE_SIZE
                    ),
                    list_page_size=SALAD_QUEUE_JOB_PAGE_SIZE,
                    attempt_watchdog_seconds=self.settings.salad_attempt_watchdog_seconds,
                    output_progress_watchdog_seconds=(
                        self.settings.salad_output_progress_watchdog_seconds
                    ),
                )
                return True

        async with asyncio.timeout(self.settings.background_reconcile_timeout_seconds):
            return await operation()

    async def collection_once(self) -> bool:
        if self.object_store is None:
            return False
        worker_id = self._worker_id("collection")
        async with self.sessions() as session:
            stopped_release_ids = await self._pending_generation_stop_release_ids(
                session,
                limit=_STOP_SETTLEMENT_CANDIDATE_LIMIT,
            )
            await session.rollback()
        for stopped_release_id in stopped_release_ids:
            # Advance the cursor even when this release still has provider work
            # draining. The next cycle starts after it, so an old long-running
            # stop cannot indefinitely hide a later release that is ready.
            self._generation_stop_settlement_cursor = stopped_release_id
            async with self.sessions() as session:
                settlement = await settle_stopped_generation_once(
                    session,
                    release_id=stopped_release_id,
                    actor=worker_id,
                )
            if settlement.settled and not settlement.replayed:
                return True
        async with self.sessions() as session:
            progressive = await collect_next_ready_running_asset(
                session,
                self.object_store,
                worker_id=worker_id,
                max_image_bytes=self.settings.storage_max_image_bytes,
                verification_lease_seconds=(self.settings.storage_verification_lease_seconds),
            )
        if progressive.finalized:
            return True
        async with self.sessions() as session:
            jobs = await claim_collection_jobs(
                session,
                worker_id=worker_id,
                limit=1,
                lease_seconds=self.settings.background_collection_lease_seconds,
            )
        if not jobs:
            return False
        job = jobs[0]
        try:
            async with asyncio.timeout(self.settings.background_collection_timeout_seconds):
                async with self.sessions() as session:
                    await collect_generation_job(
                        session,
                        self.object_store,
                        job_id=job.job_id,
                        worker_id=worker_id,
                        max_image_bytes=self.settings.storage_max_image_bytes,
                        retry_delay_seconds=self.settings.background_retry_delay_seconds,
                        verification_lease_seconds=(
                            self.settings.storage_verification_lease_seconds
                        ),
                        upload_grant_ttl_seconds=(self.settings.worker_upload_grant_ttl_seconds),
                    )
        except asyncio.CancelledError:
            await self._defer_collection_lease(job, worker_id=worker_id)
            raise
        except TimeoutError:
            await self._defer_collection_lease(job, worker_id=worker_id)
            raise
        except Exception:
            await self._defer_collection_lease(job, worker_id=worker_id)
            raise
        return True

    async def manual_review_once(self) -> bool:
        if self.object_store is None or self.settings.quality_scoring_enabled:
            return False
        async with self.sessions() as session:
            version_id = await session.scalar(
                select(ReleaseVersion.id)
                .join(Release, Release.id == ReleaseVersion.release_id)
                .where(
                    Release.phase == ReleasePhase.REVIEWING,
                    Release.current_version_no == ReleaseVersion.version_no,
                    ~exists(
                        select(ScoringRun.id).where(
                            ScoringRun.release_version_id == ReleaseVersion.id,
                            ScoringRun.state == ScoringRunState.COMPLETED,
                        )
                    ),
                )
                .order_by(Release.created_at, Release.id)
                .limit(1)
            )
            if version_id is None:
                await session.rollback()
                return False
            result = await create_manual_review_run(session, release_version_id=version_id)
            return not result.replayed

    async def quality_once(self) -> bool:
        if self.object_store is None or not self.settings.quality_scoring_enabled:
            return False
        result = await run_quality_cycle(
            self.sessions,
            self.object_store,
            worker_id=self._worker_id("quality"),
            config=DEFAULT_QUALITY_CONFIG,
            max_attempts=self.settings.background_quality_max_attempts,
            lease_seconds=self.settings.background_quality_lease_seconds,
            retry_base_seconds=self.settings.background_quality_retry_base_seconds,
            retry_max_seconds=self.settings.background_quality_retry_max_seconds,
            policy=QualityIsolationPolicy(
                wall_timeout_seconds=(self.settings.background_quality_analysis_timeout_seconds),
                memory_limit_bytes=self.settings.background_quality_memory_limit_bytes,
            ),
        )
        return result.did_work

    async def semantic_anatomy_once(self) -> bool:
        client = self.semantic_vlm_client
        revision = self.settings.semantic_anatomy_model_revision
        if (
            self.object_store is None
            or client is None
            or revision is None
            or not self.settings.semantic_anatomy_enabled
        ):
            return False

        async def analyze(
            payload: bytes,
            content_type: str,
            sha256: str,
        ) -> SemanticAssessmentResult:
            return await client.assess(
                payload,
                content_type=content_type,
                asset_sha256=sha256,
            )

        result = await run_semantic_assessment_cycle(
            self.sessions,
            self.object_store,
            worker_id=self._worker_id("semantic-anatomy"),
            profile=SemanticAssessmentProfile(
                model_name=self.settings.semantic_anatomy_model,
                model_revision=revision,
            ),
            analyzer=analyze,
            max_assessments_per_profile=(
                self.settings.semantic_anatomy_max_assessments_per_profile
            ),
            asset_allowlist=self.settings.semantic_anatomy_asset_allowlist,
            max_attempts=self.settings.background_semantic_max_attempts,
            lease_seconds=self.settings.background_semantic_lease_seconds,
            retry_base_seconds=self.settings.background_semantic_retry_base_seconds,
            retry_max_seconds=self.settings.background_semantic_retry_max_seconds,
        )
        reconciled = False
        try:
            async with self.sessions() as session:
                profile_sha256 = SemanticAssessmentProfile(
                    model_name=self.settings.semantic_anatomy_model,
                    model_revision=revision,
                ).profile_sha256
                reconciliation = await reconcile_one_completed_semantic_review(
                    session,
                    profile_sha256=profile_sha256,
                    baseline_threshold_micros=(
                        self.settings.semantic_anatomy_severe_confidence_micros
                    ),
                )
                await session.commit()
                reconciled = reconciliation.did_work
        except Exception as error:
            logger.exception(
                "semantic_review_learning_reconciliation_failed",
                controller_instance_id=self.instance_id,
                error_type=type(error).__name__,
            )
        return result.did_work or reconciled

    async def semantic_learning_once(self) -> bool:
        if not self.settings.semantic_learning_enabled:
            return False
        result = await run_semantic_learning_cycle(
            self.sessions,
            worker_id=self._worker_id("semantic-learning"),
            configured_baseline_threshold_micros=(
                self.settings.semantic_anatomy_severe_confidence_micros
            ),
            lease_seconds=self.settings.background_semantic_learning_lease_seconds,
        )
        return result.did_work

    async def derivative_once(self) -> bool:
        if self.object_store is None or not self.settings.derivative_rendering_enabled:
            return False
        result = await run_derivative_cycle(
            self.sessions,
            self.object_store,
            worker_id=self._worker_id("derivative"),
            lease_seconds=self.settings.background_derivative_lease_seconds,
            retry_base_seconds=(self.settings.background_derivative_retry_base_seconds),
            retry_max_seconds=(self.settings.background_derivative_retry_max_seconds),
            isolation_policy=DerivativeIsolationPolicy(
                wall_timeout_seconds=(self.settings.background_derivative_render_timeout_seconds),
                memory_limit_bytes=(self.settings.background_derivative_memory_limit_bytes),
            ),
        )
        return result.did_work

    async def finished_set_archive_once(self) -> bool:
        if self.object_store is None:
            return False
        result = await run_finished_set_archive_cycle(
            self.sessions,
            self.object_store,
            worker_id=self._worker_id("finished-set-archive"),
            lease_seconds=(self.settings.background_finished_set_archive_lease_seconds),
            retry_base_seconds=(self.settings.background_finished_set_archive_retry_base_seconds),
            retry_max_seconds=(self.settings.background_finished_set_archive_retry_max_seconds),
            max_archive_bytes=(self.settings.background_finished_set_archive_max_archive_bytes),
        )
        return result.did_work

    async def publication_once(self) -> bool:
        if self.object_store is None or not self.settings.publishing_enabled:
            return False
        result = await run_publication_cycle(
            self.sessions,
            self.object_store,
            worker_id=self._worker_id("publication"),
            x_oauth_provider=self.x_oauth_provider,
            expected_x_creator_user_id=self.settings.x_creator_user_id,
            lease_seconds=self.settings.background_publication_lease_seconds,
            retry_base_seconds=self.settings.background_publication_retry_base_seconds,
            retry_max_seconds=self.settings.background_publication_retry_max_seconds,
            max_package_bytes=self.settings.background_publication_max_package_bytes,
            patreon_driver=self.patreon_driver,
            patreon_browser_profile_reference=(self.settings.patreon_browser_profile_reference),
        )
        return result.did_work

    async def mega_delivery_once(self) -> bool:
        if (
            self.object_store is None
            or self.mega_client is None
            or not self.settings.mega_delivery_enabled
        ):
            return False
        result = await run_mega_set_delivery_cycle(
            self.sessions,
            store=self.object_store,
            client=self.mega_client,
            worker_id=self._worker_id("mega-delivery"),
            remote_root=self.settings.mega_remote_root,
            lease_seconds=self.settings.background_mega_lease_seconds,
            retry_base_seconds=self.settings.background_mega_retry_base_seconds,
            retry_max_seconds=self.settings.background_mega_retry_max_seconds,
            max_part_bytes=self.settings.background_mega_max_package_bytes,
            batch_size=self.settings.background_mega_batch_size,
        )
        return result.did_work

    async def _submit_event(
        self,
        event: ClaimedOutboxEvent,
        *,
        progress: _SubmissionProgress,
        durable_runtime_admission_defer: bool = False,
    ) -> SubmissionResult:
        if self.salad_client is None or self.object_store is None:
            raise RuntimeError("Salad submission dependencies are unavailable")
        signing_key_id = self.settings.worker_signing_key_id
        signing_private_key = self.settings.worker_signing_private_key
        if signing_key_id is None or signing_private_key is None:
            raise RuntimeError("worker signing configuration is unavailable")

        async with self.sessions() as session:
            # Keep the established guard -> deployment/attempt lock order used
            # by every mutating Salad transaction. This also serializes the
            # idle-boundary decision without introducing a cross-controller
            # deadlock.
            await self._lock_budget_guard(session)
            deployment = await session.scalar(
                select(SaladDeployment)
                .join(
                    GenerationAttempt,
                    GenerationAttempt.salad_deployment_id == SaladDeployment.id,
                )
                .where(GenerationAttempt.id == event.aggregate_id)
                # Serialize the idle-to-active runtime refresh boundary across
                # controller instances. The submission transaction commits its
                # durable SUBMITTING marker before the provider POST, allowing
                # the next event to observe warm work and skip the rollout.
                .with_for_update(of=SaladDeployment)
            )
            if deployment is None:
                raise RuntimeError("generation attempt deployment is unavailable")
            attempt_context = (
                await session.execute(
                    select(GenerationAttempt, GenerationJob)
                    .join(GenerationJob, GenerationJob.id == GenerationAttempt.job_id)
                    .where(GenerationAttempt.id == event.aggregate_id)
                    .with_for_update()
                )
            ).one_or_none()
            if attempt_context is None:
                raise RuntimeError("generation attempt is unavailable")
            attempt, job = attempt_context
            attempt_state = attempt.state
            job_parameters = job.parameters
            if attempt_state in {
                GenerationAttemptState.CREATED,
                GenerationAttemptState.SUBMITTING,
            }:
                stale_result = await fence_stale_prepared_attempt(
                    session,
                    generation_attempt_id=event.aggregate_id,
                )
                if stale_result is not None:
                    return stale_result
            if attempt_state == GenerationAttemptState.CREATED:
                budget_decision = await preflight_attempt_budget(
                    session,
                    provider="salad",
                    amount_microusd=deployment.max_hourly_cost_microusd,
                )
                if not budget_decision.accepted:
                    await session.commit()
                    return SubmissionResult(
                        generation_attempt_id=attempt.id,
                        attempt_state=attempt.state,
                        generation_job_state=job.state,
                        disposition=SubmissionDisposition.BUDGET_BLOCKED,
                        mutation_effect=MutationEffect.DEFINITELY_NOT_STARTED,
                        provider_external_id=attempt.provider_external_id,
                    )
            if attempt_state != GenerationAttemptState.CREATED:
                # submit_prepared_attempt resolves recorded, cancelled, and
                # outcome-unknown attempts before it can consult the upload
                # provider or issue a provider POST. Do not require newly added
                # runtime provenance from terminal legacy/stale outbox rows.
                logger.info(
                    "salad_runtime_refresh_skipped_for_recorded_attempt",
                    salad_deployment_id=str(deployment.id),
                    generation_attempt_id=str(event.aggregate_id),
                    generation_attempt_state=attempt_state.value,
                )
                return await submit_prepared_attempt(
                    session,
                    self.salad_client,
                    cast(SaladUploadIntentProvider, object()),
                    generation_attempt_id=event.aggregate_id,
                    webhook_url=(
                        f"{str(self.settings.public_base_url).rstrip('/')}/webhooks/salad"
                    ),
                    reservation_microusd=deployment.max_hourly_cost_microusd,
                    provider_post_started=progress.mark_provider_post_started,
                )
            required_lora_sha256s = _required_lora_sha256s(job_parameters)
            required_checkpoint_sha256 = _required_checkpoint_sha256(job_parameters)
            active_attempt_id: UUID | None = None
            active_admission_target: _RuntimeAdmissionTarget | None = None
            resident = _resident_managed_lora_sha256s(deployment.runtime_managed_lora_sha256s)
            if attempt_state == GenerationAttemptState.CREATED:
                active_attempts = await _runtime_refresh_blocking_attempts(
                    session,
                    salad_deployment_id=deployment.id,
                )
                active_attempt_id = active_attempts[0].id if active_attempts else None
                active_admission_target = _active_runtime_admission_target(active_attempts)
            try:
                effective_manifest = await self._effective_artifact_manifest(
                    session,
                    required_checkpoint_sha256=required_checkpoint_sha256,
                    required_lora_sha256s=tuple(
                        sorted(required_lora_sha256s | (resident or frozenset()))
                    ),
                )
            except ManagedArtifactManifestError:
                if active_attempt_id is not None:
                    raise _RuntimeArtifactManifestBusyError from None
                effective_manifest = await self._effective_artifact_manifest(
                    session,
                    required_checkpoint_sha256=required_checkpoint_sha256,
                    required_lora_sha256s=tuple(sorted(required_lora_sha256s)),
                )
            if (
                attempt_state == GenerationAttemptState.CREATED
                and active_attempt_id is None
                and resident is not None
                and effective_manifest.sha256 != deployment.runtime_artifact_manifest_sha256
            ):
                effective_manifest = await self._effective_artifact_manifest(
                    session,
                    required_checkpoint_sha256=required_checkpoint_sha256,
                    required_lora_sha256s=tuple(sorted(required_lora_sha256s)),
                )
            admission_target = _runtime_admission_target(attempt)
            if attempt_state != GenerationAttemptState.CREATED:
                if deployment.runtime_artifact_manifest_sha256 != effective_manifest.sha256:
                    raise RuntimeError(
                        "recorded generation attempt no longer matches the worker manifest"
                    )
                if (
                    admission_target is None
                    or admission_target.artifact_manifest_sha256 != effective_manifest.sha256
                ):
                    raise RuntimeError(
                        "recorded generation attempt is missing runtime admission provenance"
                    )
                logger.info(
                    "salad_runtime_refresh_skipped_for_recorded_attempt",
                    salad_deployment_id=str(deployment.id),
                    generation_attempt_id=str(event.aggregate_id),
                    generation_attempt_state=attempt_state.value,
                )
            else:
                warm_lease = await load_live_experiment_warm_lease_for_update(
                    session,
                    salad_deployment_id=deployment.id,
                )
                runtime_matches = (
                    deployment.runtime_artifact_manifest_sha256 == effective_manifest.sha256
                )
                admission_plan = _runtime_admission_refresh_plan(attempt)
                admission_recorded = False
                admission_plan_recorded = False
                if admission_target is not None and admission_plan is not None:
                    raise RuntimeError(
                        "generation attempt has conflicting runtime admission metadata"
                    )
                if admission_target is not None and (
                    admission_target.artifact_manifest_sha256 != effective_manifest.sha256
                    or not runtime_matches
                ):
                    raise RuntimeError(
                        "recorded runtime admission no longer matches the worker manifest"
                    )
                if admission_plan is not None and (
                    admission_plan.artifact_manifest_sha256 != effective_manifest.sha256
                ):
                    raise RuntimeError(
                        "recorded runtime admission refresh plan no longer matches "
                        "the worker manifest"
                    )
                if admission_target is None and active_attempt_id is None:
                    pending_target = await _pending_runtime_admission_target(
                        session,
                        salad_deployment_id=deployment.id,
                        excluding_attempt_id=attempt.id,
                    )
                    if pending_target is not None:
                        if (
                            pending_target.artifact_manifest_sha256 != effective_manifest.sha256
                            or not runtime_matches
                        ):
                            raise _RuntimeArtifactManifestBusyError
                        admission_target = pending_target
                        _record_runtime_admission_target(attempt, admission_target)
                        admission_recorded = True
                    elif (
                        warm_lease is not None
                        and warm_lease.provider_version is not None
                        and runtime_matches
                    ):
                        try:
                            warm_identity = await read_container_group_runtime_admission_identity(
                                deployment,
                                self.salad_client,
                                minimum_provider_version=warm_lease.provider_version,
                                artifact_manifest_sha256=effective_manifest.sha256,
                            )
                        except SaladRuntimeAdmissionUnavailableError:
                            await self._defer_runtime_admission(
                                session,
                                event,
                                durable=durable_runtime_admission_defer,
                                commit_changes=False,
                            )
                        if warm_identity is not None:
                            warm_provider_version, warm_runtime_admission_id = warm_identity
                            admission_target = _RuntimeAdmissionTarget(
                                provider_group_version=warm_provider_version,
                                artifact_manifest_sha256=effective_manifest.sha256,
                                rollout_id=warm_runtime_admission_id,
                            )
                            _record_runtime_admission_target(attempt, admission_target)
                            admission_recorded = True

                if admission_target is None and active_admission_target is not None:
                    if (
                        active_admission_target.artifact_manifest_sha256
                        != effective_manifest.sha256
                        or not runtime_matches
                    ):
                        raise _RuntimeArtifactManifestBusyError
                    admission_target = active_admission_target
                    _record_runtime_admission_target(attempt, admission_target)
                    admission_recorded = True

                if admission_recorded:
                    # Borrowed provenance must belong durably to this exact
                    # outbox aggregate before any provider observation or
                    # mutation. Otherwise an expired claim cannot prove replay.
                    await self._defer_runtime_admission(
                        session,
                        event,
                        durable=durable_runtime_admission_defer,
                        commit_changes=True,
                    )

                if admission_target is not None:
                    effective_min_replicas = await effective_worker_min_replicas(
                        session,
                        salad_deployment_id=deployment.id,
                        now=datetime.now(UTC),
                    )
                    if effective_min_replicas != 1:
                        raise RuntimeError("durable Salad runtime admission demand is unavailable")
                    try:
                        admitted = await ensure_container_group_queue_admission(
                            deployment,
                            self.salad_client,
                            effective_min_replicas=effective_min_replicas,
                            artifact_manifest_sha256=(admission_target.artifact_manifest_sha256),
                            runtime_admission_id=admission_target.rollout_id,
                        )
                    except SaladRuntimeAdmissionUnavailableError:
                        await self._defer_runtime_admission(
                            session,
                            event,
                            durable=durable_runtime_admission_defer,
                            commit_changes=False,
                        )
                    if admitted.version < admission_target.provider_group_version:
                        raise RuntimeError("runtime admission provider version regressed")
                    if admitted.version > admission_target.provider_group_version:
                        admission_target = _RuntimeAdmissionTarget(
                            provider_group_version=admitted.version,
                            artifact_manifest_sha256=(admission_target.artifact_manifest_sha256),
                            rollout_id=admission_target.rollout_id,
                        )
                        _record_runtime_admission_target(attempt, admission_target)
                        # Never POST against a provider version until that exact
                        # monotonic same-rollout target is durable.
                        await self._defer_runtime_admission(
                            session,
                            event,
                            durable=durable_runtime_admission_defer,
                            commit_changes=True,
                        )
                    try:
                        ready_instance_id = await container_group_runtime_admission_ready(
                            deployment,
                            self.salad_client,
                            provider_version=admission_target.provider_group_version,
                            artifact_manifest_sha256=(admission_target.artifact_manifest_sha256),
                            runtime_admission_id=admission_target.rollout_id,
                        )
                    except SaladRuntimeAdmissionUnavailableError:
                        logger.info(
                            "salad_runtime_admission_observation_unavailable",
                            salad_deployment_id=str(deployment.id),
                            generation_attempt_id=str(event.aggregate_id),
                            provider_group_version=(admission_target.provider_group_version),
                        )
                        await self._defer_runtime_admission(
                            session,
                            event,
                            durable=durable_runtime_admission_defer,
                            commit_changes=admission_recorded,
                        )
                    if ready_instance_id is None:
                        await self._defer_runtime_admission(
                            session,
                            event,
                            durable=durable_runtime_admission_defer,
                            commit_changes=admission_recorded,
                        )
                    if admission_target.worker_instance_id != ready_instance_id:
                        admission_target = _RuntimeAdmissionTarget(
                            provider_group_version=(admission_target.provider_group_version),
                            artifact_manifest_sha256=(admission_target.artifact_manifest_sha256),
                            rollout_id=admission_target.rollout_id,
                            worker_instance_id=ready_instance_id,
                        )
                        _record_runtime_admission_target(attempt, admission_target)
                        # The exact Salad instance ID is injected into that one
                        # container and signed into the worker request. Persist
                        # it, release the claim, then re-observe the same sole
                        # instance on the next claim before any provider POST.
                        await self._defer_runtime_admission(
                            session,
                            event,
                            durable=durable_runtime_admission_defer,
                            commit_changes=True,
                        )
                    logger.info(
                        "salad_runtime_admission_ready",
                        salad_deployment_id=str(deployment.id),
                        generation_attempt_id=str(event.aggregate_id),
                        provider_group_version=admission_target.provider_group_version,
                    )
                    if (
                        warm_lease is not None
                        and warm_lease.state == ExperimentWarmLeaseState.ACTIVE
                    ):
                        touch_experiment_warm_lease_locked(
                            session,
                            warm_lease,
                            actor=self._worker_id("submit"),
                        )
                elif active_attempt_id is None:
                    # Bootstrap credentials are refreshed only at an idle-to-active
                    # boundary. PATCHing the container environment creates a Salad
                    # version and restarts every replica, so doing this per batch
                    # defeats warm GPU/model reuse. Subsequent ordered jobs reuse
                    # the running deployment while any durable provider work exists.
                    # A matching artifact digest does not prove that the independent,
                    # short-lived bootstrap credential set is still fresh.
                    if admission_plan is None:
                        pending_plan = await _pending_runtime_admission_refresh_plan(
                            session,
                            salad_deployment_id=deployment.id,
                            excluding_attempt_id=attempt.id,
                        )
                        if pending_plan is not None:
                            if pending_plan.artifact_manifest_sha256 != effective_manifest.sha256:
                                raise _RuntimeArtifactManifestBusyError
                            admission_plan = pending_plan
                            _record_runtime_admission_refresh_plan(attempt, admission_plan)
                            admission_plan_recorded = True

                    if admission_plan_recorded:
                        # A borrower owns no replay-safe PATCH provenance until
                        # its copied plan and outbox deferral commit together.
                        await self._defer_runtime_admission(
                            session,
                            event,
                            durable=durable_runtime_admission_defer,
                            commit_changes=True,
                        )

                    if admission_plan is None:
                        try:
                            preflight = await preflight_container_group_runtime_refresh(
                                deployment,
                                self.salad_client,
                            )
                        except SaladRuntimeAdmissionUnavailableError:
                            logger.info(
                                "salad_runtime_refresh_preflight_unavailable",
                                salad_deployment_id=str(deployment.id),
                                generation_attempt_id=str(event.aggregate_id),
                            )
                            await self._defer_runtime_admission(
                                session,
                                event,
                                durable=durable_runtime_admission_defer,
                                commit_changes=False,
                            )
                        admission_plan = _RuntimeAdmissionRefreshPlan(
                            provider_group_version_before_refresh=preflight.version,
                            artifact_manifest_sha256=effective_manifest.sha256,
                            rollout_id=uuid4().hex,
                        )
                        _record_runtime_admission_refresh_plan(attempt, admission_plan)
                        deployment.ready_replicas = 0
                        deployment.reconcile_after = datetime.now(UTC)
                        logger.info(
                            "salad_runtime_refresh_planned_at_work_boundary",
                            salad_deployment_id=str(deployment.id),
                            generation_attempt_id=str(event.aggregate_id),
                            provider_group_version_before_refresh=(
                                admission_plan.provider_group_version_before_refresh
                            ),
                            runtime_admission_id=admission_plan.rollout_id,
                            effective_min_replicas=1,
                        )
                        await self._defer_runtime_admission(
                            session,
                            event,
                            durable=durable_runtime_admission_defer,
                            commit_changes=True,
                        )

                    assert admission_plan is not None

                    logger.info(
                        "salad_runtime_refresh_at_work_boundary",
                        salad_deployment_id=str(deployment.id),
                        generation_attempt_id=str(event.aggregate_id),
                        runtime_admission_id=admission_plan.rollout_id,
                    )
                    try:
                        refreshed = await refresh_container_group_runtime(
                            deployment,
                            self.salad_client,
                            self.secret_resolver,
                            environment_overrides=self._manifest_environment(
                                effective_manifest,
                                runtime_admission_id=admission_plan.rollout_id,
                            ),
                            expected_provider_version=(
                                admission_plan.provider_group_version_before_refresh
                            ),
                            runtime_admission_id=admission_plan.rollout_id,
                            effective_min_replicas=1,
                        )
                    except SaladRuntimeAdmissionUnavailableError:
                        logger.info(
                            "salad_runtime_refresh_observation_unavailable",
                            salad_deployment_id=str(deployment.id),
                            generation_attempt_id=str(event.aggregate_id),
                            runtime_admission_id=admission_plan.rollout_id,
                        )
                        await self._defer_runtime_admission(
                            session,
                            event,
                            durable=durable_runtime_admission_defer,
                            commit_changes=admission_plan_recorded,
                        )
                    deployment.runtime_artifact_manifest_sha256 = effective_manifest.sha256
                    deployment.runtime_managed_lora_sha256s = sorted(
                        effective_manifest.managed_lora_sha256s
                    )
                    admission_target = _RuntimeAdmissionTarget(
                        provider_group_version=refreshed.version,
                        artifact_manifest_sha256=effective_manifest.sha256,
                        rollout_id=admission_plan.rollout_id,
                    )
                    _record_runtime_admission_target(attempt, admission_target)
                    if warm_lease is not None:
                        if (
                            warm_lease.state == ExperimentWarmLeaseState.STARTING
                            and warm_lease.provider_version is None
                        ):
                            mark_experiment_warm_runtime_refreshed_locked(
                                session,
                                warm_lease,
                                provider_version=refreshed.version,
                                actor=self._worker_id("submit"),
                            )
                        else:
                            warm_lease.provider_version = refreshed.version
                            warm_lease.lock_version += 1
                        if warm_lease.state == ExperimentWarmLeaseState.ACTIVE:
                            touch_experiment_warm_lease_locked(
                                session,
                                warm_lease,
                                actor=self._worker_id("submit"),
                            )
                    deployment.ready_replicas = 0
                    deployment.reconcile_after = datetime.now(UTC)
                    # Persist the marker-bound provider version as a provisional
                    # target before queue-floor/start observation. The pending
                    # target is durable min=1 demand; its next claim re-ensures
                    # admission and records any same-rollout version advance
                    # before exact readiness can authorize a provider POST.
                    await self._defer_runtime_admission(
                        session,
                        event,
                        durable=durable_runtime_admission_defer,
                        commit_changes=True,
                    )
                elif not runtime_matches:
                    raise _RuntimeArtifactManifestBusyError
                else:
                    logger.debug(
                        "salad_runtime_reused_for_batch",
                        salad_deployment_id=str(deployment.id),
                        generation_attempt_id=str(event.aggregate_id),
                        active_generation_attempt_id=str(active_attempt_id),
                    )
            if admission_target is None:
                raise RuntimeError("generation attempt runtime admission is unavailable")
            if admission_target.worker_instance_id is None:
                raise RuntimeError("generation attempt runtime instance admission is unavailable")
            input_provider = SaladWorkerJobInputProvider(
                session=session,
                store=self.object_store,
                signing_key_id=signing_key_id,
                signing_private_key=signing_private_key,
                artifact_manifest=effective_manifest.manifest,
                artifact_manifest_sha256=effective_manifest.sha256,
                runtime_admission_id=admission_target.rollout_id,
                runtime_worker_instance_id=admission_target.worker_instance_id,
                signature_ttl_seconds=self.settings.worker_signature_ttl_seconds,
                upload_grant_ttl_seconds=self.settings.worker_upload_grant_ttl_seconds,
                max_upload_bytes=self.settings.storage_max_image_bytes,
            )
            return await submit_prepared_attempt(
                session,
                self.salad_client,
                cast(SaladUploadIntentProvider, input_provider),
                generation_attempt_id=event.aggregate_id,
                webhook_url=(f"{str(self.settings.public_base_url).rstrip('/')}/webhooks/salad"),
                reservation_microusd=deployment.max_hourly_cost_microusd,
                provider_post_started=progress.mark_provider_post_started,
            )

    async def _defer_runtime_admission(
        self,
        session: AsyncSession,
        event: ClaimedOutboxEvent,
        *,
        durable: bool,
        commit_changes: bool,
    ) -> NoReturn:
        if durable:
            # The event is uniquely leased by this submit worker. Deferring it
            # in the same transaction closes the process-exit window between
            # persisting the exact rollout target and releasing the claim.
            await defer_unstarted_outbox_event(
                session,
                event_id=event.id,
                worker_id=self._worker_id("submit"),
                retry_not_before=(
                    datetime.now(UTC)
                    + timedelta(
                        seconds=min(
                            5,
                            max(1, self.settings.background_retry_delay_seconds),
                        )
                    )
                ),
                reason_code="worker_runtime_admission_pending",
            )
            raise _RuntimeAdmissionDeferredError
        if commit_changes:
            await session.commit()
        raise _RuntimeAdmissionPendingError

    async def _pending_generation_stop_release_ids(
        self,
        session: AsyncSession,
        *,
        limit: int,
    ) -> tuple[UUID, ...]:
        requested = exists(
            select(AuditEvent.id).where(
                AuditEvent.resource_type == "release",
                AuditEvent.resource_id == Release.id,
                AuditEvent.action == GENERATION_STOP_REQUESTED_ACTION,
            )
        )
        stopped = exists(
            select(AuditEvent.id).where(
                AuditEvent.resource_type == "release",
                AuditEvent.resource_id == Release.id,
                AuditEvent.action == GENERATION_STOPPED_ACTION,
            )
        )
        pending = and_(requested, ~stopped)
        cursor = self._generation_stop_settlement_cursor
        query = select(Release.id).where(pending).order_by(Release.id).limit(limit)
        if cursor is not None:
            query = query.where(Release.id > cursor)
        release_ids = list((await session.scalars(query)).all())
        if cursor is not None and len(release_ids) < limit:
            wrapped = await session.scalars(
                select(Release.id)
                .where(pending, Release.id <= cursor)
                .order_by(Release.id)
                .limit(limit - len(release_ids))
            )
            release_ids.extend(wrapped.all())
        return tuple(release_ids)

    async def _transition_submit_result(
        self,
        event: ClaimedOutboxEvent,
        *,
        result: SubmissionResult,
        worker_id: str,
    ) -> None:
        if result.disposition == SubmissionDisposition.UNKNOWN:
            await self._fail_submit_lease(
                event,
                worker_id=worker_id,
                error_code="salad_submit_outcome_unknown",
                external_effect=ExternalEffect.MAY_HAVE_STARTED,
                retry_not_before=None,
            )
            return
        if result.disposition == SubmissionDisposition.BUDGET_BLOCKED:
            retry_at = result.retry_not_before or (
                datetime.now(UTC) + timedelta(seconds=self.settings.background_retry_delay_seconds)
            )
            async with self.sessions() as session:
                await defer_unstarted_outbox_event(
                    session,
                    event_id=event.id,
                    worker_id=worker_id,
                    retry_not_before=retry_at,
                    reason_code="provider_budget_blocked",
                )
            return
        async with self.sessions() as session:
            await succeed_outbox_event(
                session,
                event_id=event.id,
                worker_id=worker_id,
            )

    async def _fail_submit_lease(
        self,
        event: ClaimedOutboxEvent,
        *,
        worker_id: str,
        error_code: str,
        external_effect: ExternalEffect,
        retry_not_before: datetime | None,
    ) -> None:
        try:
            async with self.sessions() as session:
                await fail_outbox_event(
                    session,
                    event_id=event.id,
                    worker_id=worker_id,
                    error_code=error_code,
                    safe_error_detail="The controller could not complete the submission event.",
                    external_effect=external_effect,
                    retry_not_before=retry_not_before,
                )
        except OutboxError as error:
            logger.warning(
                "controller_submit_lease_cleanup_skipped",
                controller_instance_id=self.instance_id,
                outbox_event_id=str(event.id),
                error_type=type(error).__name__,
            )

    async def _resolve_definitely_unstarted_submit(
        self,
        event: ClaimedOutboxEvent,
        *,
        worker_id: str,
        error_code: str,
    ) -> None:
        async with self.sessions() as session:
            await fail_definitely_unstarted_submission(
                session,
                generation_attempt_id=event.aggregate_id,
                error_code=error_code,
                now=datetime.now(UTC),
            )
            await session.commit()
        async with self.sessions() as session:
            await succeed_outbox_event(
                session,
                event_id=event.id,
                worker_id=worker_id,
            )

    async def _defer_staged_runtime_admission_if_safe(
        self,
        event: ClaimedOutboxEvent,
        *,
        worker_id: str,
        reason_code: str,
    ) -> bool:
        try:
            async with self.sessions() as session:
                deferred = await defer_staged_runtime_admission_outbox_event(
                    session,
                    event_id=event.id,
                    worker_id=worker_id,
                    retry_not_before=(
                        datetime.now(UTC)
                        + timedelta(
                            seconds=min(
                                5,
                                max(1, self.settings.background_retry_delay_seconds),
                            )
                        )
                    ),
                    reason_code=reason_code,
                )
            return deferred is not None
        except OutboxError as error:
            logger.warning(
                "controller_runtime_admission_interrupt_defer_skipped",
                controller_instance_id=self.instance_id,
                outbox_event_id=str(event.id),
                error_type=type(error).__name__,
            )
            return False

    async def _disable_gpu_allocations(
        self,
        session: AsyncSession,
        *,
        now: datetime,
    ) -> int:
        if self.settings.gpu_allocation_enabled:
            return 0
        deployments = list(
            (
                await session.scalars(
                    select(SaladDeployment)
                    .where(
                        SaladDeployment.desired_state != DesiredDeploymentState.STOPPED,
                        SaladDeployment.state != SaladDeploymentState.STOPPED,
                    )
                    .order_by(SaladDeployment.version_no)
                    .with_for_update()
                )
            ).all()
        )
        for deployment in deployments:
            deployment.desired_state = DesiredDeploymentState.STOPPED
            deployment.administrative_stop_reason = "gpu_allocation_disabled"
            deployment.reconcile_after = now
            deployment.last_error_code = "gpu_allocation_disabled"
            deployment.last_error_detail = (
                "GPU allocation is disabled; provider execution must remain stopped."
            )
            deployment.lock_version += 1
            session.add(
                AuditEvent(
                    actor=self._worker_id("allocation-guard"),
                    action="salad_deployment.gpu_allocation_disabled",
                    resource_type="salad_deployment",
                    resource_id=deployment.id,
                    correlation_id=f"salad-deployment:{deployment.id}",
                    detail={"previous_desired_state": DesiredDeploymentState.ACTIVE.value},
                    occurred_at=now,
                )
            )
        await session.flush()
        return len(deployments)

    async def _fail_inbox_lease(
        self,
        receipt: ClaimedSaladWebhook,
        *,
        worker_id: str,
    ) -> None:
        try:
            async with self.sessions() as session:
                await fail_salad_webhook_receipt(
                    session,
                    receipt_id=receipt.receipt_id,
                    worker_id=worker_id,
                    error_code="controller_inbox_processing_failed",
                    safe_error_detail="The controller could not apply the webhook receipt.",
                    retryable=True,
                    retry_not_before=(
                        datetime.now(UTC)
                        + timedelta(seconds=self.settings.background_retry_delay_seconds)
                    ),
                )
        except SaladInboxError as error:
            logger.warning(
                "controller_inbox_lease_cleanup_skipped",
                controller_instance_id=self.instance_id,
                receipt_id=str(receipt.receipt_id),
                error_type=type(error).__name__,
            )

    async def _defer_collection_lease(
        self,
        claimed: ClaimedCollectionJob,
        *,
        worker_id: str,
    ) -> None:
        now = datetime.now(UTC)
        async with self.sessions() as session:
            job = await session.scalar(
                select(GenerationJob)
                .where(
                    GenerationJob.id == claimed.job_id,
                    GenerationJob.state == GenerationState.VERIFYING,
                    GenerationJob.lease_owner == worker_id,
                    GenerationJob.lease_expires_at > now,
                )
                .with_for_update()
            )
            if job is None:
                await session.rollback()
                return
            job.state = GenerationState.COLLECTING
            job.retry_at = now + timedelta(seconds=self.settings.background_retry_delay_seconds)
            job.lease_owner = None
            job.lease_expires_at = None
            job.last_error_code = "controller_collection_interrupted"
            job.last_error_detail = "Master collection was interrupted and will be retried."
            job.lock_version += 1
            session.add(
                AuditEvent(
                    actor=worker_id,
                    action="generation_job.collection_interrupted",
                    resource_type="generation_job",
                    resource_id=job.id,
                    correlation_id=str(job.id),
                    detail={"retry_at": job.retry_at.isoformat()},
                    occurred_at=now,
                )
            )
            await session.commit()

    async def _mark_deployment_unknown(
        self,
        deployment_id: UUID,
        *,
        error_code: str,
    ) -> None:
        now = datetime.now(UTC)
        try:
            async with self.sessions() as session:
                await self._lock_budget_guard(session)
                deployment = await session.scalar(
                    select(SaladDeployment)
                    .where(SaladDeployment.id == deployment_id)
                    .with_for_update()
                )
                if deployment is None or deployment.state == SaladDeploymentState.STOPPED:
                    await session.rollback()
                    return
                deployment.state = SaladDeploymentState.UNKNOWN
                deployment.billing_observation_stale = True
                deployment.unknown_since = deployment.unknown_since or now
                deployment.reconcile_after = now + timedelta(
                    seconds=self.settings.background_retry_delay_seconds
                )
                deployment.last_error_code = error_code
                deployment.last_error_detail = (
                    "The controller could not determine the provider operation outcome."
                )
                deployment.lock_version += 1
                session.add(
                    AuditEvent(
                        actor=self._worker_id("deployment"),
                        action="salad_deployment.controller_outcome_unknown",
                        resource_type="salad_deployment",
                        resource_id=deployment.id,
                        correlation_id=f"salad-deployment:{deployment.id}",
                        detail={"error_code": error_code},
                        occurred_at=now,
                    )
                )
                await session.commit()
        except Exception as error:
            logger.exception(
                "controller_deployment_unknown_marker_failed",
                controller_instance_id=self.instance_id,
                deployment_id=str(deployment_id),
                error_type=type(error).__name__,
            )

    async def _lock_budget_guard(
        self,
        session: AsyncSession,
    ) -> ProviderBudgetGuard | None:
        return cast(
            ProviderBudgetGuard | None,
            await session.scalar(
                select(ProviderBudgetGuard)
                .where(ProviderBudgetGuard.provider == "salad")
                .with_for_update()
            ),
        )

    def _worker_id(self, loop_name: str) -> str:
        return f"{self.instance_id}:{loop_name}"


def build_controller_runtime(
    *,
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    salad_client: SaladClient | None,
    object_store: ObjectStore | None,
    runpod_client: RunPodProvider | None = None,
    secret_resolver: RuntimeSecretResolver | None = None,
    x_oauth_provider: XOAuthProvider | None = None,
    mega_client: MegaSetDeliveryClient | None = None,
    semantic_vlm_client: SemanticVlmClient | None = None,
    patreon_driver: PatreonPublicationDriver | None = None,
    model_artifact_store: ModelArtifactStore | None = None,
    civitai_client: CivitaiClient | None = None,
) -> ControllerRuntime:
    instance_id = f"controller-{uuid4()}"
    resolved_mega_client = mega_client
    if settings.mega_delivery_enabled and resolved_mega_client is None:
        profile_home = settings.mega_profile_home
        if profile_home is None:
            raise RuntimeError("validated MEGA profile settings are incomplete")
        resolved_mega_client = MegaCmdClient(
            profile_home=profile_home,
            command_timeout_seconds=(settings.background_mega_command_timeout_seconds),
        )
    workloads = ControllerWorkloads(
        settings=settings,
        sessions=sessions,
        instance_id=instance_id,
        salad_client=salad_client,
        runpod_client=runpod_client,
        object_store=object_store,
        secret_resolver=secret_resolver,
        x_oauth_provider=x_oauth_provider,
        mega_client=resolved_mega_client,
        semantic_vlm_client=semantic_vlm_client,
        patreon_driver=patreon_driver,
        model_artifact_store=model_artifact_store,
        civitai_client=civitai_client,
    )
    poll = settings.background_poll_interval_seconds
    loops: list[LoopSpec] = []
    if settings.lora_manager_enabled:
        loops.extend(
            (
                LoopSpec(
                    name="lora-imports",
                    cycle=workloads.lora_import_once,
                    idle_interval_seconds=poll,
                    timeout_seconds=(settings.background_lora_import_timeout_seconds + 5),
                ),
                LoopSpec(
                    name="lora-lifecycle",
                    cycle=workloads.lora_lifecycle_once,
                    idle_interval_seconds=max(poll, 5),
                    timeout_seconds=60,
                ),
            )
        )
    if salad_client is not None:
        loops.extend(
            (
                LoopSpec(
                    name="budget",
                    cycle=workloads.budget_once,
                    idle_interval_seconds=max(poll, 30),
                    timeout_seconds=30,
                ),
                LoopSpec(
                    name="deployments",
                    cycle=workloads.deployment_once,
                    idle_interval_seconds=poll,
                    timeout_seconds=(settings.background_deployment_timeout_seconds + 15),
                ),
                LoopSpec(
                    name="salad-inbox",
                    cycle=workloads.inbox_once,
                    idle_interval_seconds=poll,
                    timeout_seconds=settings.background_inbox_timeout_seconds + 5,
                ),
                LoopSpec(
                    name="attempt-reconciliation",
                    cycle=workloads.reconcile_attempt_once,
                    idle_interval_seconds=poll,
                    timeout_seconds=settings.background_reconcile_timeout_seconds + 5,
                ),
            )
        )
        if settings.i2v_enabled:
            loops.append(
                LoopSpec(
                    name="image-to-video",
                    cycle=workloads.i2v_once,
                    idle_interval_seconds=poll,
                    # This bounds one reconciliation/API cycle only. Pending model
                    # download and inference remain provider-backed with no watchdog.
                    timeout_seconds=120,
                    requires_initial_success_for_readiness=False,
                )
            )
        if settings.gpu_allocation_enabled:
            loops.extend(
                (
                    LoopSpec(
                        name="generation-dispatch",
                        cycle=workloads.dispatch_once,
                        idle_interval_seconds=poll,
                        timeout_seconds=30,
                    ),
                    LoopSpec(
                        name="experiment-warm-leases",
                        cycle=workloads.experiment_warm_once,
                        idle_interval_seconds=max(poll, 5),
                        timeout_seconds=(settings.background_deployment_timeout_seconds + 15),
                    ),
                    LoopSpec(
                        name="salad-submit",
                        cycle=workloads.submit_once,
                        idle_interval_seconds=poll,
                        timeout_seconds=settings.background_submit_timeout_seconds + 15,
                    ),
                )
            )
    if object_store is not None:
        loops.append(
            LoopSpec(
                name="master-collection",
                cycle=workloads.collection_once,
                idle_interval_seconds=poll,
                timeout_seconds=settings.background_collection_timeout_seconds + 15,
            )
        )
        if settings.quality_scoring_enabled:
            loops.append(
                LoopSpec(
                    name="quality-scoring",
                    cycle=workloads.quality_once,
                    idle_interval_seconds=poll,
                    timeout_seconds=settings.background_quality_timeout_seconds + 5,
                )
            )
        else:
            loops.append(
                LoopSpec(
                    name="manual-review-preparation",
                    cycle=workloads.manual_review_once,
                    idle_interval_seconds=max(poll, 30),
                    timeout_seconds=30,
                )
            )
        if settings.semantic_anatomy_enabled:
            loops.append(
                LoopSpec(
                    name="semantic-anatomy-qc",
                    cycle=workloads.semantic_anatomy_once,
                    idle_interval_seconds=poll,
                    timeout_seconds=settings.background_semantic_timeout_seconds + 5,
                    # The provider can be scaled to zero. Its first bounded call
                    # remains supervised, but startup readiness must not wait for
                    # that cold allocation. Failures and staleness still apply.
                    requires_initial_success_for_readiness=False,
                )
            )
        if settings.derivative_rendering_enabled:
            loops.append(
                LoopSpec(
                    name="derivative-rendering",
                    cycle=workloads.derivative_once,
                    idle_interval_seconds=poll,
                    timeout_seconds=(settings.background_derivative_timeout_seconds + 5),
                )
            )
        loops.append(
            LoopSpec(
                name="finished-set-archives",
                cycle=workloads.finished_set_archive_once,
                idle_interval_seconds=poll,
                timeout_seconds=(settings.background_finished_set_archive_timeout_seconds + 5),
                # Existing completed sets may be discovered on the first cycle.
                # Archive backfill remains supervised, but must not hold API
                # readiness while large ZIP parts are assembled.
                requires_initial_success_for_readiness=False,
            )
        )
        if settings.publishing_enabled:
            loops.append(
                LoopSpec(
                    name="publication-orchestration",
                    cycle=workloads.publication_once,
                    idle_interval_seconds=poll,
                    timeout_seconds=(settings.background_publication_timeout_seconds + 5),
                )
            )
        if settings.mega_delivery_enabled:
            loops.append(
                LoopSpec(
                    name="mega-completed-set-delivery",
                    cycle=workloads.mega_delivery_once,
                    idle_interval_seconds=poll,
                    timeout_seconds=settings.background_mega_timeout_seconds + 5,
                )
            )
    if settings.semantic_learning_enabled:
        loops.append(
            LoopSpec(
                name="semantic-learning",
                cycle=workloads.semantic_learning_once,
                idle_interval_seconds=max(poll, 60),
                timeout_seconds=(settings.background_semantic_learning_timeout_seconds + 5),
            )
        )
    return ControllerRuntime(
        instance_id=instance_id,
        loops=loops,
        startup=workloads.initialize,
        error_backoff_max_seconds=settings.background_error_backoff_max_seconds,
        shutdown_grace_seconds=settings.background_shutdown_grace_seconds,
        shutdown_cancel_seconds=settings.background_shutdown_cancel_seconds,
        readiness_failure_threshold=settings.background_readiness_failure_threshold,
        liveness_failure_threshold=settings.background_liveness_failure_threshold,
        stale_after_seconds=settings.background_loop_stale_after_seconds,
    )
