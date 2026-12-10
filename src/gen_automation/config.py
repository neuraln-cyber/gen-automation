import hashlib
import json
import re
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from ipaddress import IPv4Network, IPv6Network, ip_network
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import SplitResult, urlsplit
from uuid import UUID

from pydantic import AnyHttpUrl, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from gen_automation.auth.security import SecretEncryptionError, TotpSecretCipher
from gen_automation.domain.deliverability import PATREON_MAX_ARCHIVE_BYTES
from gen_automation.domain.enums import SemanticEnforcementMode
from gen_automation.domain.private_delivery import PrivateDeliveryRoute
from gen_automation.domain.runtime_bindings import (
    WORKER_ALLOWED_UPLOAD_ORIGIN_BINDING,
    WORKER_ARTIFACT_BUCKET_BINDING,
    WORKER_ARTIFACT_REGION_BINDING,
    WORKER_DYNAMIC_MANIFEST_MAX_BYTES,
    WORKER_MODEL_MANIFEST_JSON_BINDING,
    WORKER_MODEL_MANIFEST_SHA256_BINDING,
)
from gen_automation.domain.signing import (
    SigningMaterialError,
    derive_public_key,
    validate_private_key,
)
from gen_automation.i2v_worker.h3_variants import (
    H3Variant,
    h3_eros_beta7_models_match,
    h3_eros_models_match,
    h3_lokken_models_match,
    h3_manifest_matches_variant,
    h3_native_models_match,
    h3_v1_models_match,
)
from gen_automation.i2v_worker.manifest_contract import validated_i2v_manifest_objects

LOCAL_SESSION_SECRET = "local-development-only"  # noqa: S105
SALAD_API_BASE_URL = "https://api.salad.com/api/public"
SALAD_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,61}[a-z0-9]$")
SALAD_WORKER_IMAGE_PATTERN = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")
RUNPOD_ENDPOINT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{5,64}$")
RUNPOD_API_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._-]{20,512}$")
WORKER_SIGNING_KEY_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
WORKER_ARTIFACT_BUCKET_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,254}$")
AWS_IAM_ROLE_ARN_PATTERN = (
    r"^arn:(?:aws|aws-us-gov|aws-cn):iam::[0-9]{12}:role/"
    r"[A-Za-z0-9+=,.@_/-]{1,512}$"
)
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
X_OAUTH_SECRET_REFERENCE_PATTERN = (
    r"^aws-secrets-manager://arn:(?:aws|aws-us-gov|aws-cn):secretsmanager:"  # noqa: S105
    r"[a-z0-9-]{3,32}:[0-9]{12}:secret:"
    r"[A-Za-z0-9._/-]{1,400}-[A-Za-z0-9]{6}$"
)
CIVITAI_SECRET_REFERENCE_PATTERN = (
    r"^aws-secrets-manager://arn:(?:aws|aws-us-gov|aws-cn):secretsmanager:"  # noqa: S105
    r"[a-z0-9-]{3,32}:[0-9]{12}:secret:"
    r"[A-Za-z0-9._/-]{1,400}-[A-Za-z0-9]{6}$"
)
SALAD_DEPLOYMENT_REQUESTS_PER_CYCLE = 6
# Attempt reconcile may scan eight list pages and then cancel the matched job.
SALAD_RECONCILIATION_REQUESTS_PER_CYCLE = 9
SALAD_OPERATION_TIMEOUT_MARGIN_SECONDS = 5
SALAD_ATTEMPT_WATCHDOG_SIGNATURE_MARGIN_SECONDS = 300
BACKGROUND_MAX_DELAY_JITTER_MULTIPLIER = 1.2
MAX_TRUSTED_PROXY_CIDRS = 64

type TrustedProxyNetwork = IPv4Network | IPv6Network


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class I2VRunPodMode(StrEnum):
    SERVERLESS = "serverless"
    POD = "pod"


class SaladContainerPriority(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    BATCH = "batch"


class XAuthMode(StrEnum):
    OAUTH2 = "oauth2"
    OAUTH1 = "oauth1"


def _secret_value(value: SecretStr | None) -> str | None:
    if value is None:
        return None
    raw_value = value.get_secret_value()
    return raw_value if raw_value.strip() else None


def _split_https_url(value: str) -> SplitResult | None:
    if (
        not value
        or "\\" in value
        or any(character.isspace() or ord(character) < 32 for character in value)
    ):
        return None
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return None
    return parsed


def _is_https_origin(value: str) -> bool:
    parsed = _split_https_url(value)
    return parsed is not None and parsed.path in {"", "/"} and not parsed.query


def _is_https_url(value: str) -> bool:
    parsed = _split_https_url(value)
    return parsed is not None and not parsed.query


def _is_protected_semantic_endpoint_url(value: str) -> bool:
    """Allow public TLS or the one host-local gateway route used in staging.

    The loopback exception is intentionally exact: it cannot name a DNS host,
    carry credentials, change ports, or address any other local service.
    """

    if _is_https_url(value):
        return True
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "http"
        and parsed.hostname == "127.0.0.1"
        and parsed.port == 8091
        and parsed.path == "/v1/anatomy/assess"
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    )


def _parse_trusted_proxy_cidrs(
    values: tuple[str, ...],
) -> tuple[TrustedProxyNetwork, ...]:
    networks: list[TrustedProxyNetwork] = []
    canonical_networks: set[str] = set()
    for value in values:
        if (
            not value
            or value != value.strip()
            or len(value) > 128
            or any(ord(character) < 32 for character in value)
        ):
            raise ValueError("trusted proxy CIDR is invalid")
        try:
            network = ip_network(value, strict=True)
        except ValueError:
            raise ValueError("trusted proxy CIDR is invalid") from None
        if network.prefixlen == 0:
            raise ValueError("trusted proxy CIDR must not trust the entire address space")
        canonical = str(network)
        if canonical in canonical_networks:
            raise ValueError("trusted proxy CIDRs must be unique")
        canonical_networks.add(canonical)
        networks.append(network)
    return tuple(networks)


def _valid_mega_remote_root(value: str) -> bool:
    if value == "/":
        return True
    if (
        not value
        or not value.startswith("/")
        or len(value) > 1024
        or value != value.rstrip("/")
        or "\\" in value
        or "//" in value
        or any(character in value for character in ("\x00", "\r", "\n", "*", "?"))
    ):
        return False
    path = PurePosixPath(value)
    return str(path) == value and all(part not in {".", ".."} for part in path.parts)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GEN_AUTOMATION_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    app_name: str = "Gen Automation"
    environment: Environment = Environment.LOCAL
    log_level: str = "INFO"
    public_base_url: AnyHttpUrl = AnyHttpUrl("http://127.0.0.1:8000")
    database_url: str = "sqlite+aiosqlite:///:memory:"
    session_secret: SecretStr = SecretStr(LOCAL_SESSION_SECRET)
    auto_create_schema: bool = False
    auth_enabled: bool = False
    auth_development_bypass_enabled: bool = False
    auth_require_totp: bool = True
    auth_dashboard_password_owner_id: UUID | None = None
    auth_totp_active_key_id: str | None = None
    auth_totp_encryption_keys: dict[str, SecretStr] = Field(default_factory=dict)
    auth_session_absolute_seconds: int = Field(default=12 * 60 * 60, ge=900, le=90 * 86400)
    auth_session_idle_seconds: int = Field(default=30 * 60, ge=300, le=30 * 86400)
    auth_recent_auth_seconds: int = Field(default=10 * 60, ge=60, le=3600)
    auth_login_window_seconds: int = Field(default=15 * 60, ge=60, le=3600)
    auth_login_max_failures: int = Field(default=5, ge=3, le=20)
    auth_login_lockout_seconds: int = Field(default=15 * 60, ge=60, le=86400)
    auth_enrollment_invite_ttl_seconds: int = Field(
        default=24 * 60 * 60,
        ge=10 * 60,
        le=7 * 24 * 60 * 60,
    )
    trusted_proxy_cidrs: tuple[str, ...] = Field(
        default=(),
        max_length=MAX_TRUSTED_PROXY_CIDRS,
    )
    ingress_rate_limit_configured: bool = False
    ingress_request_guards_configured: bool = False
    background_runtime_enabled: bool = False
    background_poll_interval_seconds: float = Field(default=2.0, ge=0.05, le=60)
    background_error_backoff_max_seconds: float = Field(default=60, ge=1, le=300)
    background_submit_timeout_seconds: float = Field(default=180, ge=5, le=600)
    background_deployment_timeout_seconds: float = Field(default=210, ge=5, le=600)
    background_reconcile_timeout_seconds: float = Field(default=300, ge=5, le=600)
    background_inbox_timeout_seconds: float = Field(default=30, ge=1, le=300)
    background_collection_timeout_seconds: float = Field(default=300, ge=5, le=1800)
    quality_scoring_enabled: bool = False
    background_quality_timeout_seconds: float = Field(default=75, ge=10, le=600)
    background_quality_analysis_timeout_seconds: float = Field(default=45, ge=1, le=300)
    background_quality_memory_limit_bytes: int = Field(
        default=768 * 1024 * 1024,
        ge=256 * 1024 * 1024,
        le=4 * 1024 * 1024 * 1024,
    )
    background_quality_lease_seconds: int = Field(default=120, ge=10, le=3600)
    background_quality_max_attempts: int = Field(default=3, ge=1, le=10)
    background_quality_retry_base_seconds: int = Field(default=30, ge=1, le=3600)
    background_quality_retry_max_seconds: int = Field(default=900, ge=1, le=86400)
    semantic_anatomy_enabled: bool = False
    semantic_anatomy_mode: SemanticEnforcementMode = SemanticEnforcementMode.SHADOW
    semantic_anatomy_endpoint_url: AnyHttpUrl | None = None
    semantic_anatomy_model: str = Field(
        default="Qwen/Qwen3-VL-8B-Instruct",
        min_length=1,
        max_length=200,
    )
    semantic_anatomy_model_revision: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
    )
    # The environment variable keeps its original name for deployment compatibility;
    # scheduling enforces this bound independently for each scoring run.
    semantic_anatomy_max_assessments_per_profile: int = Field(
        default=0,
        ge=0,
        le=10_000,
    )
    semantic_anatomy_asset_allowlist: tuple[UUID, ...] = Field(
        default=(),
        max_length=10_000,
    )
    semantic_anatomy_severe_confidence_micros: int = Field(
        default=900_000,
        ge=0,
        le=1_000_000,
    )
    semantic_learning_enabled: bool = True
    background_semantic_learning_timeout_seconds: float = Field(
        default=300,
        ge=30,
        le=1800,
    )
    background_semantic_learning_lease_seconds: int = Field(
        default=600,
        ge=60,
        le=3600,
    )
    background_semantic_timeout_seconds: float = Field(default=210, ge=15, le=900)
    background_semantic_request_timeout_seconds: float = Field(default=180, ge=10, le=840)
    background_semantic_lease_seconds: int = Field(default=300, ge=30, le=3600)
    background_semantic_max_attempts: int = Field(default=5, ge=1, le=10)
    background_semantic_retry_base_seconds: int = Field(default=30, ge=1, le=3600)
    background_semantic_retry_max_seconds: int = Field(default=120, ge=1, le=86400)
    derivative_rendering_enabled: bool = False
    background_derivative_timeout_seconds: float = Field(
        default=150,
        ge=10,
        le=900,
    )
    background_derivative_render_timeout_seconds: float = Field(
        default=120,
        ge=1,
        le=900,
    )
    background_derivative_memory_limit_bytes: int = Field(
        default=704 * 1024 * 1024,
        ge=704 * 1024 * 1024,
        le=8 * 1024 * 1024 * 1024,
    )
    background_derivative_lease_seconds: int = Field(
        default=300,
        ge=30,
        le=3600,
    )
    background_derivative_retry_base_seconds: int = Field(
        default=30,
        ge=1,
        le=3600,
    )
    background_derivative_retry_max_seconds: int = Field(
        default=900,
        ge=1,
        le=86400,
    )
    background_finished_set_archive_timeout_seconds: float = Field(
        default=840,
        ge=10,
        le=900,
    )
    background_finished_set_archive_lease_seconds: int = Field(
        default=1200,
        ge=30,
        le=3600,
    )
    background_finished_set_archive_retry_base_seconds: int = Field(
        default=30,
        ge=1,
        le=86400,
    )
    background_finished_set_archive_retry_max_seconds: int = Field(
        default=900,
        ge=1,
        le=7 * 86400,
    )
    background_finished_set_archive_max_archive_bytes: int = Field(
        default=160 * 1024 * 1024,
        ge=1024,
        # The current deterministic builder buffers input bytes plus one ZIP
        # part. Keep its configurable ceiling within the controller's safe
        # process-memory envelope; larger sets are split into more parts.
        le=160 * 1024 * 1024,
    )
    background_publication_timeout_seconds: float = Field(
        default=840,
        ge=10,
        le=900,
    )
    background_publication_lease_seconds: int = Field(
        default=1200,
        ge=30,
        le=3600,
    )
    background_publication_retry_base_seconds: int = Field(
        default=30,
        ge=1,
        le=86400,
    )
    background_publication_retry_max_seconds: int = Field(
        default=900,
        ge=1,
        le=7 * 86400,
    )
    background_publication_max_package_bytes: int = Field(
        default=160 * 1024 * 1024,
        ge=1024,
        le=5 * 1024 * 1024 * 1024,
    )
    mega_delivery_enabled: bool = False
    mega_profile_home: Path | None = None
    mega_remote_root: str = Field(default="/AutomatedSets", min_length=1, max_length=1024)
    background_mega_timeout_seconds: float = Field(
        default=660,
        ge=60,
        le=7200,
    )
    background_mega_command_timeout_seconds: float = Field(
        default=300,
        ge=1,
        le=3600,
    )
    background_mega_lease_seconds: int = Field(
        default=900,
        ge=120,
        le=7200,
    )
    background_mega_retry_base_seconds: int = Field(
        default=300,
        ge=1,
        le=7 * 86400,
    )
    background_mega_retry_max_seconds: int = Field(
        default=3600,
        ge=1,
        le=7 * 86400,
    )
    background_mega_max_package_bytes: int = Field(
        default=160 * 1024 * 1024,
        ge=1024,
        le=512 * 1024 * 1024,
    )
    background_mega_batch_size: int = Field(default=100, ge=1, le=100)
    lora_manager_enabled: bool = False
    civitai_api_key: SecretStr | None = None
    civitai_api_secret_reference: str | None = Field(
        default=None,
        pattern=CIVITAI_SECRET_REFERENCE_PATTERN,
        max_length=500,
    )
    lora_upload_presign_ttl_seconds: int = Field(default=900, ge=60, le=900)
    background_lora_import_timeout_seconds: float = Field(default=840, ge=30, le=900)
    background_lora_import_lease_seconds: int = Field(default=1200, ge=60, le=3600)
    background_lora_import_max_attempts: int = Field(default=3, ge=1, le=10)
    background_lora_import_retry_base_seconds: int = Field(default=30, ge=1, le=3600)
    background_lora_import_retry_max_seconds: int = Field(default=900, ge=1, le=86400)
    background_outbox_lease_seconds: int = Field(default=300, ge=10, le=3600)
    background_inbox_lease_seconds: int = Field(default=120, ge=10, le=3600)
    background_collection_lease_seconds: int = Field(default=900, ge=60, le=3600)
    background_reconciliation_interval_seconds: int = Field(default=30, ge=5, le=3600)
    background_retry_delay_seconds: int = Field(default=60, ge=1, le=3600)
    background_shutdown_grace_seconds: float = Field(default=30, ge=1, le=300)
    background_shutdown_cancel_seconds: float = Field(default=5, ge=0.1, le=60)
    background_readiness_failure_threshold: int = Field(default=3, ge=1, le=100)
    background_liveness_failure_threshold: int = Field(default=10, ge=1, le=100)
    background_loop_stale_after_seconds: float = Field(default=1200, ge=10, le=7200)
    gpu_allocation_enabled: bool = False
    publishing_enabled: bool = False
    patreon_browser_publishing_enabled: bool = False
    patreon_browser_sidecar_url: AnyHttpUrl | None = None
    patreon_browser_profile_reference: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
        max_length=64,
    )
    patreon_browser_shared_secret: SecretStr | None = None
    patreon_browser_timeout_seconds: float = Field(default=240, ge=10, le=840)
    x_creator_user_id: str | None = Field(
        default=None,
        pattern=r"^[1-9][0-9]{0,18}$",
        max_length=19,
    )
    x_oauth_secret_reference: str | None = Field(
        default=None,
        pattern=X_OAUTH_SECRET_REFERENCE_PATTERN,
        max_length=500,
    )
    x_auth_mode: XAuthMode = XAuthMode.OAUTH2
    x_oauth_request_timeout_seconds: float = Field(default=30, gt=0, le=60)
    x_oauth_lock_timeout_seconds: float = Field(default=15, gt=0, le=60)
    x_oauth_refresh_margin_seconds: int = Field(default=300, ge=30, le=1800)
    salad_enabled: bool = False
    salad_api_base_url: AnyHttpUrl = AnyHttpUrl(SALAD_API_BASE_URL)
    salad_api_key: SecretStr | None = None
    salad_organization: str | None = None
    salad_project: str | None = None
    salad_queue_name: str | None = None
    salad_container_group_name: str | None = None
    salad_webhook_secret: SecretStr | None = None
    salad_worker_image: str | None = None
    worker_signing_key_id: str | None = None
    worker_signing_private_key: SecretStr | None = None
    worker_signature_ttl_seconds: int = Field(default=7200, ge=5, le=7200)
    salad_attempt_watchdog_seconds: int = Field(default=105 * 60, ge=60, le=6900)
    # Once a manifest-bound worker has actually claimed a RUNNING queue job,
    # accepted output progress should arrive regularly. This shorter fence
    # recovers provider jobs orphaned by a container exit without weakening the
    # full runtime/signature envelope above.
    salad_output_progress_watchdog_seconds: int = Field(default=10 * 60, ge=300, le=3600)
    worker_upload_grant_ttl_seconds: int = Field(default=14400, ge=3600, le=14400)
    salad_worker_allowed_upload_origin: SecretStr | None = None
    salad_worker_model_manifest_json: SecretStr | None = None
    salad_worker_model_manifest_sha256: SecretStr | None = None
    salad_worker_artifact_bucket: SecretStr | None = None
    salad_worker_artifact_region: SecretStr | None = None
    salad_worker_artifact_endpoint_url: SecretStr | None = None
    salad_worker_artifact_delivery_domain: SecretStr | None = None
    salad_worker_artifact_role_arn: str | None = Field(
        default=None,
        pattern=AWS_IAM_ROLE_ARN_PATTERN,
        max_length=600,
    )
    salad_worker_artifact_access_key_id: SecretStr | None = None
    salad_worker_artifact_secret_access_key: SecretStr | None = None
    salad_worker_artifact_session_token: SecretStr | None = None
    salad_request_timeout_seconds: float = Field(default=30, ge=1, le=120)
    salad_webhook_max_body_bytes: int = Field(
        default=256 * 1024,
        ge=1024,
        le=1024 * 1024,
    )
    salad_container_priority: SaladContainerPriority = SaladContainerPriority.LOW
    salad_max_replicas: int = Field(default=1, ge=1, le=1)
    # Keep one running job plus two pending jobs in the local/provider pipeline.
    # That small FIFO runway prevents scale-to-zero gaps between ordered batches
    # without over-reserving the single-GPU budget or letting signed jobs wait
    # unnecessarily long in Salad.
    salad_max_queued_jobs: int = Field(default=3, ge=1, le=100)
    salad_gpu_class_ids: tuple[UUID, ...] = Field(default=(), max_length=16)
    salad_container_cpu: int = Field(default=4, ge=1, le=16)
    salad_container_memory_mb: int = Field(default=16 * 1024, ge=1024, le=64 * 1024)
    salad_container_storage_bytes: int = Field(
        default=50 * 1024 * 1024 * 1024,
        ge=10 * 1024 * 1024 * 1024,
        le=250 * 1024 * 1024 * 1024,
    )
    salad_max_hourly_cost_usd: Decimal = Field(
        default=Decimal("1.00"),
        gt=0,
        le=Decimal("100.00"),
        decimal_places=6,
    )
    salad_daily_budget_usd: Decimal = Field(
        default=Decimal("25.00"),
        gt=0,
        decimal_places=2,
    )
    salad_monthly_budget_usd: Decimal = Field(
        default=Decimal("250.00"),
        gt=0,
        decimal_places=2,
    )
    # Fresh image-to-video runtime. These settings are intentionally separate from
    # the retired VIDEO lane so the new DaSiWa worker can be deployed and reasoned
    # about as one self-contained system.
    i2v_enabled: bool = False
    i2v_profile: Literal["wan22", "minimax_h3"] = "wan22"
    i2v_h3_model_variant: H3Variant = "turbo_v2"
    i2v_h3_advanced_sampling_enabled: bool = False
    # No extra delivery subscription: reuse the image lane's private distribution.
    # Explicitly switch on for the new Salad rollout; old RunPod deployments are unchanged.
    i2v_require_private_delivery: bool = False
    # Optional operational watchdogs, not usage or spending caps. Unset by default.
    i2v_startup_timeout_seconds: int | None = Field(default=None, ge=60)
    i2v_execution_timeout_seconds: int | None = Field(default=None, ge=60)
    # Keep wire-incompatible dashboard controls closed until the matching
    # immutable worker image is running and ready.
    i2v_hires_profile_enabled: bool = False
    # Enable only after the immutable worker image contains every exact reviewed
    # paired LoRA artifact and exact bootstrap/readiness verification has passed.
    i2v_lora_worker_enabled: bool = False
    # Public submission gate. This remains closed while the capable worker's
    # exact artifacts and readiness identity are verified, and can be rolled
    # back without changing its manifest.
    i2v_lora_profile_enabled: bool = False
    i2v_h3_loras_enabled: bool = False
    # Enable only after the matching original-resolution worker is installed.
    i2v_h3_source_resolution_enabled: bool = False
    # Closed until the diagnostic-capable worker is installed; never queue a test.
    i2v_h3_diagnostics_enabled: bool = False
    # Enable only after activating a worker with native REF2VA + AddGuide support.
    i2v_h3_first_frame_enabled: bool = False
    # Open only after the beta57/Kitchen-capable worker has been activated.
    i2v_h3_eros_author_recipe_enabled: bool = False
    # Open only after the pinned output-contrast node is active on the worker.
    i2v_h3_latent_contrast_enabled: bool = False
    # RunPod is enabled only after its immutable worker and persistent model
    # volume have been verified. The false state keeps cutover/rollback atomic.
    i2v_runpod_enabled: bool = False
    i2v_runpod_mode: I2VRunPodMode = I2VRunPodMode.SERVERLESS
    i2v_runpod_endpoint_id: str | None = None
    i2v_runpod_network_volume_id: str | None = None
    i2v_runpod_api_key: SecretStr | None = None
    i2v_runpod_claim_url: AnyHttpUrl | None = None
    i2v_runpod_execution_timeout_seconds: int = Field(default=6 * 60 * 60, ge=60)
    i2v_runpod_submission_claim_timeout_seconds: int = Field(
        default=30 * 60,
        ge=60,
        le=60 * 60,
    )
    i2v_runpod_queue_timeout_seconds: int = Field(
        default=6 * 60 * 60,
        ge=60,
        le=6 * 60 * 60,
    )
    i2v_runpod_terminal_grace_seconds: int = Field(default=5 * 60, ge=30, le=30 * 60)
    i2v_runpod_job_ttl_seconds: int = Field(
        default=7 * 24 * 60 * 60,
        ge=60 * 60,
        le=7 * 24 * 60 * 60,
    )
    i2v_runpod_max_active_jobs: int = Field(default=1, ge=1, le=1)
    i2v_salad_queue_name: str = "i2v-jobs-v1"
    i2v_salad_container_group_name: str = "i2v-worker-v1"
    i2v_worker_image: str | None = None
    i2v_worker_source_revision: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{40}$",
    )
    # Digest of the immutable source object from which the reviewed private
    # manifest was prepared. This is deliberately distinct from
    # ``i2v_model_manifest_sha256``, which protects the exact compact JSON bytes
    # stored in the control-plane environment.
    i2v_private_manifest_source_sha256: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
    )
    i2v_salad_gpu_class_id: UUID | None = None
    i2v_salad_gpu_class_name: str = "RTX 5090 (32 GB)"
    i2v_salad_prefetch: int = Field(default=3, gt=0)
    # Crash-recovery ownership, renewed while provider work remains active;
    # this is not an execution deadline or a provider spending cap.
    i2v_worker_lease_seconds: int = Field(default=24 * 60 * 60, gt=0)
    # Legacy Salad fallback only, not RunPod: count ready time without queued
    # or active work. Explicitly retain a longer window if cold downloads cost more.
    i2v_warm_idle_seconds: int | None = Field(default=15 * 60, gt=0)
    i2v_salad_cpu: int = Field(default=8, gt=0)
    i2v_salad_memory_mb: int = Field(default=32 * 1024, gt=0)
    i2v_salad_storage_bytes: int = Field(default=250 * 1024 * 1024 * 1024, gt=0)
    i2v_salad_priority: SaladContainerPriority = SaladContainerPriority.HIGH
    i2v_salad_max_replicas: int = Field(default=1, gt=0)
    i2v_model_manifest_json: SecretStr | None = None
    i2v_model_manifest_sha256: SecretStr | None = None
    # Seven days is the maximum duration supported by SigV4 S3 presigned URLs.
    # It is a transport constraint, not an inference timeout or queue ceiling.
    i2v_object_grant_ttl_seconds: int = Field(
        default=7 * 24 * 60 * 60,
        ge=60 * 60,
        le=7 * 24 * 60 * 60,
    )
    i2v_output_prefix: str = Field(
        default="i2v/outputs",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,510}[A-Za-z0-9]$",
        max_length=512,
    )
    storage_enabled: bool = False
    storage_endpoint_url: AnyHttpUrl | None = None
    storage_delivery_domain: str | None = None
    storage_region: str = "us-east-1"
    storage_bucket: str | None = None
    storage_access_key_id: SecretStr | None = None
    storage_secret_access_key: SecretStr | None = None
    storage_session_token: SecretStr | None = None
    storage_presign_ttl_seconds: int = Field(default=10800, ge=60, le=14400)
    storage_verification_lease_seconds: int = Field(default=900, ge=60, le=3600)
    storage_max_image_bytes: int = Field(
        default=100 * 1024 * 1024,
        ge=1024,
        le=1024 * 1024 * 1024,
    )

    @model_validator(mode="after")
    def validate_environment_safety(self) -> "Settings":
        errors: list[str] = []
        protected_environment = self.environment in {
            Environment.STAGING,
            Environment.PRODUCTION,
        }
        if protected_environment:
            if not self.database_url.startswith("postgresql+psycopg://"):
                errors.append("staging and production require PostgreSQL via psycopg")
            if not str(self.public_base_url).startswith("https://"):
                errors.append("staging and production require an HTTPS public URL")
            secret = self.session_secret.get_secret_value()
            try:
                TotpSecretCipher({"session": secret}, active_key_id="session")
            except SecretEncryptionError:
                errors.append("staging and production require a random 32-byte session secret")
            if self.auto_create_schema:
                errors.append("automatic schema creation is forbidden outside local/test")
            if not self.auth_enabled:
                errors.append("staging and production require administrative authentication")
            if not self.trusted_proxy_cidrs:
                errors.append("staging and production require at least one trusted proxy CIDR")
            if not self.ingress_rate_limit_configured:
                errors.append(
                    "staging and production require an explicit ingress rate-limit assertion"
                )
            if not self.ingress_request_guards_configured:
                errors.append(
                    "staging and production require an explicit ingress request-guard assertion"
                )
            if not self.storage_enabled:
                errors.append("staging and production require private object storage")
            if self.storage_endpoint_url is not None and not str(
                self.storage_endpoint_url
            ).startswith("https://"):
                errors.append("staging and production require an HTTPS object-storage endpoint")

        if self.auth_development_bypass_enabled:
            if self.environment not in {Environment.LOCAL, Environment.TEST}:
                errors.append("authentication development bypass is forbidden outside local/test")
            if self.auth_enabled:
                errors.append(
                    "authentication development bypass and authentication are mutually exclusive"
                )

        try:
            _parse_trusted_proxy_cidrs(self.trusted_proxy_cidrs)
        except ValueError as error:
            errors.append(str(error))

        if self.auth_dashboard_password_owner_id is not None and (
            self.environment not in {Environment.STAGING, Environment.TEST}
            or not self.auth_enabled
            or not self.auth_require_totp
        ):
            errors.append("dashboard password login requires staging with authentication and TOTP")

        if self.auth_enabled:
            session_secret = self.session_secret.get_secret_value()
            try:
                TotpSecretCipher(
                    {"session": session_secret},
                    active_key_id="session",
                )
            except SecretEncryptionError:
                errors.append("enabled authentication requires a random 32-byte session secret")
            totp_keys = {
                key_id: key.get_secret_value()
                for key_id, key in self.auth_totp_encryption_keys.items()
            }
            try:
                TotpSecretCipher(
                    totp_keys,
                    active_key_id=self.auth_totp_active_key_id or "",
                )
            except SecretEncryptionError:
                errors.append("enabled authentication requires a valid TOTP encryption keyring")
            if self.auth_session_idle_seconds > self.auth_session_absolute_seconds:
                errors.append("authentication idle timeout cannot exceed absolute timeout")
            if self.auth_recent_auth_seconds > self.auth_session_idle_seconds:
                errors.append("recent-authentication window cannot exceed idle timeout")
            if self.environment == Environment.PRODUCTION and not self.auth_require_totp:
                errors.append("production authentication requires TOTP")

        if self.storage_enabled and not self.storage_bucket:
            errors.append("enabled object storage requires a bucket")
        for domain, bucket, region, endpoint, prefix in (
            (
                self.storage_delivery_domain,
                self.storage_bucket,
                self.storage_region,
                self.storage_endpoint_url,
                "assets",
            ),
            (
                _secret_value(self.salad_worker_artifact_delivery_domain),
                _secret_value(self.salad_worker_artifact_bucket),
                _secret_value(self.salad_worker_artifact_region),
                self.salad_worker_artifact_endpoint_url,
                "models",
            ),
        ):
            if domain is not None:
                if endpoint is not None:
                    errors.append("private delivery cannot use a custom storage endpoint")
                try:
                    PrivateDeliveryRoute(
                        domain,
                        bucket or "",
                        region or "",
                        "assets" if prefix == "assets" else "models",
                    )
                except ValueError as error:
                    errors.append(str(error))
        storage_access_key_configured = self.storage_access_key_id is not None
        storage_secret_key_configured = self.storage_secret_access_key is not None
        storage_session_token_configured = self.storage_session_token is not None
        if storage_access_key_configured != storage_secret_key_configured:
            errors.append("object-storage access key ID and secret must be provided together")
        if storage_session_token_configured and not (
            storage_access_key_configured and storage_secret_key_configured
        ):
            errors.append("object-storage session token requires an access key ID and secret")
        if self.quality_scoring_enabled and not self.storage_enabled:
            errors.append("automatic quality scoring requires private object storage")
        if self.quality_scoring_enabled and not self.background_runtime_enabled:
            errors.append("automatic quality scoring requires the background runtime")
        if self.background_quality_retry_max_seconds < self.background_quality_retry_base_seconds:
            errors.append("quality retry maximum cannot be lower than its base delay")
        if (
            self.background_quality_timeout_seconds
            < self.background_quality_analysis_timeout_seconds + 5
        ):
            errors.append("quality cycle timeout must cover isolated analysis plus cleanup")
        if self.semantic_anatomy_enabled:
            if not self.storage_enabled:
                errors.append("semantic anatomy QC requires private object storage")
            if not self.background_runtime_enabled:
                errors.append("semantic anatomy QC requires the background runtime")
            if not self.quality_scoring_enabled:
                errors.append("semantic anatomy QC requires automatic quality scoring")
            if self.semantic_anatomy_endpoint_url is None:
                errors.append("semantic anatomy QC requires a private VLM endpoint")
            elif protected_environment and not _is_protected_semantic_endpoint_url(
                str(self.semantic_anatomy_endpoint_url)
            ):
                errors.append(
                    "staging and production semantic VLM endpoints require HTTPS or the "
                    "exact loopback semantic-gateway endpoint"
                )
            if self.semantic_anatomy_model_revision is None:
                errors.append("semantic anatomy QC requires a pinned model revision")
            if self.semantic_anatomy_max_assessments_per_profile <= 0:
                errors.append(
                    "semantic anatomy QC requires a positive per-scoring-run assessment limit"
                )
        if self.background_semantic_retry_max_seconds < self.background_semantic_retry_base_seconds:
            errors.append("semantic retry maximum cannot be lower than its base delay")
        if (
            self.background_semantic_timeout_seconds
            < self.background_semantic_request_timeout_seconds + 10
        ):
            errors.append("semantic cycle timeout must cover the VLM request plus cleanup")
        if (
            self.semantic_anatomy_enabled
            and self.background_semantic_lease_seconds <= self.background_semantic_timeout_seconds
        ):
            errors.append("semantic lease must exceed the semantic cycle timeout")
        if (
            self.semantic_learning_enabled
            and self.background_semantic_learning_lease_seconds
            <= self.background_semantic_learning_timeout_seconds
        ):
            errors.append("semantic learning lease must exceed the training cycle timeout")
        if self.derivative_rendering_enabled and not self.storage_enabled:
            errors.append("automatic derivative rendering requires private object storage")
        if self.derivative_rendering_enabled and not self.background_runtime_enabled:
            errors.append("automatic derivative rendering requires the background runtime")
        if (
            self.background_derivative_retry_max_seconds
            < self.background_derivative_retry_base_seconds
        ):
            errors.append("derivative retry maximum cannot be lower than its base delay")
        if (
            self.background_derivative_timeout_seconds
            < self.background_derivative_render_timeout_seconds + 15
        ):
            errors.append("derivative cycle timeout must cover isolated rendering plus cleanup")
        if (
            self.background_finished_set_archive_retry_max_seconds
            < self.background_finished_set_archive_retry_base_seconds
        ):
            errors.append("finished-set archive retry maximum cannot be lower than its base delay")
        if (
            self.storage_enabled
            and self.background_finished_set_archive_lease_seconds
            <= self.background_finished_set_archive_timeout_seconds + 5
        ):
            errors.append(
                "finished-set archive lease must exceed the supervised archive cycle timeout"
            )
        if self.publishing_enabled and not self.storage_enabled:
            errors.append("publication orchestration requires private object storage")
        if self.publishing_enabled and not self.background_runtime_enabled:
            errors.append("publication orchestration requires the background runtime")
        if (
            self.publishing_enabled
            and self.background_publication_max_package_bytes != PATREON_MAX_ARCHIVE_BYTES
        ):
            errors.append(
                "enabled publication package capacity must equal the shared "
                f"{PATREON_MAX_ARCHIVE_BYTES}-byte Patreon archive cap"
            )
        if self.patreon_browser_publishing_enabled:
            if not self.publishing_enabled:
                errors.append("Patreon browser publishing requires publication orchestration")
            if self.patreon_browser_sidecar_url is None:
                errors.append("Patreon browser publishing requires a sidecar URL")
            if self.patreon_browser_profile_reference is None:
                errors.append("Patreon browser publishing requires a browser profile reference")
            shared_secret = _secret_value(self.patreon_browser_shared_secret)
            try:
                shared_secret_bytes = shared_secret.encode("utf-8") if shared_secret else b""
            except UnicodeEncodeError:
                shared_secret_bytes = b""
            if not 32 <= len(shared_secret_bytes) <= 4096:
                errors.append("Patreon browser publishing requires a 32-4096 byte shared secret")
            if self.patreon_browser_timeout_seconds >= self.background_publication_timeout_seconds:
                errors.append(
                    "Patreon browser timeout must be lower than the publication cycle timeout"
                )
        x_oauth_reference_configured = self.x_oauth_secret_reference is not None
        x_creator_binding_configured = self.x_creator_user_id is not None
        if x_oauth_reference_configured != x_creator_binding_configured:
            errors.append(
                "X OAuth secret reference and creator user ID must be configured together"
            )
        if (
            x_oauth_reference_configured
            and self.x_auth_mode == XAuthMode.OAUTH2
            and not self.database_url.startswith("postgresql+psycopg://")
        ):
            errors.append("X OAuth credential serialization requires PostgreSQL via psycopg")
        if (
            self.background_publication_retry_max_seconds
            < self.background_publication_retry_base_seconds
        ):
            errors.append("publication retry maximum cannot be lower than its base delay")
        if self.mega_delivery_enabled:
            if not self.storage_enabled:
                errors.append("MEGA completed-set delivery requires private object storage")
            if not self.background_runtime_enabled:
                errors.append("MEGA completed-set delivery requires the background runtime")
            if self.mega_profile_home is None:
                errors.append(
                    "MEGA completed-set delivery requires a pre-authenticated profile HOME"
                )
            else:
                profile_home = self.mega_profile_home
                if not profile_home.is_absolute() or profile_home == Path(profile_home.anchor):
                    errors.append("MEGA profile HOME must be an absolute non-root directory")
            if not _valid_mega_remote_root(self.mega_remote_root):
                errors.append("MEGA remote root must be a normalized absolute remote path")
            if (
                self.background_mega_max_package_bytes
                < self.background_finished_set_archive_max_archive_bytes
            ):
                errors.append(
                    "MEGA source-part capacity must cover the configured "
                    "finished-set archive part capacity"
                )
        if self.background_mega_retry_max_seconds < self.background_mega_retry_base_seconds:
            errors.append("MEGA retry maximum cannot be lower than its base delay")
        if (
            self.mega_delivery_enabled
            and self.background_mega_timeout_seconds
            < (2 * self.background_mega_command_timeout_seconds) + 60
        ):
            errors.append(
                "MEGA cycle timeout must cover one batched upload, control-file verification, "
                "and cleanup"
            )
        if self.lora_manager_enabled:
            if not self.background_runtime_enabled:
                errors.append("LoRA management requires the background runtime")
            artifact_bucket = _secret_value(self.salad_worker_artifact_bucket)
            artifact_region = _secret_value(self.salad_worker_artifact_region)
            if not artifact_bucket or not artifact_region:
                errors.append("LoRA management requires the private worker artifact store")
            manifest_json = _secret_value(self.salad_worker_model_manifest_json)
            manifest_sha256 = _secret_value(self.salad_worker_model_manifest_sha256)
            if manifest_json is None or manifest_sha256 is None:
                errors.append("LoRA management requires the pinned worker artifact manifest")
            else:
                try:
                    from gen_automation.gpu_worker.bootstrap import (
                        WorkerBootstrapConfigurationError,
                        load_artifact_manifest,
                    )

                    manifest = load_artifact_manifest(manifest_json)
                except (TypeError, ValueError, WorkerBootstrapConfigurationError):
                    errors.append("LoRA management worker artifact manifest is invalid")
                else:
                    if manifest.manifest_sha256 != manifest_sha256:
                        errors.append("LoRA management worker manifest digest does not match")
            if protected_environment and self.civitai_api_key is not None:
                errors.append(
                    "staging and production must load the Civitai API key from Secrets Manager"
                )
            if protected_environment and self.civitai_api_secret_reference is None:
                errors.append("staging and production LoRA management requires a Civitai secret")
            if self.civitai_api_key is None and self.civitai_api_secret_reference is None:
                errors.append("LoRA management requires a Civitai API credential")
            if (
                self.background_lora_import_retry_max_seconds
                < self.background_lora_import_retry_base_seconds
            ):
                errors.append("LoRA import retry maximum cannot be lower than its base delay")
            if (
                self.background_lora_import_lease_seconds
                <= self.background_lora_import_timeout_seconds
            ):
                errors.append("LoRA import lease must exceed the supervised cycle timeout")
        if self.gpu_allocation_enabled and not self.salad_enabled:
            errors.append("GPU allocation requires the SaladCloud integration")
        if self.gpu_allocation_enabled and not self.storage_enabled:
            errors.append("GPU allocation requires private object storage")
        if self.gpu_allocation_enabled:
            if not self.salad_gpu_class_ids:
                errors.append("GPU allocation requires at least one Salad GPU class ID")
            if len(set(self.salad_gpu_class_ids)) != len(self.salad_gpu_class_ids):
                errors.append("Salad GPU class IDs must be unique")
            if (
                self.worker_signing_key_id is None
                or WORKER_SIGNING_KEY_ID_PATTERN.fullmatch(self.worker_signing_key_id) is None
            ):
                errors.append("GPU allocation requires a valid worker signing key ID")
            worker_private_key = (
                self.worker_signing_private_key.get_secret_value()
                if self.worker_signing_private_key is not None
                else ""
            )
            try:
                validate_private_key(worker_private_key)
            except SigningMaterialError:
                errors.append("GPU allocation requires a valid Ed25519 private signing key")
            if self.worker_upload_grant_ttl_seconds < self.worker_signature_ttl_seconds + 3600:
                errors.append(
                    "worker upload grant TTL must cover signature TTL plus execution time"
                )
            if (
                self.salad_attempt_watchdog_seconds
                > self.worker_signature_ttl_seconds
                - SALAD_ATTEMPT_WATCHDOG_SIGNATURE_MARGIN_SECONDS
            ):
                errors.append(
                    "Salad attempt watchdog must expire at least "
                    f"{SALAD_ATTEMPT_WATCHDOG_SIGNATURE_MARGIN_SECONDS} seconds before "
                    "the worker signature TTL"
                )
            runtime_values = {
                WORKER_ALLOWED_UPLOAD_ORIGIN_BINDING: (self.salad_worker_allowed_upload_origin),
                WORKER_MODEL_MANIFEST_JSON_BINDING: (self.salad_worker_model_manifest_json),
                WORKER_MODEL_MANIFEST_SHA256_BINDING: (self.salad_worker_model_manifest_sha256),
                WORKER_ARTIFACT_BUCKET_BINDING: self.salad_worker_artifact_bucket,
                WORKER_ARTIFACT_REGION_BINDING: self.salad_worker_artifact_region,
            }
            missing_runtime_values = [
                name
                for name, value in runtime_values.items()
                if value is None or not value.get_secret_value().strip()
            ]
            if protected_environment and missing_runtime_values:
                errors.append(
                    "staging and production GPU allocation requires complete "
                    "Salad worker runtime bindings: " + ", ".join(sorted(missing_runtime_values))
                )
            if protected_environment and self.salad_worker_artifact_role_arn is None:
                errors.append(
                    "staging and production GPU allocation requires a Salad worker "
                    "artifact reader role ARN"
                )
        if self.i2v_lora_profile_enabled and not self.i2v_enabled:
            errors.append("I2V LoRA profile requires I2V")
        if self.i2v_h3_loras_enabled and (
            not self.i2v_enabled
            or self.i2v_profile != "minimax_h3"
            or not self.lora_manager_enabled
            or not self.i2v_hires_profile_enabled
        ):
            errors.append("Managed H3 LoRAs require the enabled H3 queue and LoRA manager")
        if self.i2v_lora_worker_enabled and not self.i2v_enabled:
            errors.append("I2V LoRA worker capability requires I2V")
        if self.i2v_lora_worker_enabled and self.i2v_worker_source_revision is None:
            errors.append("I2V LoRA worker capability requires an immutable source revision")
        if self.i2v_lora_worker_enabled and self.i2v_private_manifest_source_sha256 is None:
            errors.append("I2V LoRA worker capability requires an immutable source manifest digest")
        if self.i2v_lora_profile_enabled and not self.i2v_hires_profile_enabled:
            errors.append("I2V LoRA profile requires the matching high-resolution profile")
        if self.i2v_lora_profile_enabled and not self.i2v_lora_worker_enabled:
            errors.append("I2V LoRA profile requires a LoRA-capable worker")
        if self.i2v_enabled:
            if self.i2v_profile == "minimax_h3":
                if (
                    self.i2v_worker_source_revision is None
                    or self.i2v_private_manifest_source_sha256 is None
                ):
                    errors.append("MiniMax H3 requires immutable source and manifest identities")
                if self.i2v_runpod_enabled or self.i2v_lora_worker_enabled:
                    errors.append("MiniMax H3 requires the native Salad profile without WAN LoRAs")
                if not self.i2v_require_private_delivery:
                    errors.append("MiniMax H3 requires the existing private delivery route")
                if self.storage_delivery_domain != _secret_value(
                    self.salad_worker_artifact_delivery_domain
                ):
                    errors.append(
                        "MiniMax H3 model and media delivery must share the existing distribution"
                    )
            if self.i2v_require_private_delivery and not self.salad_worker_artifact_delivery_domain:
                errors.append("I2V private delivery requires the existing artifact delivery domain")
            if not self.storage_enabled:
                errors.append("I2V requires private object storage")
            if not self.background_runtime_enabled:
                errors.append("I2V requires the background runtime")
            if self.i2v_runpod_enabled:
                if self.i2v_runpod_mode == I2VRunPodMode.SERVERLESS:
                    if (
                        self.i2v_runpod_endpoint_id is None
                        or RUNPOD_ENDPOINT_ID_PATTERN.fullmatch(self.i2v_runpod_endpoint_id) is None
                    ):
                        errors.append("I2V requires a valid RunPod Serverless endpoint ID")
                else:
                    if (
                        self.i2v_runpod_network_volume_id is None
                        or RUNPOD_ENDPOINT_ID_PATTERN.fullmatch(self.i2v_runpod_network_volume_id)
                        is None
                    ):
                        errors.append("I2V Pod mode requires a valid RunPod network volume ID")
                    if self.i2v_runpod_endpoint_id is not None:
                        errors.append("I2V Pod mode must not configure a Serverless endpoint ID")
                runpod_api_key = _secret_value(self.i2v_runpod_api_key)
                if (
                    runpod_api_key is None
                    or RUNPOD_API_KEY_PATTERN.fullmatch(runpod_api_key) is None
                ):
                    errors.append("I2V requires a valid RunPod API key")
                claim_url = (
                    str(self.i2v_runpod_claim_url) if self.i2v_runpod_claim_url is not None else ""
                )
                claim_parts = _split_https_url(claim_url)
                if (
                    claim_parts is None
                    or claim_parts.path != "/api/v1/i2v/runpod/claim"
                    or claim_parts.query
                ):
                    errors.append("I2V requires the exact HTTPS RunPod claim callback URL")
                if self.i2v_runpod_job_ttl_seconds < self.i2v_runpod_execution_timeout_seconds:
                    errors.append("I2V RunPod job TTL must cover its execution timeout")
                if self.i2v_runpod_queue_timeout_seconds >= self.i2v_runpod_job_ttl_seconds:
                    errors.append("I2V RunPod queue timeout must be lower than its job TTL")
            else:
                if not self.salad_enabled:
                    errors.append("I2V rollback mode requires the SaladCloud integration")
                if self.i2v_salad_gpu_class_id is None:
                    errors.append("I2V rollback mode requires the exact Salad GPU class ID")
            if self.i2v_worker_image is None:
                errors.append("I2V requires an immutable worker image")
            elif SALAD_WORKER_IMAGE_PATTERN.fullmatch(self.i2v_worker_image) is None:
                errors.append("I2V worker image must be pinned by digest")

            manifest_json = _secret_value(self.i2v_model_manifest_json)
            manifest_sha256 = _secret_value(self.i2v_model_manifest_sha256)
            if manifest_json is None or manifest_sha256 is None:
                errors.append("I2V requires the exact private model manifest and digest")
            else:
                try:
                    decoded_manifest = json.loads(manifest_json)
                except (TypeError, ValueError):
                    errors.append("I2V private model manifest is invalid JSON")
                else:
                    if not isinstance(decoded_manifest, dict):
                        errors.append("I2V private model manifest must be a JSON object")
                    else:
                        try:
                            manifest_objects = validated_i2v_manifest_objects(
                                decoded_manifest,
                                reviewed_loras_enabled=self.i2v_lora_worker_enabled,
                                profile=self.i2v_profile,
                            )
                            if self.i2v_profile == "minimax_h3" and not h3_manifest_matches_variant(
                                manifest_objects["diffusion_model"], self.i2v_h3_model_variant
                            ):
                                errors.append("H3 recipe variant does not match the pinned model")
                            if self.i2v_profile == "minimax_h3" and (
                                self.i2v_h3_model_variant == "eros_beta5"
                                and not h3_eros_models_match(manifest_objects)
                            ):
                                errors.append("Eros H3 requires the exact reviewed model set")
                            if self.i2v_profile == "minimax_h3" and (
                                self.i2v_h3_model_variant == "eros_beta7"
                                and not h3_eros_beta7_models_match(manifest_objects)
                            ):
                                errors.append("Eros Beta 7 requires the exact reviewed model set")
                            if self.i2v_profile == "minimax_h3" and (
                                self.i2v_h3_model_variant == "eros_beta7_lokken"
                                and not h3_lokken_models_match(manifest_objects)
                            ):
                                errors.append("Lokken requires the exact reviewed HQ model set")
                            if self.i2v_profile == "minimax_h3" and (
                                self.i2v_h3_model_variant == "fl2va_int8"
                                and not h3_native_models_match(manifest_objects)
                            ):
                                errors.append("Native H3 requires the exact official model set")
                            if (
                                self.i2v_profile == "minimax_h3"
                                and self.i2v_h3_model_variant == "eros_v1"
                            ):
                                if not h3_v1_models_match(manifest_objects):
                                    errors.append(
                                        "Eros v1 requires the five exact reviewed model files"
                                    )
                                if not (
                                    self.i2v_h3_first_frame_enabled
                                    and self.i2v_h3_advanced_sampling_enabled
                                ):
                                    errors.append(
                                        "Eros v1 requires first-frame and advanced sampling"
                                    )
                            # Preserve this legacy capability flag across recipe switches;
                            # each recipe must still carry its own exactly validated upscaler.
                            upscaler_role = (
                                "h3_lokken_upscaler"
                                if self.i2v_h3_model_variant == "eros_beta7_lokken"
                                else "h3_v1_upscaler"
                                if self.i2v_h3_model_variant == "eros_v1"
                                else "h3_latent_upscaler"
                            )
                            if self.i2v_h3_source_resolution_enabled and (
                                self.i2v_profile != "minimax_h3"
                                or upscaler_role not in manifest_objects
                            ):
                                errors.append(
                                    "H3 source-resolution delivery requires the pinned upscaler"
                                )
                        except ValueError:
                            errors.append(
                                "I2V private model manifest does not match the worker capability"
                            )
                if SHA256_PATTERN.fullmatch(manifest_sha256) is None:
                    errors.append("I2V private model manifest digest is invalid")
                elif hashlib.sha256(manifest_json.encode("utf-8")).hexdigest() != manifest_sha256:
                    errors.append("I2V private model manifest digest does not match")

            artifact_bucket = _secret_value(self.salad_worker_artifact_bucket)
            artifact_region = _secret_value(self.salad_worker_artifact_region)
            if not artifact_bucket or not artifact_region:
                errors.append("I2V requires the private worker model store")
            if protected_environment and self.salad_worker_artifact_role_arn is None:
                errors.append("protected I2V requires the worker model reader role ARN")
        self._validate_worker_runtime_values(errors)
        if self.salad_enabled:
            if protected_environment and not self.background_runtime_enabled:
                errors.append(
                    "staging and production SaladCloud integration requires the background runtime"
                )
            required_salad_settings = {
                "API key": self.salad_api_key,
                "organization": self.salad_organization,
                "project": self.salad_project,
                "queue name": self.salad_queue_name,
                "container group name": self.salad_container_group_name,
                "webhook secret": self.salad_webhook_secret,
                "worker image": self.salad_worker_image,
            }
            missing = [
                label
                for label, value in required_salad_settings.items()
                if value is None
                or (isinstance(value, str) and not value.strip())
                or (isinstance(value, SecretStr) and not value.get_secret_value().strip())
            ]
            if missing:
                errors.append("enabled SaladCloud integration requires " + ", ".join(missing))
            if not str(self.salad_api_base_url).startswith("https://"):
                errors.append("SaladCloud requires an HTTPS API base URL")
            if protected_environment and (
                str(self.salad_api_base_url).rstrip("/") != SALAD_API_BASE_URL
            ):
                errors.append("staging and production require the official SaladCloud API base URL")
            if self.environment != Environment.TEST and not str(self.public_base_url).startswith(
                "https://"
            ):
                errors.append("enabled SaladCloud integration requires an HTTPS public URL")
            provider_names = {
                "organization": self.salad_organization,
                "project": self.salad_project,
                "queue name": self.salad_queue_name,
                "container group name": self.salad_container_group_name,
            }
            invalid_names = [
                label
                for label, value in provider_names.items()
                if value is not None and SALAD_NAME_PATTERN.fullmatch(value) is None
            ]
            if invalid_names:
                errors.append("invalid SaladCloud resource name: " + ", ".join(invalid_names))
            if self.salad_worker_image and (
                SALAD_WORKER_IMAGE_PATTERN.fullmatch(self.salad_worker_image) is None
            ):
                errors.append("SaladCloud worker image must be pinned by digest")
            if self.salad_monthly_budget_usd < self.salad_daily_budget_usd:
                errors.append("SaladCloud monthly budget cannot be lower than the daily budget")
            if self.salad_max_hourly_cost_usd > self.salad_daily_budget_usd:
                errors.append("SaladCloud maximum hourly cost cannot exceed the daily budget")
            minimum_provider_timeout = (
                SALAD_DEPLOYMENT_REQUESTS_PER_CYCLE * self.salad_request_timeout_seconds
            ) + SALAD_OPERATION_TIMEOUT_MARGIN_SECONDS
            if self.background_deployment_timeout_seconds < minimum_provider_timeout:
                errors.append("deployment timeout must cover six bounded SaladCloud requests")
            minimum_reconciliation_timeout = (
                SALAD_RECONCILIATION_REQUESTS_PER_CYCLE * self.salad_request_timeout_seconds
            ) + SALAD_OPERATION_TIMEOUT_MARGIN_SECONDS
            if self.background_reconcile_timeout_seconds < minimum_reconciliation_timeout:
                errors.append("reconciliation timeout must cover nine bounded SaladCloud requests")
            minimum_submission_timeout = (
                self.salad_request_timeout_seconds + SALAD_OPERATION_TIMEOUT_MARGIN_SECONDS
            )
            if self.background_submit_timeout_seconds < minimum_submission_timeout:
                errors.append(
                    "submission timeout must cover a bounded SaladCloud request and local work"
                )

        if self.background_readiness_failure_threshold > self.background_liveness_failure_threshold:
            errors.append(
                "background liveness failure threshold cannot be lower than readiness threshold"
            )
        if self.background_runtime_enabled:
            cycle_timeouts: list[float] = []
            if self.salad_enabled:
                cycle_timeouts.extend(
                    (
                        30.0,
                        self.background_deployment_timeout_seconds + 15,
                        self.background_inbox_timeout_seconds + 5,
                        self.background_reconcile_timeout_seconds + 5,
                    )
                )
                if self.gpu_allocation_enabled:
                    cycle_timeouts.extend(
                        (
                            30.0,
                            self.background_submit_timeout_seconds + 15,
                        )
                    )
            if self.storage_enabled:
                cycle_timeouts.append(self.background_collection_timeout_seconds + 15)
            if self.storage_enabled and self.quality_scoring_enabled:
                cycle_timeouts.append(self.background_quality_timeout_seconds + 5)
            if self.storage_enabled and self.semantic_anatomy_enabled:
                cycle_timeouts.append(self.background_semantic_timeout_seconds + 5)
            if self.semantic_learning_enabled:
                cycle_timeouts.append(self.background_semantic_learning_timeout_seconds + 5)
            if self.storage_enabled and self.derivative_rendering_enabled:
                cycle_timeouts.append(self.background_derivative_timeout_seconds + 5)
            if self.storage_enabled:
                cycle_timeouts.append(self.background_finished_set_archive_timeout_seconds + 5)
            if self.storage_enabled and self.publishing_enabled:
                cycle_timeouts.append(self.background_publication_timeout_seconds + 5)
            if self.storage_enabled and self.mega_delivery_enabled:
                cycle_timeouts.append(self.background_mega_timeout_seconds + 5)
            if self.lora_manager_enabled:
                cycle_timeouts.extend(
                    (
                        self.background_lora_import_timeout_seconds + 5,
                        60.0,
                    )
                )
            maximum_idle_interval = self.background_poll_interval_seconds
            if self.salad_enabled:
                maximum_idle_interval = max(maximum_idle_interval, 30)
            maximum_delay = BACKGROUND_MAX_DELAY_JITTER_MULTIPLIER * max(
                maximum_idle_interval,
                self.background_error_backoff_max_seconds,
            )
            minimum_stale_after = max(cycle_timeouts) + maximum_delay if cycle_timeouts else None
            if (
                minimum_stale_after is not None
                and self.background_loop_stale_after_seconds <= minimum_stale_after
            ):
                errors.append(
                    "background loop staleness threshold must exceed the longest cycle timeout "
                    "plus maximum jittered delay"
                )

        if self.background_outbox_lease_seconds <= self.background_submit_timeout_seconds:
            errors.append("outbox lease must exceed the submission timeout")
        if self.background_inbox_lease_seconds <= self.background_inbox_timeout_seconds:
            errors.append("inbox lease must exceed the inbox processing timeout")
        if self.background_collection_lease_seconds <= self.background_collection_timeout_seconds:
            errors.append("collection lease must exceed the collection timeout")
        if (
            self.quality_scoring_enabled
            and self.background_quality_lease_seconds <= self.background_quality_timeout_seconds
        ):
            errors.append("quality lease must exceed the quality cycle timeout")
        if (
            self.derivative_rendering_enabled
            and self.background_derivative_lease_seconds
            <= self.background_derivative_timeout_seconds
        ):
            errors.append("derivative lease must exceed the derivative cycle timeout")
        if (
            self.publishing_enabled
            and self.background_publication_lease_seconds
            <= self.background_publication_timeout_seconds
        ):
            errors.append("publication lease must exceed the publication cycle timeout")
        if (
            self.mega_delivery_enabled
            and self.background_mega_lease_seconds <= self.background_mega_timeout_seconds
        ):
            errors.append("MEGA delivery lease must exceed the MEGA cycle timeout")

        if errors:
            raise ValueError("; ".join(errors))
        return self

    def _validate_worker_runtime_values(self, errors: list[str]) -> None:
        allowed_origin = _secret_value(self.salad_worker_allowed_upload_origin)
        if allowed_origin is not None and not _is_https_origin(allowed_origin):
            errors.append("Salad worker upload origin must be an exact HTTPS origin")

        manifest_json = _secret_value(self.salad_worker_model_manifest_json)
        if manifest_json is not None:
            manifest_limit = (
                WORKER_DYNAMIC_MANIFEST_MAX_BYTES if self.lora_manager_enabled else 256 * 1024
            )
            if len(manifest_json.encode("utf-8")) > manifest_limit:
                errors.append("Salad worker model manifest exceeds the runtime size limit")

        manifest_sha256 = _secret_value(self.salad_worker_model_manifest_sha256)
        if manifest_sha256 is not None and SHA256_PATTERN.fullmatch(manifest_sha256) is None:
            errors.append("Salad worker model manifest digest must be lowercase SHA-256")

        artifact_bucket = _secret_value(self.salad_worker_artifact_bucket)
        if (
            artifact_bucket is not None
            and WORKER_ARTIFACT_BUCKET_PATTERN.fullmatch(artifact_bucket) is None
        ):
            errors.append("Salad worker artifact bucket is invalid")

        artifact_region = _secret_value(self.salad_worker_artifact_region)
        if artifact_region is not None and (
            not artifact_region.strip() or len(artifact_region) > 128
        ):
            errors.append("Salad worker artifact region is invalid")

        artifact_endpoint = _secret_value(self.salad_worker_artifact_endpoint_url)
        if artifact_endpoint is not None and not _is_https_url(artifact_endpoint):
            errors.append("Salad worker artifact endpoint must use HTTPS")

        artifact_access_key = _secret_value(self.salad_worker_artifact_access_key_id)
        artifact_secret_key = _secret_value(self.salad_worker_artifact_secret_access_key)
        artifact_session_token = _secret_value(self.salad_worker_artifact_session_token)
        if (artifact_access_key is None) != (artifact_secret_key is None):
            errors.append("Salad worker artifact access key and secret must be provided together")
        if artifact_session_token is not None and artifact_access_key is None:
            errors.append("Salad worker artifact session token requires an access key")
        if self.salad_worker_artifact_role_arn is not None and any(
            value is not None
            for value in (
                artifact_access_key,
                artifact_secret_key,
                artifact_session_token,
            )
        ):
            errors.append(
                "Salad worker artifact reader role cannot be combined with configured "
                "artifact credentials"
            )
        if self.salad_worker_artifact_role_arn is not None and artifact_endpoint is not None:
            errors.append(
                "Salad worker artifact reader role cannot be combined with a custom "
                "artifact endpoint"
            )

    @property
    def worker_verification_public_key(self) -> str | None:
        if self.worker_signing_private_key is None:
            return None
        try:
            return derive_public_key(self.worker_signing_private_key.get_secret_value())
        except SigningMaterialError:
            return None

    @property
    def trusted_proxy_networks(self) -> tuple[TrustedProxyNetwork, ...]:
        return _parse_trusted_proxy_cidrs(self.trusted_proxy_cidrs)

    @property
    def auth_session_cookie_name(self) -> str:
        if self.environment in {Environment.STAGING, Environment.PRODUCTION}:
            return "__Host-gen_session"
        return "gen_session"

    @property
    def auth_csrf_cookie_name(self) -> str:
        if self.environment in {Environment.STAGING, Environment.PRODUCTION}:
            return "__Host-gen_csrf"
        return "gen_csrf"


@lru_cache
def get_settings() -> Settings:
    return Settings()
