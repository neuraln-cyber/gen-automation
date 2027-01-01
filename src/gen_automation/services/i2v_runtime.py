"""Durable one-step runtime for the fresh Salad-backed I2V lane."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gen_automation.db.models import I2VAttempt, I2VJob, I2VWorkerDeployment
from gen_automation.domain.canonical import canonical_sha256
from gen_automation.domain.i2v import (
    I2VAttemptSnapshot,
    I2VAttemptState,
    I2VJobSnapshot,
    I2VJobState,
    I2VOutputRegistration,
    I2VWorkerDeploymentRegistration,
    I2VWorkerDeploymentState,
)
from gen_automation.domain.i2v_loras import (
    I2VLoraSettingsKind,
    classify_i2v_lora_settings,
)
from gen_automation.i2v_worker.models import H3LoraGrant, H3LoraSelection
from gen_automation.integrations.salad.errors import (
    SaladAPIError,
    SaladRateLimitError,
    SaladTransportError,
)
from gen_automation.integrations.salad.models import (
    JSONObject,
    JSONValue,
    SaladJobStatus,
    SaladQueueJob,
)
from gen_automation.services.h3_loras import H3LoraUnavailableError
from gen_automation.services.i2v import (
    acknowledge_i2v_cancellation,
    adopt_validated_i2v_provider_attempt,
    claim_next_i2v_job,
    complete_i2v_job,
    fail_i2v_attempt,
    record_i2v_worker_deployment,
    recover_expired_i2v_jobs,
    start_i2v_attempt,
)
from gen_automation.services.i2v_salad import (
    I2V_SALAD_JOB_SCHEMA,
    I2V_WORKER_OUTPUT_SCHEMA,
    I2VInfrastructureMutation,
    I2VProviderObservation,
    I2VSaladClient,
    I2VSaladConfig,
    I2VSaladConflictError,
    I2VSubmissionScan,
    ensure_i2v_infrastructure_step,
    i2v_submission_metadata,
    observe_i2v_provider,
    parse_i2v_worker_output,
    validate_i2v_group_contract,
)

_ACTIVE_JOB_STATES = (
    I2VJobState.CLAIMED,
    I2VJobState.RUNNING,
    I2VJobState.CANCEL_REQUESTED,
)
_ACTIVE_ATTEMPT_STATES = (I2VAttemptState.CREATED, I2VAttemptState.RUNNING)
_DEFINITELY_REJECTED_STATUS_CODES = frozenset({400, 401, 403, 404, 422})
I2V_SINGLETON_WORKER_ID = "controller:i2v:singleton"
_RESTART_RECONCILIATION_WAITING = "restart_reconciliation_waiting"
_REVIEWED_LORA_PAUSED = "reviewed_lora_paused"


class I2VRuntimeError(Exception):
    """Base runtime error."""


class I2VRuntimeConfigurationError(I2VRuntimeError):
    pass


class I2VJobInputBuilder(Protocol):
    async def build(
        self,
        *,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
    ) -> Mapping[str, JSONValue]:
        """Return fresh, short-lived input/output grants for one submission."""

    async def verify_output(
        self,
        *,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
        output: I2VOutputRegistration,
    ) -> None:
        """Verify the exact uploaded object before completing the job."""


class I2VRuntimeEnvironmentProvider(Protocol):
    async def resolve(self) -> Mapping[str, str]:
        """Return fresh worker bootstrap values without durable secret storage."""


@dataclass(frozen=True)
class I2VRuntimeConfig:
    salad: I2VSaladConfig
    profile: str = "wan22"
    h3_model_variant: str = "turbo_v2"
    output_prefix: str = "i2v/outputs"
    reviewed_loras_enabled: bool = False
    startup_timeout_seconds: int | None = None
    execution_timeout_seconds: int | None = None


@dataclass(frozen=True)
class I2VRuntimeCycle:
    action: str
    changed: bool


class I2VRuntime:
    """Advance at most one externally meaningful I2V transition per cycle."""

    def __init__(
        self,
        *,
        config: I2VRuntimeConfig,
        sessions: async_sessionmaker[AsyncSession],
        salad_client: I2VSaladClient,
        worker_id: str,
        input_builder: I2VJobInputBuilder | None,
        environment_provider: I2VRuntimeEnvironmentProvider | None = None,
    ) -> None:
        if not worker_id or worker_id != worker_id.strip():
            raise I2VRuntimeConfigurationError("I2V runtime worker ID is invalid")
        self.config = config
        self.sessions = sessions
        self.salad_client = salad_client
        self.worker_id = worker_id
        self.input_builder = input_builder
        self.environment_provider = environment_provider
        self._runtime_prepared = False
        self._scan: I2VSubmissionScan | None = None

    async def cycle_once(self, *, now: datetime | None = None) -> bool:
        return (await self.run_cycle(now=now)).changed

    async def run_cycle(self, *, now: datetime | None = None) -> I2VRuntimeCycle:
        timestamp = _as_utc(now or datetime.now(UTC))
        infrastructure = await ensure_i2v_infrastructure_step(
            self.salad_client,
            self.config.salad,
        )
        if infrastructure.mutation == I2VInfrastructureMutation.QUEUE_CREATED:
            return I2VRuntimeCycle(action="queue_created", changed=True)
        if infrastructure.mutation == I2VInfrastructureMutation.GROUP_CREATED:
            return I2VRuntimeCycle(action="group_created", changed=True)
        if infrastructure.mutation == I2VInfrastructureMutation.GROUP_CONTRACT_REPAIRED:
            return I2VRuntimeCycle(action="group_contract_repaired", changed=True)
        if infrastructure.group is None:
            raise I2VSaladConflictError("I2V infrastructure reconciliation omitted its group")

        async with self.sessions() as session:
            active_count = int(
                await session.scalar(
                    select(func.count(I2VAttempt.id))
                    .join(I2VJob, I2VJob.id == I2VAttempt.job_id)
                    .where(
                        I2VJob.state.in_(_ACTIVE_JOB_STATES),
                        I2VAttempt.state.in_(_ACTIVE_ATTEMPT_STATES),
                        I2VAttempt.attempt_no == I2VJob.attempt_count,
                    )
                )
                or 0
            )
            queued_settings = (
                await session.scalars(
                    select(I2VJob.settings_snapshot).where(I2VJob.state == I2VJobState.QUEUED)
                )
            ).all()
            queued_count = sum(
                _dispatch_eligible(
                    settings,
                    reviewed_loras_enabled=self.config.reviewed_loras_enabled,
                    profile=self.config.profile,
                    h3_model_variant=self.config.h3_model_variant,
                )
                for settings in queued_settings
            )
        observation = await observe_i2v_provider(
            self.salad_client,
            self.config.salad,
            active_job_count=active_count,
        )
        # A persistent pause survives controller restarts. Never spend another
        # cold start automatically after a startup guard has tripped.
        guard = await self._startup_guard(observation, now=timestamp)
        if guard is not None and guard.action != "cost_guard_paused":
            return guard

        # Reconcile/cancel the oldest active attempt before adding provider work.
        for active in await self._active_attempts():
            action = await self._advance_attempt(
                *active, now=timestamp, allow_submission=guard is None
            )
            if action is not None:
                return I2VRuntimeCycle(
                    action=action,
                    changed=action
                    not in {
                        _RESTART_RECONCILIATION_WAITING,
                        _REVIEWED_LORA_PAUSED,
                        "cost_guard_paused",
                    },
                )

        if guard is not None:
            return guard

        if await self._sync_deployment(
            observation,
            queued_count=queued_count,
            active_count=active_count,
            now=timestamp,
        ):
            return I2VRuntimeCycle(action="deployment_observed", changed=True)

        group_stopped = observation.state == I2VWorkerDeploymentState.STOPPED
        if group_stopped and (queued_count > 0 or active_count > 0):
            if not self._runtime_prepared:
                if self.environment_provider is None:
                    raise I2VRuntimeConfigurationError(
                        "production I2V startup requires fresh runtime credentials"
                    )
                environment = dict(await self.environment_provider.resolve())
                if not environment:
                    raise I2VRuntimeConfigurationError("I2V runtime environment is empty")
                updated = await self.salad_client.update_container_group(
                    self.config.salad.container_group_name,
                    {
                        "container": {
                            "environment_variables": cast(JSONValue, environment),
                            "priority": self.config.salad.priority,
                        },
                        "queue_autoscaler": (self.config.salad.queue_autoscaler_configuration()),
                    },
                )
                validate_i2v_group_contract(updated, self.config.salad)
                self._runtime_prepared = True
                return I2VRuntimeCycle(action="runtime_credentials_refreshed", changed=True)
            await self.salad_client.start_container_group(self.config.salad.container_group_name)
            self._runtime_prepared = False
            return I2VRuntimeCycle(action="group_start_requested", changed=True)

        # The durable FIFO is unbounded. Prefetch controls only the number handed
        # to Salad at once, so operators can reorder everything still in PostgreSQL.
        if observation.ready and active_count < self.config.salad.prefetch and queued_count > 0:
            action = await self._claim_and_submit(now=timestamp)
            if action is not None:
                return I2VRuntimeCycle(action=action, changed=True)

        # Required recovery occurs before every attempted claim. Provider-backed
        # attempts were handled above, so this only recovers truly abandoned work.
        if queued_count > 0 and active_count >= self.config.salad.prefetch:
            return I2VRuntimeCycle(action="prefetch_full", changed=False)
        async with self.sessions() as session:
            recovered = await recover_expired_i2v_jobs(session, now=timestamp)
        if recovered:
            return I2VRuntimeCycle(action="expired_claims_recovered", changed=True)

        if await self._should_stop_warm_group(observation, now=timestamp):
            await self.salad_client.stop_container_group(self.config.salad.container_group_name)
            return I2VRuntimeCycle(action="group_stop_requested", changed=True)
        return I2VRuntimeCycle(action="idle", changed=False)

    async def _startup_guard(
        self, observation: I2VProviderObservation, *, now: datetime
    ) -> I2VRuntimeCycle | None:
        async with self.sessions() as session:
            deployment = await session.scalar(
                select(I2VWorkerDeployment)
                .where(
                    I2VWorkerDeployment.provider == "salad",
                    I2VWorkerDeployment.provider_group_id == observation.group_id,
                )
                .with_for_update()
            )
            if deployment is None:
                return None
            metadata = dict(deployment.deployment_metadata)
            reason = metadata.get("cost_guard_reason")
            started = metadata.get("startup_since")
            if (
                self.config.startup_timeout_seconds is not None
                and not reason
                and isinstance(started, str)
                and not observation.ready
            ):
                try:
                    deadline = _as_utc(datetime.fromisoformat(started)) + timedelta(
                        seconds=self.config.startup_timeout_seconds
                    )
                except ValueError:
                    deadline = now
                if now >= deadline and observation.state != I2VWorkerDeploymentState.STOPPED:
                    reason = "startup_timeout"
                    metadata["cost_guard_reason"] = reason
                    metadata["cost_guard_at"] = now.isoformat()
                    deployment.deployment_metadata = metadata
                    deployment.updated_at = now
                    await session.commit()
            if not reason:
                return None
            if observation.state == I2VWorkerDeploymentState.STOPPED:
                metadata["cost_guard_stopped_at"] = now.isoformat()
                deployment.state = I2VWorkerDeploymentState.STOPPED
                deployment.last_heartbeat_at = now
                deployment.deployment_metadata = metadata
                deployment.updated_at = now
                await session.commit()
        if observation.state != I2VWorkerDeploymentState.STOPPED:
            await self.salad_client.stop_container_group(self.config.salad.container_group_name)
            return I2VRuntimeCycle(action="cost_guard_stop_requested", changed=True)
        return I2VRuntimeCycle(action="cost_guard_paused", changed=False)

    async def _active_attempts(
        self,
    ) -> tuple[tuple[I2VJobSnapshot, I2VAttemptSnapshot], ...]:
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(I2VJob, I2VAttempt)
                    .join(
                        I2VAttempt,
                        (I2VAttempt.job_id == I2VJob.id)
                        & (I2VAttempt.attempt_no == I2VJob.attempt_count),
                    )
                    .where(
                        I2VJob.state.in_(_ACTIVE_JOB_STATES),
                        I2VAttempt.state.in_(_ACTIVE_ATTEMPT_STATES),
                    )
                    .order_by(
                        case((I2VJob.state == I2VJobState.CANCEL_REQUESTED, 0), else_=1),
                        I2VAttempt.created_at,
                        I2VAttempt.id,
                    )
                )
            ).all()
            return tuple((_job_snapshot(job), _attempt_snapshot(attempt)) for job, attempt in rows)

    async def _lookup_submission(self, key: str) -> tuple[bool, SaladQueueJob | None]:
        if self._scan is None or self._scan.submission_key != key:
            self._scan = I2VSubmissionScan(key)
        try:
            complete, match = await self._scan.advance(
                self.salad_client, queue_name=self.config.salad.queue_name
            )
        except SaladTransportError:
            # Only completed pages have advanced the cursor.
            raise
        except Exception:
            self._scan = None
            raise
        if complete:
            self._scan = None
        return complete, match

    async def _advance_attempt(
        self,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
        *,
        now: datetime,
        allow_submission: bool = True,
    ) -> str | None:
        submission_key = _submission_key(job, attempt)
        remote = None
        if attempt.provider_job_id is not None:
            try:
                remote = await self.salad_client.get_job(
                    self.config.salad.queue_name,
                    attempt.provider_job_id,
                )
            except SaladAPIError as error:
                if error.status_code != 404:
                    raise
                # A machine disappearing is not a job disappearing. Scan the queue
                # by durable submission identity before changing the attempt.
                complete, remote = await self._lookup_submission(submission_key)
                if not complete:
                    return "submission_scan_in_progress"
                if remote is None:
                    if job.lease_owner != self.worker_id or attempt.worker_id != self.worker_id:
                        return _RESTART_RECONCILIATION_WAITING
                    return await self._record_provider_absence(job, attempt, now=now)
        else:
            state = attempt.request_metadata.get("submission_state")
            if state in {"unsubmitted", "prepared", "unknown", "submitting"}:
                # Only a new claim has proof that no POST could have happened.
                # Old controllers left "prepared" even after Salad accepted a
                # job. Those rows and all ambiguous submissions still need a
                # full identity search, including while paused or cancelling.
                if not (
                    job.state in {I2VJobState.CLAIMED, I2VJobState.CANCEL_REQUESTED}
                    and attempt.state == I2VAttemptState.CREATED
                    and attempt.request_metadata == _unsubmitted_metadata(submission_key)
                ):
                    complete, remote = await self._lookup_submission(submission_key)
                    if not complete:
                        return "submission_scan_in_progress"
                if remote is None:
                    if _lease_expired(job, now=now):
                        return None
                    if job.lease_owner != self.worker_id or attempt.worker_id != self.worker_id:
                        return _RESTART_RECONCILIATION_WAITING
                    if job.state == I2VJobState.CANCEL_REQUESTED:
                        async with self.sessions() as session:
                            await acknowledge_i2v_cancellation(
                                session,
                                job_id=job.job_id,
                                attempt_id=attempt.attempt_id,
                                worker_id=self.worker_id,
                                now=now,
                            )
                        return "unsubmitted_cancellation_acknowledged"
                    if self._reviewed_lora_job_is_paused(job):
                        return _REVIEWED_LORA_PAUSED
                    if not allow_submission:
                        return "cost_guard_paused"
                    return await self._submit_existing(job, attempt, now=now)
            else:
                # Legacy/malformed fresh-lane rows fail closed: first persist the
                # stable submission identity, then submit on a later cycle.
                if _lease_expired(job, now=now):
                    return None
                if job.lease_owner != self.worker_id or attempt.worker_id != self.worker_id:
                    return _RESTART_RECONCILIATION_WAITING
                if self._reviewed_lora_job_is_paused(job):
                    return _REVIEWED_LORA_PAUSED
                await self._record_attempt_metadata(
                    job,
                    attempt,
                    provider_job_id=None,
                    updates={
                        "schema": "i2v-runtime-attempt/v1",
                        "submission_key": submission_key,
                        "submission_state": "prepared",
                    },
                    now=now,
                )
                return "attempt_prepared"

        if remote is None:
            return None
        _validate_remote_identity(remote.metadata, job, attempt, submission_key)
        if attempt.provider_job_id is not None and attempt.provider_job_id != str(remote.id):
            raise I2VRuntimeError("Salad I2V job ID does not match the durable provider job")
        adopted = False
        owner_changed = job.lease_owner != self.worker_id or attempt.worker_id != self.worker_id
        provider_id_changed = attempt.provider_job_id != str(remote.id)
        if owner_changed or provider_id_changed:
            previous_worker_id = job.lease_owner
            if previous_worker_id is None or attempt.worker_id != previous_worker_id:
                raise I2VRuntimeError(
                    "provider-backed I2V attempt is not eligible for restart adoption"
                )
            if owner_changed and (
                self.worker_id != I2V_SINGLETON_WORKER_ID
                or previous_worker_id == I2V_SINGLETON_WORKER_ID
            ):
                # Only the configured singleton may migrate a legacy per-process
                # owner. A retired controller therefore cannot steal it back.
                return _RESTART_RECONCILIATION_WAITING
            async with self.sessions() as session:
                claim = await adopt_validated_i2v_provider_attempt(
                    session,
                    job_id=job.job_id,
                    attempt_id=attempt.attempt_id,
                    attempt_no=attempt.attempt_no,
                    provider_job_id=str(remote.id),
                    previous_provider_job_id=attempt.provider_job_id,
                    previous_worker_id=previous_worker_id,
                    worker_id=self.worker_id,
                    lease_duration=timedelta(seconds=self.config.salad.worker_lease_seconds),
                    now=now,
                )
            job, attempt = claim.job, claim.attempt
            adopted = owner_changed
        if job.lease_expires_at is None or job.lease_expires_at <= now:
            # Provider evidence wins over a stale controller lease. Refresh first,
            # then apply the provider transition next cycle. The execution guard
            # below uses the original start timestamp, not this refreshed lease.
            await self._record_attempt_metadata(
                job,
                attempt,
                provider_job_id=str(remote.id),
                updates=_safe_attempt_metadata(
                    attempt,
                    submission_key=submission_key,
                    provider_job_id=str(remote.id),
                    provider_status=remote.status,
                    now=now,
                ),
                now=now,
            )
            return "provider_backed_lease_refreshed"
        if job.state == I2VJobState.CANCEL_REQUESTED:
            if remote.status in {
                SaladJobStatus.CANCELLED,
                SaladJobStatus.FAILED,
                SaladJobStatus.SUCCEEDED,
            }:
                async with self.sessions() as session:
                    await acknowledge_i2v_cancellation(
                        session,
                        job_id=job.job_id,
                        attempt_id=attempt.attempt_id,
                        worker_id=self.worker_id,
                        response_metadata={
                            "provider_status": remote.status.value,
                            "provider_job_id": str(remote.id),
                        },
                        now=now,
                    )
                return "cancellation_acknowledged"
            if attempt.request_metadata.get("cancel_requested_provider_job_id") != str(remote.id):
                await self.salad_client.cancel_job(
                    self.config.salad.queue_name,
                    remote.id,
                )
                await self._record_attempt_metadata(
                    job,
                    attempt,
                    provider_job_id=str(remote.id),
                    updates={
                        "cancel_requested_provider_job_id": str(remote.id),
                        "cancel_requested_at": now.isoformat(),
                    },
                    now=now,
                )
                return "provider_cancellation_requested"
            action = await self._observe_nonterminal(job, attempt, remote, now=now)
            return action or ("provider_attempt_adopted" if adopted else None)

        if remote.status == SaladJobStatus.PENDING:
            # Pending includes provider capacity, image pulling and container
            # startup. None of these starts the inference clock or a watchdog.
            action = await self._observe_nonterminal(job, attempt, remote, now=now)
            return action or ("provider_attempt_adopted" if adopted else None)
        if remote.status == SaladJobStatus.RUNNING:
            if attempt.state == I2VAttemptState.CREATED:
                async with self.sessions() as session:
                    await start_i2v_attempt(
                        session,
                        job_id=job.job_id,
                        attempt_id=attempt.attempt_id,
                        worker_id=self.worker_id,
                        provider_job_id=str(remote.id),
                        request_metadata=_safe_attempt_metadata(
                            attempt,
                            submission_key=submission_key,
                            provider_job_id=str(remote.id),
                            provider_status=remote.status,
                            now=now,
                        ),
                        now=now,
                    )
                return "inference_started"
            if (
                self.config.execution_timeout_seconds is not None
                and attempt.started_at is not None
                and now
                >= _as_utc(attempt.started_at)
                + timedelta(seconds=self.config.execution_timeout_seconds)
            ):
                await self.salad_client.cancel_job(self.config.salad.queue_name, remote.id)
                async with self.sessions() as session:
                    # Persist the pause before failing the attempt: a retry must
                    # never be dispatched after an over-budget execution.
                    deployment = await session.scalar(
                        select(I2VWorkerDeployment)
                        .where(
                            I2VWorkerDeployment.provider == "salad",
                            I2VWorkerDeployment.worker_image_digest
                            == self.config.salad.worker_image,
                        )
                        .order_by(I2VWorkerDeployment.updated_at.desc())
                        .limit(1)
                        .with_for_update()
                    )
                    if deployment is None:
                        raise I2VRuntimeError("execution guard has no worker deployment")
                    deployment.deployment_metadata = {
                        **deployment.deployment_metadata,
                        "cost_guard_reason": "execution_timeout",
                        "cost_guard_at": now.isoformat(),
                    }
                    await fail_i2v_attempt(
                        session,
                        job_id=job.job_id,
                        attempt_id=attempt.attempt_id,
                        worker_id=self.worker_id,
                        error_code="execution_timeout",
                        error_detail="Video execution exceeded its time limit; worker paused.",
                        now=now,
                    )
                return "execution_cost_guard_tripped"
            action = await self._observe_nonterminal(job, attempt, remote, now=now)
            return action or ("provider_attempt_adopted" if adopted else None)
        if remote.status == SaladJobStatus.SUCCEEDED:
            _validate_worker_result_identity(remote.output, job=job, attempt=attempt)
            output = parse_i2v_worker_output(remote.output)
            expected_output_key = (
                f"{self.config.output_prefix}/{job.job_id}/{attempt.attempt_id}.mp4"
            )
            if output.object_key != expected_output_key:
                raise I2VRuntimeError(
                    "I2V worker returned an output outside its deterministic grant"
                )
            if self.input_builder is None:
                raise I2VRuntimeConfigurationError("I2V output verifier is unavailable")
            await self.input_builder.verify_output(job=job, attempt=attempt, output=output)
            async with self.sessions() as session:
                await complete_i2v_job(
                    session,
                    job_id=job.job_id,
                    attempt_id=attempt.attempt_id,
                    worker_id=self.worker_id,
                    output=output,
                    response_metadata={
                        "provider_status": remote.status.value,
                        "provider_job_id": str(remote.id),
                    },
                    now=now,
                )
            return "output_completed"
        if remote.status in {SaladJobStatus.FAILED, SaladJobStatus.CANCELLED}:
            async with self.sessions() as session:
                await fail_i2v_attempt(
                    session,
                    job_id=job.job_id,
                    attempt_id=attempt.attempt_id,
                    worker_id=self.worker_id,
                    error_code=f"salad_{remote.status.value}",
                    error_detail=f"Salad reported {remote.status.value} for the I2V job.",
                    response_metadata={
                        "provider_status": remote.status.value,
                        "provider_job_id": str(remote.id),
                    },
                    now=now,
                )
            return "provider_terminal_failure"
        return "provider_attempt_adopted" if adopted else None

    async def _claim_and_submit(self, *, now: datetime) -> str | None:
        # Recover first, as required. Active provider attempts were reconciled by
        # the caller, preventing a slow pull or long inference from being requeued.
        async with self.sessions() as session:
            recovered = await recover_expired_i2v_jobs(session, now=now)
        if recovered:
            return "expired_claims_recovered"
        async with self.sessions() as session:
            claim = await claim_next_i2v_job(
                session,
                worker_id=self.worker_id,
                lease_duration=timedelta(seconds=self.config.salad.worker_lease_seconds),
                worker_image_digest=self.config.salad.worker_image,
                reviewed_loras_enabled=self.config.reviewed_loras_enabled,
                profile=self.config.profile,
                h3_model_variant=self.config.h3_model_variant,
                now=now,
            )
        if claim is None:
            return None
        submission_key = _submission_key(claim.job, claim.attempt)
        await self._record_attempt_metadata(
            claim.job,
            claim.attempt,
            provider_job_id=None,
            updates=_unsubmitted_metadata(submission_key),
            now=now,
        )
        # Submission is deliberately deferred to the next cycle: claiming is this
        # cycle's sole durable mutation and makes crash recovery deterministic.
        return "job_claimed"

    async def _submit_existing(
        self,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
        *,
        now: datetime,
    ) -> str:
        if self._reviewed_lora_job_is_paused(job):
            return _REVIEWED_LORA_PAUSED
        if self.input_builder is None:
            raise I2VRuntimeConfigurationError(
                "production I2V submission requires a fresh signed-grant builder"
            )
        submission_key = _submission_key(job, attempt)
        try:
            additions = dict(await self.input_builder.build(job=job, attempt=attempt))
        except H3LoraUnavailableError:
            async with self.sessions() as session:
                await fail_i2v_attempt(
                    session,
                    job_id=job.job_id,
                    attempt_id=attempt.attempt_id,
                    worker_id=self.worker_id,
                    error_code="h3_lora_unavailable",
                    error_detail="A selected H3 LoRA is no longer verified or available.",
                    now=now,
                )
            return "h3_lora_unavailable"
        _validate_fresh_grants(
            additions,
            job=job,
            attempt=attempt,
            output_prefix=self.config.output_prefix,
            now=now,
        )
        payload: JSONObject = {
            "schema": I2V_SALAD_JOB_SCHEMA,
            "job_id": str(job.job_id),
            "attempt_id": str(attempt.attempt_id),
            "request_sha256": job.request_sha256,
            "input_snapshot": cast(JSONValue, _worker_input_snapshot(job.input_snapshot)),
            "positive_prompt": job.positive_prompt,
            "negative_prompt": job.negative_prompt,
            "settings_snapshot": cast(JSONValue, _worker_settings_snapshot(job.settings_snapshot)),
            **additions,
        }
        metadata = i2v_submission_metadata(
            job_id=job.job_id,
            attempt_id=attempt.attempt_id,
            submission_key=submission_key,
            request_sha256=job.request_sha256,
        )
        # Consume the first-send proof durably *before* crossing the network.
        # A timeout, process death or lost response must never grant a second
        # fast path. Do not hold database locks while talking to Salad.
        await self._record_attempt_metadata(
            job,
            attempt,
            provider_job_id=None,
            updates={"submission_state": "submitting"},
            now=now,
        )
        try:
            remote = await self.salad_client.create_job(
                self.config.salad.queue_name,
                input=payload,
                metadata=metadata,
            )
        except SaladRateLimitError:
            # Salad definitively rejected this request before accepting a job.
            return "submission_rate_limited"
        except SaladAPIError as error:
            if error.status_code in _DEFINITELY_REJECTED_STATUS_CODES:
                async with self.sessions() as session:
                    await fail_i2v_attempt(
                        session,
                        job_id=job.job_id,
                        attempt_id=attempt.attempt_id,
                        worker_id=self.worker_id,
                        error_code="salad_submission_rejected",
                        error_detail=(
                            f"Salad rejected the I2V request with HTTP {error.status_code}."
                        ),
                        now=now,
                    )
                return "submission_rejected"
            await self._mark_submission_unknown(job, attempt, submission_key, now=now)
            return "submission_unknown"
        except SaladTransportError:
            await self._mark_submission_unknown(job, attempt, submission_key, now=now)
            return "submission_unknown"
        _validate_remote_identity(remote.metadata, job, attempt, submission_key)
        await self._record_attempt_metadata(
            job,
            attempt,
            provider_job_id=str(remote.id),
            updates={
                "submission_state": "submitted",
                "provider_status": remote.status.value,
                "provider_observed_at": now.isoformat(),
                "provider_absence_confirmations": 0,
            },
            now=now,
        )
        return "provider_job_submitted"

    def _reviewed_lora_job_is_paused(self, job: I2VJobSnapshot) -> bool:
        return not _dispatch_eligible(
            job.settings_snapshot,
            reviewed_loras_enabled=self.config.reviewed_loras_enabled,
            profile=self.config.profile,
            h3_model_variant=self.config.h3_model_variant,
        )

    async def _mark_submission_unknown(
        self,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
        submission_key: str,
        *,
        now: datetime,
    ) -> None:
        await self._record_attempt_metadata(
            job,
            attempt,
            provider_job_id=None,
            updates={
                "submission_key": submission_key,
                "submission_state": "unknown",
                "submission_unknown_at": now.isoformat(),
            },
            now=now,
        )

    async def _observe_nonterminal(
        self,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
        remote: SaladQueueJob,
        *,
        now: datetime,
    ) -> str | None:
        provider_id = str(remote.id)
        provider_status = remote.status
        lease_refresh_at = now + timedelta(
            seconds=max(1, self.config.salad.worker_lease_seconds // 2)
        )
        if (
            attempt.provider_job_id == provider_id
            and attempt.request_metadata.get("provider_status") == provider_status.value
            and job.lease_expires_at is not None
            and job.lease_expires_at > lease_refresh_at
        ):
            return None
        metadata = _safe_attempt_metadata(
            attempt,
            submission_key=_submission_key(job, attempt),
            provider_job_id=provider_id,
            provider_status=provider_status,
            now=now,
        )
        await self._record_attempt_metadata(
            job,
            attempt,
            provider_job_id=provider_id,
            updates=metadata,
            now=now,
        )
        return (
            "provider_pending_observed"
            if provider_status == SaladJobStatus.PENDING
            else "provider_running_observed"
        )

    async def _record_provider_absence(
        self,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
        *,
        now: datetime,
    ) -> str:
        confirmations = attempt.request_metadata.get("provider_absence_confirmations", 0)
        if not isinstance(confirmations, int) or isinstance(confirmations, bool):
            confirmations = 0
        await self._record_attempt_metadata(
            job,
            attempt,
            provider_job_id=attempt.provider_job_id,
            updates={
                "provider_absence_confirmations": confirmations + 1,
                "provider_absence_observed_at": now.isoformat(),
            },
            now=now,
        )
        # Do not resubmit a known provider job. Reallocation can temporarily make
        # instance/job observations disagree; keeping the attempt is safer than a
        # duplicate generation.
        return "provider_absence_observed"

    async def _record_attempt_metadata(
        self,
        job: I2VJobSnapshot,
        attempt: I2VAttemptSnapshot,
        *,
        provider_job_id: str | None,
        updates: Mapping[str, JSONValue],
        now: datetime,
    ) -> None:
        metadata = dict(attempt.request_metadata)
        metadata.update(updates)
        async with self.sessions() as session:
            row = await session.scalar(
                select(I2VAttempt)
                .where(
                    I2VAttempt.id == attempt.attempt_id,
                    I2VAttempt.job_id == job.job_id,
                    I2VAttempt.attempt_no == job.attempt_count,
                    I2VAttempt.state.in_(_ACTIVE_ATTEMPT_STATES),
                )
                .with_for_update()
            )
            durable_job = await session.scalar(
                select(I2VJob)
                .where(
                    I2VJob.id == job.job_id,
                    I2VJob.lease_owner == self.worker_id,
                    I2VJob.state.in_(_ACTIVE_JOB_STATES),
                )
                .with_for_update()
            )
            if row is None or durable_job is None:
                raise I2VRuntimeError("I2V attempt changed concurrently")
            if updates.get("submission_state") in {"unsubmitted", "submitting"} and (
                durable_job.state != I2VJobState.CLAIMED
                or durable_job.attempt_count != attempt.attempt_no
                or row.state != I2VAttemptState.CREATED
                or row.worker_id != self.worker_id
                or row.provider_job_id is not None
                or row.request_metadata != attempt.request_metadata
            ):
                raise I2VRuntimeError("I2V submission changed concurrently")
            row.provider_job_id = provider_job_id
            row.request_metadata = metadata
            row.updated_at = now
            # A lease is crash-recovery metadata, not an execution deadline. Every
            # confirmed pending/running observation moves it forward indefinitely.
            durable_job.lease_expires_at = now + timedelta(
                seconds=self.config.salad.worker_lease_seconds
            )
            durable_job.updated_at = now
            await session.commit()

    async def _sync_deployment(
        self,
        observation: I2VProviderObservation,
        *,
        queued_count: int,
        active_count: int,
        now: datetime,
    ) -> bool:
        async with self.sessions() as session:
            existing = await session.scalar(
                select(I2VWorkerDeployment)
                .where(
                    I2VWorkerDeployment.provider == "salad",
                    I2VWorkerDeployment.provider_group_id == observation.group_id,
                )
                .with_for_update()
            )
            existing_metadata = dict(existing.deployment_metadata) if existing else {}
            idle_since = existing_metadata.get("idle_since")
            same_ready_epoch = (
                existing is not None
                and existing.state == I2VWorkerDeploymentState.READY
                and existing.provider_instance_id == observation.instance_id
                and existing.gpu_class == self.config.salad.gpu_class_name
                and existing.worker_image_digest == self.config.salad.worker_image
                and existing_metadata.get("machine_id") == observation.machine_id
                and existing_metadata.get("instance_version") == observation.instance_version
                and existing_metadata.get("ready") is True
                and existing_metadata.get("queued_job_count") == 0
                and existing_metadata.get("active_job_count") == 0
                and _is_valid_idle_since(idle_since, now=now)
            )
            if (
                queued_count > 0
                or active_count > 0
                or observation.state != I2VWorkerDeploymentState.READY
            ):
                idle_since = None
            elif not same_ready_epoch:
                idle_since = now.isoformat()
            metadata: dict[str, JSONValue] = {
                "provider_status": observation.provider_status,
                "replicas": observation.replicas,
                "instance_state": observation.instance_state,
                "machine_id": observation.machine_id,
                "instance_version": observation.instance_version,
                "ready": observation.ready,
                "instances": list(observation.instances),
                "queued_job_count": queued_count,
                "active_job_count": active_count,
                "idle_since": idle_since,
                "startup_since": (
                    None
                    if observation.ready or observation.state == I2VWorkerDeploymentState.STOPPED
                    else existing_metadata.get("startup_since") or now.isoformat()
                ),
            }
            changed = (
                existing is None
                or existing.provider_instance_id != observation.instance_id
                or existing.state != observation.state
                or existing.gpu_class != self.config.salad.gpu_class_name
                or existing.worker_image_digest != self.config.salad.worker_image
                or existing.deployment_metadata != metadata
            )
            await session.rollback()
        if not changed:
            async with self.sessions() as session:
                deployment = await session.scalar(
                    select(I2VWorkerDeployment).where(
                        I2VWorkerDeployment.provider == "salad",
                        I2VWorkerDeployment.provider_group_id == observation.group_id,
                    )
                )
                if deployment is not None:
                    deployment.last_heartbeat_at = now
                    await session.commit()
            return False
        async with self.sessions() as session:
            await record_i2v_worker_deployment(
                session,
                registration=I2VWorkerDeploymentRegistration(
                    provider="salad",
                    provider_group_id=observation.group_id,
                    provider_instance_id=observation.instance_id,
                    state=observation.state,
                    gpu_class=self.config.salad.gpu_class_name,
                    worker_image_digest=self.config.salad.worker_image,
                    last_heartbeat_at=now,
                    metadata=metadata,
                ),
                now=now,
            )
        return True

    async def _should_stop_warm_group(
        self,
        observation: I2VProviderObservation,
        *,
        now: datetime,
    ) -> bool:
        idle_seconds = self.config.salad.warm_idle_seconds
        if idle_seconds is None or observation.state != I2VWorkerDeploymentState.READY:
            return False
        async with self.sessions() as session:
            deployment = await session.scalar(
                select(I2VWorkerDeployment).where(
                    I2VWorkerDeployment.provider == "salad",
                    I2VWorkerDeployment.provider_group_id == observation.group_id,
                )
            )
            if deployment is None:
                return False
            idle_since = deployment.deployment_metadata.get("idle_since")
        if not isinstance(idle_since, str):
            return False
        try:
            idle_at = _as_utc(datetime.fromisoformat(idle_since))
        except ValueError:
            return False
        return now >= idle_at + timedelta(seconds=idle_seconds)


def _unsubmitted_metadata(submission_key: str) -> JSONObject:
    return {
        "schema": "i2v-runtime-attempt/v1",
        "submission_key": submission_key,
        "submission_state": "unsubmitted",
    }


def _submission_key(job: I2VJobSnapshot, attempt: I2VAttemptSnapshot) -> str:
    stored = attempt.request_metadata.get("submission_key")
    calculated = canonical_sha256(
        {
            "schema": "i2v-salad-submission-key/v1",
            "job_id": str(job.job_id),
            "attempt_id": str(attempt.attempt_id),
            "attempt_no": attempt.attempt_no,
            "request_sha256": job.request_sha256,
        }
    )
    if stored is not None and stored != calculated:
        raise I2VRuntimeError("stored I2V submission identity is invalid")
    return calculated


def _lease_expired(job: I2VJobSnapshot, *, now: datetime) -> bool:
    return job.lease_expires_at is None or job.lease_expires_at <= now


def _validate_remote_identity(
    metadata: JSONObject,
    job: I2VJobSnapshot,
    attempt: I2VAttemptSnapshot,
    submission_key: str,
) -> None:
    expected = i2v_submission_metadata(
        job_id=job.job_id,
        attempt_id=attempt.attempt_id,
        submission_key=submission_key,
        request_sha256=job.request_sha256,
    )
    if any(metadata.get(key) != value for key, value in expected.items()):
        raise I2VRuntimeError("Salad I2V job identity does not match the durable attempt")


def _validate_worker_result_identity(
    value: JSONValue,
    *,
    job: I2VJobSnapshot,
    attempt: I2VAttemptSnapshot,
) -> None:
    if (
        not isinstance(value, dict)
        or value.get("schema") not in (I2V_WORKER_OUTPUT_SCHEMA, "i2v-salad-result/v1")
        or value.get("job_id") != str(job.job_id)
        or value.get("attempt_id") != str(attempt.attempt_id)
        or value.get("request_sha256") != job.request_sha256
    ):
        raise I2VRuntimeError("I2V worker result identity does not match the durable attempt")


def _safe_attempt_metadata(
    attempt: I2VAttemptSnapshot,
    *,
    submission_key: str,
    provider_job_id: str,
    provider_status: SaladJobStatus,
    now: datetime,
) -> dict[str, JSONValue]:
    metadata = dict(attempt.request_metadata)
    metadata.update(
        {
            "schema": "i2v-runtime-attempt/v1",
            "submission_key": submission_key,
            "submission_state": "submitted",
            "provider_job_id": provider_job_id,
            "provider_status": provider_status.value,
            "provider_observed_at": now.isoformat(),
            "provider_absence_confirmations": 0,
        }
    )
    return cast(dict[str, JSONValue], metadata)


def _worker_settings_snapshot(settings: Mapping[str, object]) -> dict[str, object]:
    """Keep baseline jobs compatible during a control-plane-first worker rollout."""
    from gen_automation.i2v_worker.h3_sampling import H3_EXPERT_DEFAULTS

    snapshot = dict(settings)
    if snapshot.get("h3_model_variant") == "eros_v1":
        # v1 defaults differ from the historical wire defaults: preserve explicit
        # overrides such as simple second-pass scheduler or reference aspect off.
        return snapshot
    if snapshot.get("h3_lokken") is None:
        snapshot.pop("h3_lokken", None)
    if snapshot.get("h3_model_variant") in (None, "turbo_v2"):
        snapshot.pop("h3_model_variant", None)
    if snapshot.get("h3_image_mode", "reference") == "reference":
        snapshot.pop("h3_image_mode", None)
    beta7 = snapshot.get("h3_model_variant") in {"eros_beta7", "eros_beta7_lokken"}
    if not beta7 and snapshot.get("h3_attention_backend", "default") == "default":
        snapshot.pop("h3_attention_backend", None)
    if snapshot.get("h3_latent_contrast", 1.0) == 1.0:
        snapshot.pop("h3_latent_contrast", None)
    for name, default in H3_EXPERT_DEFAULTS.items():
        # Variant defaults differ from the legacy defaults. Keep explicit
        # values so normalization cannot silently change a frozen job.
        if name == "h3_refine_steps" and snapshot.get("h3_model_variant") in {
            "eros_beta5",
            "eros_beta7",
            "eros_beta7_lokken",
        }:
            continue
        if beta7 and name == "h3_refine_denoise":
            continue
        if snapshot.get(name, default) == default:
            snapshot.pop(name, None)
    if not snapshot.get("h3_loras"):
        snapshot.pop("h3_loras", None)
    if not snapshot.get("match_source_resolution"):
        snapshot.pop("match_source_resolution", None)
    if not snapshot.get("h3_save_base_video"):
        snapshot.pop("h3_save_base_video", None)
    return snapshot


def _validate_fresh_grants(
    additions: Mapping[str, JSONValue],
    *,
    job: I2VJobSnapshot,
    attempt: I2VAttemptSnapshot,
    output_prefix: str,
    now: datetime,
) -> None:
    expected_fields = {"input_grant", "output_grant"}
    if job.settings_snapshot.get("h3_save_base_video"):
        expected_fields.add("base_video_grant")
    if job.settings_snapshot.get("h3_loras"):
        expected_fields.add("h3_lora_grants")
    if set(additions) != expected_fields:
        raise I2VRuntimeConfigurationError(
            "I2V input builder must return only the expected fresh media and LoRA grants"
        )
    if "h3_lora_grants" in additions:
        try:
            grants = TypeAdapter(list[H3LoraGrant]).validate_python(additions["h3_lora_grants"])
            selections = TypeAdapter(list[H3LoraSelection]).validate_python(
                job.settings_snapshot["h3_loras"]
            )
        except ValidationError:
            raise I2VRuntimeConfigurationError("H3 LoRA grants are invalid") from None
        if [(item.artifact_id, item.sha256) for item in grants] != [
            (item.artifact_id, item.sha256) for item in selections
        ] or any(
            item.download.url.scheme != "https"
            or item.download.expires_at.tzinfo is None
            or item.download.expires_at <= now
            for item in grants
        ):
            raise I2VRuntimeConfigurationError("H3 LoRA grants do not match the frozen job")
    input_grant = additions.get("input_grant")
    output_grant = additions.get("output_grant")
    if "base_video_grant" in additions:
        from gen_automation.i2v_worker.models import UploadGrant

        try:
            base = UploadGrant.model_validate(additions["base_video_grant"])
        except ValidationError:
            raise I2VRuntimeConfigurationError("diagnostic grant is invalid") from None
        if (
            not isinstance(output_grant, dict)
            or base.storage_bucket != output_grant.get("storage_bucket")
            or base.storage_backend != output_grant.get("storage_backend")
            or base.object_key != f"{output_prefix}/{job.job_id}/{attempt.attempt_id}.base.mp4"
            or base.url.scheme != "https"
            or base.expires_at.tzinfo is None
            or base.expires_at <= now
        ):
            raise I2VRuntimeConfigurationError("diagnostic grant does not match this attempt")
    if not isinstance(input_grant, dict) or input_grant.get("method") != "GET":
        raise I2VRuntimeConfigurationError("I2V input grant must be a GET grant")
    if not isinstance(output_grant, dict) or output_grant.get("method") != "PUT":
        raise I2VRuntimeConfigurationError("I2V output grant must be a PUT grant")
    for label, grant in (("input", input_grant), ("output", output_grant)):
        url = grant.get("url")
        expires_at = grant.get("expires_at")
        if not isinstance(url, str) or urlsplit(url).scheme != "https":
            raise I2VRuntimeConfigurationError(f"I2V {label} grant must use HTTPS")
        if not isinstance(expires_at, str):
            raise I2VRuntimeConfigurationError(f"I2V {label} grant expiry is missing")
        try:
            expiry = _as_utc(datetime.fromisoformat(expires_at.replace("Z", "+00:00")))
        except ValueError as error:
            raise I2VRuntimeConfigurationError(f"I2V {label} grant expiry is invalid") from error
        if expiry <= now:
            raise I2VRuntimeConfigurationError(f"I2V {label} grant is already expired")
    expected_key = f"{output_prefix}/{job.job_id}/{attempt.attempt_id}.mp4"
    if output_grant.get("object_key") != expected_key:
        raise I2VRuntimeConfigurationError("I2V output grant object key is not deterministic")
    headers = output_grant.get("headers")
    if not isinstance(headers, dict) or headers.get("Content-Type") != "video/mp4":
        raise I2VRuntimeConfigurationError("I2V output grant must bind video/mp4")
    for field_name in ("storage_backend", "storage_bucket"):
        if not isinstance(output_grant.get(field_name), str) or not output_grant[field_name]:
            raise I2VRuntimeConfigurationError(f"I2V output grant {field_name} is missing")


def _worker_input_snapshot(value: Mapping[str, object]) -> dict[str, object]:
    names = (
        "storage_backend",
        "storage_bucket",
        "object_key",
        "object_version_id",
        "sha256",
        "content_type",
        "width",
        "height",
        "byte_size",
    )
    normalized = {name: value.get(name) for name in names}
    if (
        normalized["storage_backend"] != "s3"
        or not isinstance(normalized["storage_bucket"], str)
        or not isinstance(normalized["object_key"], str)
        or not isinstance(normalized["object_version_id"], str)
        or not isinstance(normalized["sha256"], str)
        or not isinstance(normalized["content_type"], str)
        or not isinstance(normalized["width"], int)
        or not isinstance(normalized["height"], int)
        or not isinstance(normalized["byte_size"], int)
    ):
        raise I2VRuntimeConfigurationError("durable I2V input snapshot is invalid")
    return normalized


def _dispatch_eligible(
    value: Mapping[str, object],
    *,
    reviewed_loras_enabled: bool,
    profile: str = "wan22",
    h3_model_variant: str = "turbo_v2",
) -> bool:
    from gen_automation.i2v_worker.h3_variants import h3_job_matches_variant

    if value.get("profile", "wan22") != profile:
        return False
    if not h3_job_matches_variant(value, h3_model_variant):
        return False
    kind = classify_i2v_lora_settings(value)
    return kind == I2VLoraSettingsKind.BASELINE or (
        kind == I2VLoraSettingsKind.REVIEWED and reviewed_loras_enabled
    )


def _job_snapshot(job: I2VJob) -> I2VJobSnapshot:
    return I2VJobSnapshot(
        job_id=UUID(str(job.id)),
        created_by_user_id=UUID(str(job.created_by_user_id)),
        input_id=UUID(str(job.input_id)),
        preset_id=UUID(str(job.preset_id)) if job.preset_id is not None else None,
        positive_prompt=job.positive_prompt,
        negative_prompt=job.negative_prompt,
        input_snapshot=dict(job.input_snapshot),
        preset_snapshot=dict(job.preset_snapshot),
        settings_snapshot=dict(job.settings_snapshot),
        request_sha256=job.request_sha256,
        state=job.state,
        queue_position=job.queue_position,
        attempt_count=job.attempt_count,
        lease_owner=job.lease_owner,
        lease_expires_at=_optional_utc(job.lease_expires_at),
        cancel_requested_at=_optional_utc(job.cancel_requested_at),
        completed_at=_optional_utc(job.completed_at),
        last_error_code=job.last_error_code,
        last_error_detail=job.last_error_detail,
        created_at=_as_utc(job.created_at),
        updated_at=_as_utc(job.updated_at),
    )


def _attempt_snapshot(attempt: I2VAttempt) -> I2VAttemptSnapshot:
    return I2VAttemptSnapshot(
        attempt_id=UUID(str(attempt.id)),
        job_id=UUID(str(attempt.job_id)),
        worker_deployment_id=(
            UUID(str(attempt.worker_deployment_id))
            if attempt.worker_deployment_id is not None
            else None
        ),
        attempt_no=attempt.attempt_no,
        state=attempt.state,
        worker_id=attempt.worker_id,
        worker_image_digest=attempt.worker_image_digest,
        provider_job_id=attempt.provider_job_id,
        request_metadata=dict(attempt.request_metadata),
        response_metadata=dict(attempt.response_metadata),
        started_at=_optional_utc(attempt.started_at),
        completed_at=_optional_utc(attempt.completed_at),
        error_code=attempt.error_code,
        error_detail=attempt.error_detail,
        created_at=_as_utc(attempt.created_at),
        updated_at=_as_utc(attempt.updated_at),
    )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _is_valid_idle_since(value: object, *, now: datetime) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return False
        return parsed.astimezone(UTC) <= now
    except (OverflowError, ValueError):
        return False


def _optional_utc(value: datetime | None) -> datetime | None:
    return _as_utc(value) if value is not None else None
