import base64
import hashlib
import io
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import func, select

from gen_automation.db.models import Asset, GenerationJob, Project, Release, ReleaseVersion
from gen_automation.db.session import Database
from gen_automation.domain.canonical import canonical_sha256
from gen_automation.domain.controlled_duo import DuoCompositionPreset, TrioCompositionPreset
from gen_automation.domain.deliverability import require_comfy_workflow_deliverability
from gen_automation.domain.enums import AssetKind, AssetState
from gen_automation.domain.near_black_recovery import build_near_black_seed_recovery_plan
from gen_automation.domain.release_spec import GenerationParameters
from gen_automation.domain.signing import derive_public_key, encode_base64url
from gen_automation.gpu_worker.app import create_worker_app
from gen_automation.gpu_worker.artifacts import (
    ArtifactKind,
    ArtifactManifest,
    ModelArtifactSpec,
    calculate_manifest_sha256,
    create_artifact_manifest,
)
from gen_automation.gpu_worker.models import (
    DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES,
    GenerateEnvelope,
    GeneratePayload,
    ReferencedGenerateEnvelope,
    UploadGrant,
    WorkerEnvironment,
    WorkerSettings,
    validate_approved_workflow,
)
from gen_automation.gpu_worker.moss import MOSS_MODEL, MOSS_STACK, MOSS_WORKFLOW
from gen_automation.gpu_worker.security import verify_authorization
from gen_automation.services.assets import finalize_raw_master
from gen_automation.services.controlled_trio import (
    CONTROLLED_TRIO_MARKER_NODE_CLASS,
    controlled_trio_bindings,
)
from gen_automation.services.salad import SaladJobInputContext, SaladJobInputDeferredError
from gen_automation.services.worker_inputs import (
    CONTROLLED_DUO_MARKER_NODE_CLASS,
    SaladWorkerJobInputProvider,
    WorkerInputError,
    _controlled_duo_bindings,
)
from gen_automation.storage.base import (
    ObjectStoreError,
    ObjectStoreSigningDeferredError,
    PresignedUpload,
)
from gen_automation.storage.memory import MemoryObjectStore

NOW = 2_000_000_000
MOSS_BODY = (
    Path(__file__).resolve().parents[1] / "workflows/moss-snapref-style-v1.json"
).read_bytes()
SIGNING_PRIVATE_KEY = encode_base64url(bytes(range(1, 33)))
VERIFICATION_PUBLIC_KEY = derive_public_key(SIGNING_PRIVATE_KEY)
RUNTIME_ADMISSION_ID = "1" * 32
RUNTIME_WORKER_INSTANCE_ID = "instance-creator-1"
WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1] / "workflows" / "illustrious-sdxl-base-v1.json"
).read_bytes()
ANIMA_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1] / "workflows" / "anima-base-v1.json"
).read_bytes()
ANIMA_DETAILER_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1] / "workflows" / "anima-base-detailer-v1.json"
).read_bytes()
HIRES_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1] / "workflows" / "illustrious-sdxl-hires-v1.json"
).read_bytes()
DETAILER_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1] / "workflows" / "illustrious-sdxl-hires-detailer-v1.json"
).read_bytes()
BASE_DETAILER_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1] / "workflows" / "illustrious-sdxl-base-detailer-v1.json"
).read_bytes()
COUPLE_BASE_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1] / "workflows" / "illustrious-sdxl-couple-base-v1.json"
).read_bytes()
COUPLE_BASE_DETAILER_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1]
    / "workflows"
    / "illustrious-sdxl-couple-base-detailer-v1.json"
).read_bytes()
COUPLE_HIRES_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1] / "workflows" / "illustrious-sdxl-couple-hires-v1.json"
).read_bytes()
COUPLE_HIRES_DETAILER_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1]
    / "workflows"
    / "illustrious-sdxl-couple-hires-detailer-v1.json"
).read_bytes()
CONTROLLED_DUO_BALANCED_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1]
    / "workflows"
    / "illustrious-sdxl-controlled-duo-balanced-v2.json"
).read_bytes()
CONTROLLED_DUO_STRICT_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1]
    / "workflows"
    / "illustrious-sdxl-controlled-duo-strict-v2.json"
).read_bytes()
CONTROLLED_TRIO_BALANCED_WORKFLOW_BODY = (
    Path(__file__).resolve().parents[1]
    / "workflows"
    / "illustrious-sdxl-controlled-trio-balanced-v1.json"
).read_bytes()
CONTROLLED_TRIO_BALANCED_WORKFLOW_SHA256 = (
    "100a3ed840007591f2cfcc0f3277f787f351caeef82610b46952bb826428f71a"
)
COUPLE_WORKFLOW_SHA256S = {
    "base": "539bfdf81d9668b6e0c60c77034ac5ff3c4d233e468c1f3dd1fe398415892923",
    "base-detailer": "62f8db236c95a5c88f130c1fc10fa34dbc7455dba45695081aa5bc19d2bde890",
    "hires": "b674f45c8b62f6742b74c1364f4c6b172ef2ed3446f4e29034e1c1da3727773c",
    "hires-detailer": "9f2d863469bcc6ab069244c72797e19aa8a95aa9f253170fdd5066a754fe586e",
}
UPLOAD_ORIGIN = "https://uploads.example.test"


class _HttpsMemoryObjectStore(MemoryObjectStore):
    async def presign_upload(
        self,
        *,
        key: str,
        content_type: str,
        metadata: dict[str, str],
        expires_in: int,
        max_bytes: int,
    ) -> PresignedUpload:
        grant = await super().presign_upload(
            key=key,
            content_type=content_type,
            metadata=metadata,
            expires_in=expires_in,
            max_bytes=max_bytes,
        )
        return PresignedUpload(
            url=f"{UPLOAD_ORIGIN}/upload?expires={expires_in}",
            method=grant.method,
            fields=grant.fields,
            headers=grant.headers,
        )

    async def presign_download(
        self,
        *,
        key: str,
        expires_in: int,
        download_name: str | None = None,
        version_id: str | None = None,
    ) -> str:
        await super().presign_download(
            key=key,
            expires_in=expires_in,
            download_name=download_name,
            version_id=version_id,
        )
        return f"{UPLOAD_ORIGIN}/{key}?expires={expires_in}&version={version_id}"


def _png(color: tuple[int, int, int]) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (32, 24), color=color).save(output, format="PNG")
    return output.getvalue()


@dataclass
class _SyntheticComfyExecutor:
    workflows: list[dict[str, object]] = field(default_factory=list)

    def is_ready(self) -> bool:
        return True

    def execute(self, workflow: dict[str, object]) -> object:
        self.workflows.append(workflow)
        return [
            {
                "output_index": output_index,
                "media_type": "image/png",
                "data_base64": base64.b64encode(_png(color)).decode(),
            }
            for output_index, color in enumerate(((20, 40, 60), (80, 100, 120)))
        ]


@dataclass
class _StagingUploader:
    store: MemoryObjectStore

    async def upload(
        self,
        *,
        grant: UploadGrant,
        content: bytes,
        media_type: str,
    ) -> None:
        metadata = {
            name.removeprefix("x-amz-meta-"): value
            for name, value in grant.fields.items()
            if name.startswith("x-amz-meta-")
        }
        self.store.put_for_test(
            grant.fields["key"],
            content,
            content_type=media_type,
            metadata=metadata,
        )


@dataclass(frozen=True)
class WorkerInputContext:
    database: Database
    store: _HttpsMemoryObjectStore
    job_context: SaladJobInputContext
    workflow_key: str
    workflow_body: bytes
    artifact_manifest: ArtifactManifest


def _artifact_manifest() -> ArtifactManifest:
    artifacts = (
        ModelArtifactSpec(
            logical_name="illustrious",
            kind=ArtifactKind.CHECKPOINT,
            source_object_id="models/illustrious.safetensors",
            sha256="a" * 64,
            exact_size_bytes=100,
            max_size_bytes=100,
            target_filename="illustrious-runtime.safetensors",
        ),
        ModelArtifactSpec(
            logical_name="style",
            kind=ArtifactKind.LORA,
            source_object_id="loras/style.safetensors",
            sha256="b" * 64,
            exact_size_bytes=100,
            max_size_bytes=100,
            target_filename="style-runtime.safetensors",
        ),
    )
    return ArtifactManifest(
        version="v1",
        artifacts=artifacts,
        manifest_sha256=calculate_manifest_sha256(artifacts),
    )


@pytest.fixture
async def worker_input_context(tmp_path: Path) -> AsyncIterator[WorkerInputContext]:
    database = Database(f"sqlite+aiosqlite:///{(tmp_path / 'worker-inputs.db').as_posix()}")
    await database.create_schema()
    store = _HttpsMemoryObjectStore()
    workflow_key = "workflows/illustrious-v1.json"
    workflow_body = WORKFLOW_BODY
    store.put_for_test(
        workflow_key,
        workflow_body,
        content_type="application/json",
    )
    now = datetime.now(UTC)
    parameters: dict[str, object] = {
        "schema_version": 1,
        "release_version_id": "",
        "release_specification_sha256": "f" * 64,
        "ordinal": 0,
        "subjects": [],
        "checkpoint": {
            "name": "illustrious.safetensors",
            "source_url": "https://models.example/checkpoint",
            "storage_key": "models/illustrious.safetensors",
            "sha256": "a" * 64,
            "license_url": "https://models.example/license",
            "commercial_use_approved": True,
            "adult_use_approved": True,
        },
        "loras": [
            {
                "name": "style.safetensors",
                "source_url": "https://models.example/lora",
                "storage_key": "loras/style.safetensors",
                "sha256": "b" * 64,
                "license_url": "https://models.example/lora-license",
                "commercial_use_approved": True,
                "adult_use_approved": True,
                "weight": 0.75,
            }
        ],
        "workflow": {
            "name": "illustrious-api",
            "version": "1",
            "object_key": workflow_key,
            "sha256": hashlib.sha256(workflow_body).hexdigest(),
        },
        "generation": {
            "prompt": "private test prompt",
            "negative_prompt": "bad anatomy",
            "detailer_prompt": "expressive face",
            "detailer_negative_prompt": "closed eyes",
            "seed": 42,
            "width": 1024,
            "height": 1024,
            "steps": 28,
            "sampler": "euler",
            "scheduler": "normal",
            "clip_skip": 2,
            "detailer_feather": 4,
            "outputs_per_job": 2,
        },
    }
    async with database.sessions() as session:
        project = Project(slug="worker-inputs", name="Worker Inputs")
        session.add(project)
        await session.flush()
        release = Release(
            project_id=project.id,
            slug="release",
            title="Release",
            desired_accepted_count=1,
        )
        session.add(release)
        await session.flush()
        version = ReleaseVersion(
            release_id=release.id,
            version_no=1,
            specification={"schema_version": 1},
            specification_sha256="f" * 64,
            created_by="test",
            created_at=now,
        )
        session.add(version)
        await session.flush()
        parameters["release_version_id"] = str(version.id)
        job = GenerationJob(
            release_version_id=version.id,
            logical_key="c" * 64,
            parameters=parameters,
            parameters_sha256=canonical_sha256(parameters),
            provider="salad",
            expected_output_count=2,
        )
        session.add(job)
        await session.commit()
        context = SaladJobInputContext(
            generation_attempt_id=uuid4(),
            generation_job_id=job.id,
            release_version_id=version.id,
            salad_deployment_id=uuid4(),
            deployment_version_no=1,
            worker_image_digest=f"registry.example/worker@sha256:{'d' * 64}",
            expected_output_count=2,
            parameters=parameters,
            parameters_sha256=job.parameters_sha256,
            request_sha256="e" * 64,
        )
    try:
        yield WorkerInputContext(
            database=database,
            store=store,
            job_context=context,
            workflow_key=workflow_key,
            workflow_body=workflow_body,
            artifact_manifest=_artifact_manifest(),
        )
    finally:
        await database.dispose()


async def _build(context: WorkerInputContext) -> dict[str, object]:
    async with context.database.sessions() as session:
        provider = SaladWorkerJobInputProvider(
            session=session,
            store=context.store,
            signing_key_id="worker-key-1",
            signing_private_key=SecretStr(SIGNING_PRIVATE_KEY),
            artifact_manifest=context.artifact_manifest,
            artifact_manifest_sha256=context.artifact_manifest.manifest_sha256,
            runtime_admission_id=RUNTIME_ADMISSION_ID,
            runtime_worker_instance_id=RUNTIME_WORKER_INSTANCE_ID,
            now=lambda: NOW,
        )
        return await provider.build_job_input(context.job_context)


def _profile_context(
    context: WorkerInputContext,
    *,
    workflow_body: bytes,
    detector: bool = False,
    duo: bool = False,
) -> WorkerInputContext:
    context.store.put_for_test(
        context.workflow_key,
        workflow_body,
        content_type="application/json",
    )
    parameters = dict(context.job_context.parameters)
    raw_workflow = parameters["workflow"]
    assert isinstance(raw_workflow, dict)
    parameters["workflow"] = {
        **raw_workflow,
        "sha256": hashlib.sha256(workflow_body).hexdigest(),
    }
    if duo:
        raw_generation = parameters["generation"]
        assert isinstance(raw_generation, dict)
        parameters["generation"] = {
            **raw_generation,
            "composition_mode": "duo",
            "character_a_prompt": "nico robin, on the left",
            "character_b_prompt": "boa hancock, on the right",
        }
    job_context = SaladJobInputContext(
        **{
            **context.job_context.__dict__,
            "parameters": parameters,
            "parameters_sha256": canonical_sha256(parameters),
        }
    )
    manifest = context.artifact_manifest
    if detector:
        checkpoint, lora = manifest.artifacts
        face_detector = ModelArtifactSpec(
            logical_name="face-yolov8m",
            kind=ArtifactKind.DETECTOR,
            source_object_id="detectors/face-yolov8m.pt",
            sha256="c" * 64,
            exact_size_bytes=100,
            max_size_bytes=100,
            target_filename="face-yolov8m.pt",
        )
        artifacts = (checkpoint, face_detector, lora)
        manifest = ArtifactManifest(
            version="v1",
            artifacts=artifacts,
            manifest_sha256=calculate_manifest_sha256(artifacts),
        )
    return replace(
        context,
        workflow_body=workflow_body,
        job_context=job_context,
        artifact_manifest=manifest,
    )


def _anima_context(
    context: WorkerInputContext,
    *,
    workflow_body: bytes = ANIMA_WORKFLOW_BODY,
    detector: bool = False,
) -> WorkerInputContext:
    context.store.put_for_test(
        context.workflow_key,
        workflow_body,
        content_type="application/json",
    )
    parameters = dict(context.job_context.parameters)
    parameters["checkpoint"] = {
        **dict(parameters["checkpoint"]),  # type: ignore[arg-type]
        "name": "anima-base.safetensors",
        "storage_key": "models/anima-base.safetensors",
        "sha256": "c" * 64,
    }
    parameters["workflow"] = {
        **dict(parameters["workflow"]),  # type: ignore[arg-type]
        "name": "anima-base",
        "sha256": hashlib.sha256(workflow_body).hexdigest(),
    }
    artifacts = [
        ModelArtifactSpec(
            logical_name="anima-base",
            kind=ArtifactKind.DIFFUSION_MODEL,
            source_object_id="models/anima-base.safetensors",
            sha256="c" * 64,
            exact_size_bytes=100,
            max_size_bytes=100,
            target_filename="anima-base-runtime.safetensors",
        ),
        ModelArtifactSpec(
            logical_name="anima-text",
            kind=ArtifactKind.TEXT_ENCODER,
            source_object_id="models/anima-text.safetensors",
            sha256="d" * 64,
            exact_size_bytes=100,
            max_size_bytes=100,
            target_filename="anima-text-runtime.safetensors",
        ),
        ModelArtifactSpec(
            logical_name="anima-vae",
            kind=ArtifactKind.VAE,
            source_object_id="models/anima-vae.safetensors",
            sha256="e" * 64,
            exact_size_bytes=100,
            max_size_bytes=100,
            target_filename="anima-vae-runtime.safetensors",
        ),
        next(
            artifact
            for artifact in context.artifact_manifest.artifacts
            if artifact.kind == ArtifactKind.LORA
        ),
    ]
    if detector:
        artifacts.insert(
            3,
            ModelArtifactSpec(
                logical_name="face-yolov8m",
                kind=ArtifactKind.DETECTOR,
                source_object_id="detectors/face-yolov8m.pt",
                sha256="f" * 64,
                exact_size_bytes=100,
                max_size_bytes=100,
                target_filename="face-yolov8m.pt",
            ),
        )
    manifest = create_artifact_manifest(tuple(artifacts))
    return replace(
        context,
        workflow_body=workflow_body,
        artifact_manifest=manifest,
        job_context=SaladJobInputContext(
            **{
                **context.job_context.__dict__,
                "parameters": parameters,
                "parameters_sha256": canonical_sha256(parameters),
            }
        ),
    )


def _controlled_duo_context(
    context: WorkerInputContext,
    *,
    workflow_body: bytes,
    isolation_mode: str,
    preset: str = "close_portrait",
    quality_mode: str = "standard",
    capabilities: list[str] | None = None,
) -> WorkerInputContext:
    context.store.put_for_test(
        context.workflow_key,
        workflow_body,
        content_type="application/json",
    )
    parameters = dict(context.job_context.parameters)
    raw_workflow = parameters["workflow"]
    raw_generation = parameters["generation"]
    assert isinstance(raw_workflow, dict)
    assert isinstance(raw_generation, dict)
    if capabilities is None:
        capabilities = ["controlled_duo_v2"]
        if isolation_mode == "strict":
            capabilities.append("duo_strict_isolation")
    parameters["workflow"] = {
        **raw_workflow,
        "sha256": hashlib.sha256(workflow_body).hexdigest(),
        "capabilities": capabilities,
    }
    parameters["generation"] = {
        **raw_generation,
        "composition_mode": "duo",
        "duo_contract_version": 2,
        "composition_preset_id": preset,
        "character_a_prompt": "short copper bob, green eyes, teal aviator jacket",
        "character_b_prompt": "long indigo braid, amber eyes, ivory tailored coat",
        "character_a_pose_prompt": "leaning forward with left arm raised",
        "character_b_pose_prompt": "kneeling and looking toward A",
        "character_a_negative_prompt": "indigo hair, ivory coat",
        "character_b_negative_prompt": "copper hair, teal jacket",
        "interaction_prompt": "back to back, opposing gazes",
        "camera_prompt": "dynamic low camera, diagonal composition",
        "duo_isolation_mode": isolation_mode,
        "duo_quality_mode": quality_mode,
    }
    job_context = SaladJobInputContext(
        **{
            **context.job_context.__dict__,
            "parameters": parameters,
            "parameters_sha256": canonical_sha256(parameters),
        }
    )
    return replace(
        context,
        workflow_body=workflow_body,
        job_context=job_context,
    )


def _controlled_trio_context(
    context: WorkerInputContext,
    *,
    workflow_body: bytes = CONTROLLED_TRIO_BALANCED_WORKFLOW_BODY,
    preset: str = "trio_flexible",
    capabilities: list[str] | None = None,
) -> WorkerInputContext:
    context.store.put_for_test(
        context.workflow_key,
        workflow_body,
        content_type="application/json",
    )
    parameters = dict(context.job_context.parameters)
    raw_workflow = parameters["workflow"]
    raw_generation = parameters["generation"]
    assert isinstance(raw_workflow, dict)
    assert isinstance(raw_generation, dict)
    parameters["workflow"] = {
        **raw_workflow,
        "sha256": hashlib.sha256(workflow_body).hexdigest(),
        "capabilities": capabilities if capabilities is not None else ["controlled_trio_v1"],
    }
    parameters["generation"] = {
        **raw_generation,
        "composition_mode": "trio",
        "duo_contract_version": 3,
        "composition_preset_id": preset,
        "character_a_prompt": "short copper bob, green eyes, teal aviator jacket",
        "character_b_prompt": "long indigo braid, amber eyes, ivory tailored coat",
        "character_c_prompt": "silver curls, violet eyes, crimson evening dress",
        "character_a_pose_prompt": "leaning toward the center with one arm raised",
        "character_b_pose_prompt": "seated between the other two characters",
        "character_c_pose_prompt": "kneeling and looking toward Character B",
        "character_a_negative_prompt": "indigo hair, silver curls",
        "character_b_negative_prompt": "copper hair, crimson dress",
        "character_c_negative_prompt": "teal jacket, indigo braid",
        "interaction_prompt": "the three characters embracing in one coordinated pose",
        "camera_prompt": "dynamic full-body camera, all three faces visible",
        "duo_isolation_mode": "balanced",
        "duo_quality_mode": "standard",
    }
    job_context = SaladJobInputContext(
        **{
            **context.job_context.__dict__,
            "parameters": parameters,
            "parameters_sha256": canonical_sha256(parameters),
        }
    )
    return replace(
        context,
        workflow_body=workflow_body,
        job_context=job_context,
    )


def test_couple_workflow_template_hashes_are_frozen() -> None:
    assert {
        "base": hashlib.sha256(COUPLE_BASE_WORKFLOW_BODY).hexdigest(),
        "base-detailer": hashlib.sha256(COUPLE_BASE_DETAILER_WORKFLOW_BODY).hexdigest(),
        "hires": hashlib.sha256(COUPLE_HIRES_WORKFLOW_BODY).hexdigest(),
        "hires-detailer": hashlib.sha256(COUPLE_HIRES_DETAILER_WORKFLOW_BODY).hexdigest(),
    } == COUPLE_WORKFLOW_SHA256S
    assert (
        hashlib.sha256(CONTROLLED_TRIO_BALANCED_WORKFLOW_BODY).hexdigest()
        == CONTROLLED_TRIO_BALANCED_WORKFLOW_SHA256
    )


@pytest.mark.asyncio
async def test_builds_signed_envelope_with_rendered_workflow_and_fresh_uploads(
    worker_input_context: WorkerInputContext,
) -> None:
    result = await _build(worker_input_context)
    envelope = GenerateEnvelope.model_validate(result, strict=True)

    settings = WorkerSettings(
        environment=WorkerEnvironment.TEST,
        verification_keys={"worker-key-1": VERIFICATION_PUBLIC_KEY},
        allowed_upload_origin="https://uploads.example.test",
        artifact_manifest_sha256=worker_input_context.artifact_manifest.manifest_sha256,
        runtime_admission_id=RUNTIME_ADMISSION_ID,
        runtime_worker_instance_id=RUNTIME_WORKER_INSTANCE_ID,
    )
    verify_authorization(envelope, settings, now=lambda: NOW)
    assert len(envelope.signature) == 86
    assert SIGNING_PRIVATE_KEY not in settings.model_dump_json()
    assert envelope.payload.job_id == str(worker_input_context.job_context.generation_job_id)
    assert envelope.payload.attempt_id == str(
        worker_input_context.job_context.generation_attempt_id
    )
    checkpoint_node = envelope.payload.workflow["1"]
    prompt_node = envelope.payload.workflow["6"]
    clip_skip_node = envelope.payload.workflow["3"]
    sampler_node = envelope.payload.workflow["9"]
    lora_node = envelope.payload.workflow["2-lora-1"]
    assert isinstance(checkpoint_node, dict)
    assert isinstance(prompt_node, dict)
    assert isinstance(clip_skip_node, dict)
    assert isinstance(sampler_node, dict)
    assert isinstance(lora_node, dict)
    checkpoint_inputs = checkpoint_node["inputs"]
    prompt_inputs = prompt_node["inputs"]
    sampler_inputs = sampler_node["inputs"]
    lora_inputs = lora_node["inputs"]
    assert isinstance(checkpoint_inputs, dict)
    assert isinstance(prompt_inputs, dict)
    assert isinstance(sampler_inputs, dict)
    assert isinstance(lora_inputs, dict)
    assert checkpoint_inputs["ckpt_name"] == "illustrious-runtime.safetensors"
    assert prompt_inputs["text"] == "private test prompt"
    assert prompt_inputs["clip"] == ["3", 0]
    assert clip_skip_node == {
        "class_type": "CLIPSetLastLayer",
        "inputs": {
            "clip": ["2-lora-1", 1],
            "stop_at_clip_layer": -2,
        },
    }
    assert sampler_inputs["seed"] == 42
    assert sampler_inputs["cfg"] == 5.0
    assert sampler_inputs["model"] == ["2-lora-1", 0]
    assert lora_inputs["lora_name"] == "style-runtime.safetensors"
    assert lora_inputs["strength_model"] == 0.75
    assert "2" not in envelope.payload.workflow
    assert [grant.output_index for grant in envelope.payload.uploads] == [0, 1]
    assert len({grant.upload_attempt_id for grant in envelope.payload.uploads}) == 2
    assert all("expires=10800" in grant.url for grant in envelope.payload.uploads)


@pytest.mark.asyncio
async def test_one_provider_job_renders_independent_prompt_branches(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _profile_context(
        worker_input_context,
        workflow_body=DETAILER_WORKFLOW_BODY,
        detector=True,
    )
    parameters = dict(context.job_context.parameters)
    generation = dict(parameters["generation"])  # type: ignore[arg-type]
    first = {**generation, "outputs_per_job": 1}
    second = {
        **first,
        "prompt": "second independently expanded wildcard prompt",
        "detailer_prompt": "second face prompt",
        "seed": 43,
    }
    parameters.update(
        {
            "schema_version": 2,
            "output_generations": [first, second],
            "output_prompt_resolutions": [{"seed": 42}, {"seed": 43}],
        }
    )
    context = replace(
        context,
        job_context=SaladJobInputContext(
            **{
                **context.job_context.__dict__,
                "parameters": parameters,
                "parameters_sha256": canonical_sha256(parameters),
            }
        ),
    )

    envelope = GenerateEnvelope.model_validate(await _build(context), strict=True)
    workflow = envelope.payload.workflow
    output_nodes = {
        node_id: node
        for node_id, node in workflow.items()
        if isinstance(node, dict) and node.get("class_type") == "SaveImage"
    }
    latent_nodes = [
        node
        for node in workflow.values()
        if isinstance(node, dict) and node.get("class_type") == "EmptyLatentImage"
    ]
    prompt_texts = {
        node["inputs"]["text"]
        for node in workflow.values()
        if isinstance(node, dict)
        and node.get("class_type") == "CLIPTextEncode"
        and isinstance(node.get("inputs"), dict)
    }
    sampler_seeds = {
        node["inputs"]["seed"]
        for node in workflow.values()
        if isinstance(node, dict)
        and node.get("class_type") == "KSampler"
        and isinstance(node.get("inputs"), dict)
    }

    assert len(output_nodes) == 2
    assert all(node["inputs"]["batch_size"] == 1 for node in latent_nodes)
    assert "private test prompt" in prompt_texts
    assert "second independently expanded wildcard prompt" in prompt_texts
    assert {42, 43} <= sampler_seeds
    assert (
        sum(
            isinstance(node, dict) and node.get("class_type") == "FaceDetailer"
            for node in workflow.values()
        )
        == 2
    )
    assert (
        sum(
            isinstance(node, dict) and node.get("class_type") == "UltralyticsDetectorProvider"
            for node in workflow.values()
        )
        == 1
    )


@pytest.mark.asyncio
async def test_near_black_recovery_overlays_only_the_failed_multi_output_suffix(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _profile_context(
        worker_input_context,
        workflow_body=DETAILER_WORKFLOW_BODY,
        detector=True,
    )
    parameters = dict(context.job_context.parameters)
    generation = dict(parameters["generation"])  # type: ignore[arg-type]
    first = {**generation, "outputs_per_job": 1}
    second = {
        **first,
        "prompt": "second independently expanded wildcard prompt",
        "seed": 43,
    }
    parameters.update(
        {
            "schema_version": 2,
            "output_generations": [first, second],
            "output_prompt_resolutions": [{"seed": 42}, {"seed": 43}],
        }
    )
    plan = build_near_black_seed_recovery_plan(
        generation_job_id=context.job_context.generation_job_id,
        source_grant_audit_event_id=uuid4(),
        source_generation_attempt_id=uuid4(),
        source_attempt_no=1,
        grant_ordinal=1,
        failed_output_index=1,
        expected_output_count=2,
        uploaded_output_indices=(0,),
        original_seeds=(42, 43),
    )
    job_context = replace(
        context.job_context,
        parameters=parameters,
        parameters_sha256=canonical_sha256(parameters),
        generation_attempt_no=2,
        near_black_seed_recovery_plan=plan,
    )
    context = replace(context, job_context=job_context)

    envelope = GenerateEnvelope.model_validate(await _build(context), strict=True)
    sampler_seeds = {
        node["inputs"]["seed"]
        for node in envelope.payload.workflow.values()
        if isinstance(node, dict)
        and node.get("class_type") == "KSampler"
        and isinstance(node.get("inputs"), dict)
    }
    recovery_seed = plan.seed_rewrites[0].recovery_seed

    assert 42 in sampler_seeds
    assert recovery_seed in sampler_seeds
    assert 43 not in sampler_seeds
    assert generation["seed"] == 42
    assert second["seed"] == 43


@pytest.mark.asyncio
async def test_near_black_index_zero_updates_the_single_output_base_seed(
    worker_input_context: WorkerInputContext,
) -> None:
    parameters = dict(worker_input_context.job_context.parameters)
    generation = dict(parameters["generation"])  # type: ignore[arg-type]
    generation["outputs_per_job"] = 1
    output_generation = dict(generation)
    parameters.update(
        {
            "schema_version": 2,
            "generation": generation,
            "output_generations": [output_generation],
            "output_prompt_resolutions": [{"seed": 42}],
        }
    )
    plan = build_near_black_seed_recovery_plan(
        generation_job_id=worker_input_context.job_context.generation_job_id,
        source_grant_audit_event_id=uuid4(),
        source_generation_attempt_id=uuid4(),
        source_attempt_no=1,
        grant_ordinal=1,
        failed_output_index=0,
        expected_output_count=1,
        uploaded_output_indices=(),
        original_seeds=(42,),
    )
    parameters_sha256 = canonical_sha256(parameters)
    async with worker_input_context.database.sessions() as session:
        job = await session.get(
            GenerationJob,
            worker_input_context.job_context.generation_job_id,
        )
        assert job is not None
        job.expected_output_count = 1
        job.parameters = parameters
        job.parameters_sha256 = parameters_sha256
        await session.commit()
    context = replace(
        worker_input_context,
        job_context=replace(
            worker_input_context.job_context,
            expected_output_count=1,
            parameters=parameters,
            parameters_sha256=parameters_sha256,
            generation_attempt_no=2,
            near_black_seed_recovery_plan=plan,
        ),
    )

    envelope = GenerateEnvelope.model_validate(await _build(context), strict=True)
    sampler_node = envelope.payload.workflow["9"]
    assert isinstance(sampler_node, dict)
    sampler_inputs = sampler_node["inputs"]
    assert isinstance(sampler_inputs, dict)

    assert sampler_inputs["seed"] == plan.seed_rewrites[0].recovery_seed
    assert generation["seed"] == 42


@pytest.mark.asyncio
async def test_one_provider_job_allows_independent_regional_prompts_per_output(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _profile_context(
        worker_input_context,
        workflow_body=COUPLE_BASE_WORKFLOW_BODY,
        duo=True,
    )
    parameters = dict(context.job_context.parameters)
    generation = dict(parameters["generation"])  # type: ignore[arg-type]
    first = {**generation, "outputs_per_job": 1}
    second = {
        **first,
        "character_a_prompt": "nico robin, seated on the left",
        "character_b_prompt": "boa hancock, standing on the right",
        "seed": 43,
    }
    parameters.update(
        {
            "schema_version": 2,
            "generation": {**first, "outputs_per_job": 2},
            "output_generations": [first, second],
            "output_prompt_resolutions": [{"seed": 42}, {"seed": 43}],
        }
    )
    context = replace(
        context,
        job_context=SaladJobInputContext(
            **{
                **context.job_context.__dict__,
                "parameters": parameters,
                "parameters_sha256": canonical_sha256(parameters),
            }
        ),
    )

    workflow = GenerateEnvelope.model_validate(
        await _build(context),
        strict=True,
    ).payload.workflow

    assert workflow["output-00-18"]["inputs"]["text"] == "nico robin, on the left"
    assert workflow["output-00-19"]["inputs"]["text"] == "boa hancock, on the right"
    assert workflow["output-01-18"]["inputs"]["text"] == "nico robin, seated on the left"
    assert workflow["output-01-19"]["inputs"]["text"] == "boa hancock, standing on the right"


async def _legacy_twenty_five_output_context(
    worker_input_context: WorkerInputContext,
    *,
    current_budget: bool = False,
) -> tuple[WorkerInputContext, dict[str, object]]:
    context = _profile_context(
        worker_input_context,
        workflow_body=BASE_DETAILER_WORKFLOW_BODY,
        detector=True,
    )
    parameters = dict(context.job_context.parameters)
    generation = dict(parameters["generation"])  # type: ignore[arg-type]
    outputs = [
        {
            **generation,
            "prompt": (
                "private test prompt"
                if output_index == 0
                else f"independently resolved prompt {output_index + 1}"
            ),
            "seed": 42 + output_index,
            "outputs_per_job": 1,
        }
        for output_index in range(25)
    ]
    parameters.update(
        {
            "schema_version": 2,
            "generation": {**outputs[0], "outputs_per_job": 25},
            "output_generations": outputs,
            "output_prompt_resolutions": [
                {"seed": 42 + output_index} for output_index in range(25)
            ],
        }
    )
    if current_budget:
        parameters["worker_request_budget_version"] = 2
    parameters_sha256 = canonical_sha256(parameters)
    async with context.database.sessions() as session:
        job = await session.get(GenerationJob, context.job_context.generation_job_id)
        assert job is not None
        job.expected_output_count = 25
        job.parameters = parameters
        job.parameters_sha256 = parameters_sha256
        await session.commit()
    context = replace(
        context,
        job_context=SaladJobInputContext(
            **{
                **context.job_context.__dict__,
                "expected_output_count": 25,
                "parameters": parameters,
                "parameters_sha256": parameters_sha256,
            }
        ),
    )
    return context, parameters


@pytest.mark.asyncio
async def test_legacy_compact_twenty_five_output_job_remains_compatible(
    worker_input_context: WorkerInputContext,
) -> None:
    context, parameters = await _legacy_twenty_five_output_context(worker_input_context)

    # Existing frozen jobs remain parseable after the safer new-write boundary
    # and still run when their exact signed request is compact enough.
    assert GenerationParameters.model_validate(parameters["generation"]).outputs_per_job == 25
    envelope = GenerateEnvelope.model_validate(await _build(context), strict=True)
    assert [grant.output_index for grant in envelope.payload.uploads] == list(range(25))

    async with context.database.sessions() as session:
        asset_count = int(await session.scalar(select(func.count(Asset.id))) or 0)
    assert asset_count == 25


@pytest.mark.asyncio
async def test_current_twenty_five_output_job_uses_a_compact_referenced_payload(
    worker_input_context: WorkerInputContext,
) -> None:
    context, _parameters = await _legacy_twenty_five_output_context(
        worker_input_context,
        current_budget=True,
    )

    result = await _build(context)
    serialized = json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    envelope = ReferencedGenerateEnvelope.model_validate(result, strict=True)

    assert len(serialized) < 256 * 1024
    assert envelope.payload.job_id == str(context.job_context.generation_job_id)
    assert envelope.payload.attempt_id == str(context.job_context.generation_attempt_id)
    matching = [
        (key, stored)
        for key, stored in context.store.objects.items()
        if key.startswith(f"staging/worker-requests/{context.job_context.generation_attempt_id}/")
    ]
    assert len(matching) == 1
    key, stored = matching[0]
    assert key.endswith(f"/{envelope.payload.sha256}.json")
    assert len(stored.body) == envelope.payload.byte_size
    assert hashlib.sha256(stored.body).hexdigest() == envelope.payload.sha256
    payload = GeneratePayload.model_validate_json(stored.body, strict=True)
    assert [grant.output_index for grant in payload.uploads] == list(range(25))

    async with context.database.sessions() as session:
        asset_count = int(await session.scalar(select(func.count(Asset.id))) or 0)
    assert asset_count == 25


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["presign_upload", "presign_download"])
async def test_short_storage_credentials_defer_and_roll_back_unsigned_job(
    worker_input_context: WorkerInputContext,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    context, _ = await _legacy_twenty_five_output_context(
        worker_input_context,
        current_budget=True,
    )

    async def short_credentials(**_kwargs: object) -> object:
        raise ObjectStoreSigningDeferredError("temporary signing lifetime unavailable")

    with monkeypatch.context() as patcher:
        patcher.setattr(context.store, operation, short_credentials)
        with pytest.raises(SaladJobInputDeferredError) as error:
            await _build(context)
        assert error.value.reason == "storage_credentials"

    async with context.database.sessions() as session:
        assert await session.scalar(select(func.count(Asset.id))) == 0
    # The same attempt is usable when credentials recover; no partial grants
    # or provider submission escaped the rolled-back preparation.
    assert (await _build(context))["version"] == "v2"


@pytest.mark.asyncio
async def test_referenced_payload_storage_failure_rolls_back_all_upload_intents(
    worker_input_context: WorkerInputContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context, _parameters = await _legacy_twenty_five_output_context(
        worker_input_context,
        current_budget=True,
    )

    async def fail_store(**_kwargs: object) -> object:
        raise ObjectStoreError("unavailable")

    monkeypatch.setattr(context.store, "write_bytes_if_absent", fail_store)
    with pytest.raises(WorkerInputError, match="payload storage is unavailable"):
        await _build(context)

    async with context.database.sessions() as session:
        asset_count = int(await session.scalar(select(func.count(Asset.id))) or 0)
    assert asset_count == 0


@pytest.mark.asyncio
async def test_legacy_oversized_exact_envelope_rolls_back_all_upload_intents(
    worker_input_context: WorkerInputContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context, _ = await _legacy_twenty_five_output_context(worker_input_context)
    original_presign = context.store.presign_upload

    async def padded_presign(
        *,
        key: str,
        content_type: str,
        metadata: dict[str, str],
        expires_in: int,
        max_bytes: int,
    ) -> PresignedUpload:
        grant = await original_presign(
            key=key,
            content_type=content_type,
            metadata=metadata,
            expires_in=expires_in,
            max_bytes=max_bytes,
        )
        return PresignedUpload(
            url=grant.url,
            method=grant.method,
            fields={**grant.fields, "x-amz-security-token": "x" * 9_000},
            headers=grant.headers,
        )

    monkeypatch.setattr(context.store, "presign_upload", padded_presign)
    with pytest.raises(WorkerInputError, match="worker request exceeds"):
        await _build(context)

    async with context.database.sessions() as session:
        asset_count = int(await session.scalar(select(func.count(Asset.id))) or 0)
    assert asset_count == 0


def _many_lora_context(
    context: WorkerInputContext,
    *,
    count: int,
) -> WorkerInputContext:
    parameters = dict(context.job_context.parameters)
    lora_parameters: list[dict[str, object]] = []
    lora_artifacts: list[ModelArtifactSpec] = []
    for index in range(1, count + 1):
        digest = f"{index:064x}"
        storage_key = f"loras/style-{index}.safetensors"
        target_filename = f"style-{index}-runtime.safetensors"
        lora_parameters.append(
            {
                "name": f"style-{index}.safetensors",
                "source_url": f"https://models.example/lora-{index}",
                "storage_key": storage_key,
                "sha256": digest,
                "license_url": f"https://models.example/lora-{index}-license",
                "commercial_use_approved": True,
                "adult_use_approved": True,
                "weight": index / 10,
            }
        )
        lora_artifacts.append(
            ModelArtifactSpec(
                logical_name=f"style-{index}",
                kind=ArtifactKind.LORA,
                source_object_id=storage_key,
                sha256=digest,
                exact_size_bytes=100,
                max_size_bytes=100,
                target_filename=target_filename,
            )
        )
    parameters["loras"] = lora_parameters
    job_context = SaladJobInputContext(
        **{
            **context.job_context.__dict__,
            "parameters": parameters,
            "parameters_sha256": canonical_sha256(parameters),
        }
    )
    runtime_artifacts = tuple(
        artifact
        for artifact in context.artifact_manifest.artifacts
        if artifact.kind != ArtifactKind.LORA
    )
    artifacts = (*runtime_artifacts, *lora_artifacts)
    manifest = create_artifact_manifest(artifacts)
    return replace(
        context,
        job_context=job_context,
        artifact_manifest=manifest,
    )


@pytest.mark.asyncio
async def test_runtime_expands_eight_ordered_loras(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _many_lora_context(worker_input_context, count=8)
    envelope = GenerateEnvelope.model_validate(await _build(context), strict=True)
    workflow = envelope.payload.workflow
    assert all(f"2-lora-{index}" in workflow for index in range(1, 9))
    assert workflow["9"]["inputs"]["model"] == ["2-lora-8", 0]
    assert workflow["3"]["inputs"]["clip"] == ["2-lora-8", 1]


@pytest.mark.asyncio
async def test_anima_runtime_expands_sixteen_ordered_loras(
    worker_input_context: WorkerInputContext,
) -> None:
    anima_context = _anima_context(worker_input_context)
    context = _many_lora_context(anima_context, count=16)

    envelope = GenerateEnvelope.model_validate(await _build(context), strict=True)
    workflow = envelope.payload.workflow
    assert all(f"2-lora-{index}" in workflow for index in range(1, 17))
    assert workflow["2-lora-16"]["class_type"] == "LoraLoaderModelOnly"
    assert workflow["2-lora-16"]["inputs"]["model"] == ["2-lora-15", 0]
    assert workflow["8"]["inputs"]["model"] == ["2-lora-16", 0]


@pytest.mark.asyncio
async def test_illustrious_runtime_rejects_more_than_eight_loras(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _many_lora_context(worker_input_context, count=9)

    with pytest.raises(WorkerInputError, match="at most 8 LoRAs"):
        await _build(context)


@pytest.mark.asyncio
async def test_hires_profile_renders_a_core_two_pass_latent_workflow(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _profile_context(
        worker_input_context,
        workflow_body=HIRES_WORKFLOW_BODY,
    )

    envelope = GenerateEnvelope.model_validate(await _build(context), strict=True)
    workflow = envelope.payload.workflow
    upscale = workflow["10"]
    second_pass = workflow["11"]
    assert isinstance(upscale, dict)
    assert isinstance(second_pass, dict)
    assert upscale == {
        "class_type": "LatentUpscaleBy",
        "inputs": {
            "samples": ["9", 0],
            "scale_by": 1.5,
            "upscale_method": "bislerp",
        },
    }
    assert second_pass["inputs"]["latent_image"] == ["10", 0]
    assert second_pass["inputs"]["denoise"] == 0.35
    validate_approved_workflow(workflow, DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES)


@pytest.mark.asyncio
async def test_detailer_profile_binds_the_single_manifest_verified_face_detector(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _profile_context(
        worker_input_context,
        workflow_body=DETAILER_WORKFLOW_BODY,
        detector=True,
    )

    envelope = GenerateEnvelope.model_validate(await _build(context), strict=True)
    workflow = envelope.payload.workflow
    detector = workflow["13"]
    detailer = workflow["14"]
    assert isinstance(detector, dict)
    assert isinstance(detailer, dict)
    assert detector == {
        "class_type": "UltralyticsDetectorProvider",
        "inputs": {"model_name": "bbox/face-yolov8m.pt"},
    }
    assert detailer["class_type"] == "FaceDetailer"
    assert detailer["inputs"]["bbox_detector"] == ["13", 0]
    assert detailer["inputs"]["guide_size"] == 768
    assert detailer["inputs"]["max_size"] == 1024
    assert detailer["inputs"]["denoise"] == 0.35
    assert detailer["inputs"]["feather"] == 4
    assert detailer["inputs"]["positive"] == ["16", 0]
    assert detailer["inputs"]["negative"] == ["17", 0]
    assert workflow["16"]["inputs"]["text"] == "expressive face"
    assert workflow["17"]["inputs"]["text"] == "closed eyes"
    validate_approved_workflow(workflow, DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES)


@pytest.mark.asyncio
async def test_base_detailer_profile_skips_hires_refinement(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _profile_context(
        worker_input_context,
        workflow_body=BASE_DETAILER_WORKFLOW_BODY,
        detector=True,
    )

    envelope = GenerateEnvelope.model_validate(await _build(context), strict=True)
    workflow = envelope.payload.workflow
    assert not any(
        isinstance(node, dict) and node.get("class_type") == "LatentUpscaleBy"
        for node in workflow.values()
    )
    assert workflow["10"]["class_type"] == "VAEDecode"
    assert workflow["14"]["inputs"]["image"] == ["10", 0]
    validate_approved_workflow(workflow, DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("workflow_body", "detector", "expected_sampler_count"),
    (
        (COUPLE_BASE_WORKFLOW_BODY, False, 1),
        (COUPLE_BASE_DETAILER_WORKFLOW_BODY, True, 1),
        (COUPLE_HIRES_WORKFLOW_BODY, False, 2),
        (COUPLE_HIRES_DETAILER_WORKFLOW_BODY, True, 2),
    ),
)
async def test_couple_profiles_render_two_overlapping_core_conditioning_regions(
    worker_input_context: WorkerInputContext,
    workflow_body: bytes,
    detector: bool,
    expected_sampler_count: int,
) -> None:
    context = _profile_context(
        worker_input_context,
        workflow_body=workflow_body,
        detector=detector,
        duo=True,
    )

    envelope = GenerateEnvelope.model_validate(await _build(context), strict=True)
    workflow = envelope.payload.workflow
    assert workflow["18"]["inputs"]["text"] == "nico robin, on the left"
    assert workflow["19"]["inputs"]["text"] == "boa hancock, on the right"
    assert workflow["20"] == {
        "class_type": "ConditioningSetAreaPercentage",
        "inputs": {
            "conditioning": ["18", 0],
            "height": 1.0,
            "strength": 1.0,
            "width": 0.55,
            "x": 0.0,
            "y": 0.0,
        },
    }
    assert workflow["21"]["inputs"] == {
        "conditioning": ["19", 0],
        "height": 1.0,
        "strength": 1.0,
        "width": 0.55,
        "x": 0.45,
        "y": 0.0,
    }
    assert workflow["22"]["inputs"] == {
        "conditioning_1": ["6", 0],
        "conditioning_2": ["20", 0],
    }
    assert workflow["23"]["inputs"] == {
        "conditioning_1": ["22", 0],
        "conditioning_2": ["21", 0],
    }
    samplers = [
        node
        for node in workflow.values()
        if isinstance(node, dict) and node.get("class_type") == "KSampler"
    ]
    assert len(samplers) == expected_sampler_count
    assert all(node["inputs"]["positive"] == ["23", 0] for node in samplers)
    assert require_comfy_workflow_deliverability(workflow)
    validate_approved_workflow(workflow, DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES)


@pytest.mark.asyncio
async def test_controlled_duo_balanced_renders_disjoint_masked_conditioning(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _controlled_duo_context(
        worker_input_context,
        workflow_body=CONTROLLED_DUO_BALANCED_WORKFLOW_BODY,
        isolation_mode="balanced",
    )

    workflow = GenerateEnvelope.model_validate(
        await _build(context),
        strict=True,
    ).payload.workflow

    assert not any(
        isinstance(node, dict) and node.get("class_type") == CONTROLLED_DUO_MARKER_NODE_CLASS
        for node in workflow.values()
    )
    assert workflow["5"]["inputs"]["width"] == 448
    assert workflow["8"]["inputs"]["width"] == 448
    assert workflow["7"]["inputs"]["x"] == 40
    assert workflow["7"]["inputs"]["y"] == 80
    assert workflow["10"]["inputs"]["x"] == 536
    assert workflow["10"]["inputs"]["y"] == 80
    assert workflow["26"]["inputs"]["steps"] == 28
    assert workflow["6"]["inputs"]["right"] == 16
    assert workflow["9"]["inputs"]["left"] == 16
    assert workflow["17"]["inputs"]["mask"] == ["7", 0]
    assert workflow["18"]["inputs"]["mask"] == ["10", 0]
    assert workflow["19"]["inputs"]["mask"] == ["7", 0]
    assert workflow["20"]["inputs"]["mask"] == ["10", 0]
    assert "short copper bob" in workflow["13"]["inputs"]["text"]
    assert "leaning forward with left arm raised" in workflow["13"]["inputs"]["text"]
    assert "long indigo braid" in workflow["14"]["inputs"]["text"]
    assert "kneeling and looking toward A" in workflow["14"]["inputs"]["text"]
    assert "indigo hair" in workflow["15"]["inputs"]["text"]
    assert "copper hair" in workflow["16"]["inputs"]["text"]
    assert "the other character's hair traits" in workflow["15"]["inputs"]["text"]
    assert "mixed hair color" not in workflow["15"]["inputs"]["text"]
    assert "mixed outfit" not in workflow["15"]["inputs"]["text"]
    assert (
        sum(
            isinstance(node, dict) and node.get("class_type") == "KSampler"
            for node in workflow.values()
        )
        == 1
    )
    assert not any(
        isinstance(node, dict) and node.get("class_type") == "FaceDetailer"
        for node in workflow.values()
    )
    assert require_comfy_workflow_deliverability(workflow)
    validate_approved_workflow(workflow, DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES)


@pytest.mark.asyncio
async def test_controlled_duo_strict_renders_two_sequential_region_refinements(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _controlled_duo_context(
        worker_input_context,
        workflow_body=CONTROLLED_DUO_STRICT_WORKFLOW_BODY,
        isolation_mode="strict",
        preset="diagonal_depth",
    )

    workflow = GenerateEnvelope.model_validate(
        await _build(context),
        strict=True,
    ).payload.workflow

    assert workflow["5"]["inputs"]["width"] == 536
    assert workflow["7"]["inputs"]["x"] == 24
    assert workflow["7"]["inputs"]["y"] == 304
    assert workflow["8"]["inputs"]["width"] == 400
    assert workflow["10"]["inputs"]["x"] == 592
    assert workflow["10"]["inputs"]["y"] == 48
    assert workflow["19"]["inputs"] == {
        "samples": ["18", 0],
        "mask": ["7", 0],
    }
    assert workflow["20"]["inputs"]["latent_image"] == ["19", 0]
    assert workflow["20"]["inputs"]["steps"] == 14
    assert workflow["20"]["inputs"]["denoise"] == 0.42
    assert workflow["18"]["inputs"]["positive"] == ["34", 0]
    assert workflow["18"]["inputs"]["negative"] == ["36", 0]
    assert workflow["18"]["inputs"]["steps"] == 28
    assert workflow["21"]["inputs"] == {
        "samples": ["20", 0],
        "mask": ["10", 0],
    }
    assert workflow["22"]["inputs"]["latent_image"] == ["21", 0]
    assert workflow["22"]["inputs"]["steps"] == 14
    assert "short copper bob" in workflow["13"]["inputs"]["text"]
    assert "long indigo braid" in workflow["14"]["inputs"]["text"]
    assert (
        sum(
            isinstance(node, dict) and node.get("class_type") == "KSampler"
            for node in workflow.values()
        )
        == 3
    )
    assert (
        sum(
            isinstance(node, dict) and node.get("class_type") == "SetLatentNoiseMask"
            for node in workflow.values()
        )
        == 2
    )
    assert not any(
        isinstance(node, dict) and node.get("class_type") == "FaceDetailer"
        for node in workflow.values()
    )
    assert require_comfy_workflow_deliverability(workflow)
    validate_approved_workflow(workflow, DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES)


@pytest.mark.asyncio
async def test_controlled_duo_strict_current_budget_fits_eight_output_envelope(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _controlled_duo_context(
        worker_input_context,
        workflow_body=CONTROLLED_DUO_STRICT_WORKFLOW_BODY,
        isolation_mode="strict",
    )
    parameters = dict(context.job_context.parameters)
    generation = dict(parameters["generation"])  # type: ignore[arg-type]
    output_generations = [
        {**generation, "outputs_per_job": 1, "seed": 42 + output_index} for output_index in range(8)
    ]
    parameters.update(
        {
            "schema_version": 2,
            "worker_request_budget_version": 2,
            "generation": {**output_generations[0], "outputs_per_job": 8},
            "output_generations": output_generations,
            "output_prompt_resolutions": [{"seed": 42 + output_index} for output_index in range(8)],
        }
    )
    parameters_sha256 = canonical_sha256(parameters)
    context = replace(
        context,
        job_context=SaladJobInputContext(
            **{
                **context.job_context.__dict__,
                "expected_output_count": 8,
                "parameters": parameters,
                "parameters_sha256": parameters_sha256,
            }
        ),
    )
    async with context.database.sessions() as session:
        job = await session.get(GenerationJob, context.job_context.generation_job_id)
        assert job is not None
        job.expected_output_count = 8
        job.parameters = parameters
        job.parameters_sha256 = parameters_sha256
        await session.commit()

    request = await _build(context)
    envelope = GenerateEnvelope.model_validate(request, strict=True)
    assert len(envelope.payload.uploads) == 8
    assert len(json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8")) <= (
        256 * 1024
    )


@pytest.mark.asyncio
async def test_controlled_duo_draft_reduces_real_sampler_steps(
    worker_input_context: WorkerInputContext,
) -> None:
    balanced_context = _controlled_duo_context(
        worker_input_context,
        workflow_body=CONTROLLED_DUO_BALANCED_WORKFLOW_BODY,
        isolation_mode="balanced",
        quality_mode="draft",
    )
    balanced = GenerateEnvelope.model_validate(
        await _build(balanced_context),
        strict=True,
    ).payload.workflow
    assert balanced["26"]["inputs"]["steps"] == 17

    strict_context = _controlled_duo_context(
        worker_input_context,
        workflow_body=CONTROLLED_DUO_STRICT_WORKFLOW_BODY,
        isolation_mode="strict",
        quality_mode="draft",
    )
    strict = GenerateEnvelope.model_validate(
        await _build(strict_context),
        strict=True,
    ).payload.workflow
    assert strict["18"]["inputs"]["steps"] == 17
    assert strict["20"]["inputs"]["steps"] == 7
    assert strict["22"]["inputs"]["steps"] == 7
    assert strict["20"]["inputs"]["denoise"] == 0.30


@pytest.mark.asyncio
async def test_controlled_duo_multi_output_keeps_each_prompt_lane_independent(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _controlled_duo_context(
        worker_input_context,
        workflow_body=CONTROLLED_DUO_BALANCED_WORKFLOW_BODY,
        isolation_mode="balanced",
    )
    parameters = dict(context.job_context.parameters)
    generation = dict(parameters["generation"])  # type: ignore[arg-type]
    first = {**generation, "outputs_per_job": 1}
    second = {
        **first,
        "character_a_prompt": "silver pixie cut, red coat",
        "character_b_prompt": "dark green curls, gold dress",
        "character_a_negative_prompt": "green curls",
        "character_b_negative_prompt": "silver hair",
        "interaction_prompt": "running in opposite directions",
        "camera_prompt": "overhead action camera",
        "seed": 43,
    }
    parameters.update(
        {
            "schema_version": 2,
            "generation": {**first, "outputs_per_job": 2},
            "output_generations": [first, second],
            "output_prompt_resolutions": [{"seed": 42}, {"seed": 43}],
        }
    )
    context = replace(
        context,
        job_context=SaladJobInputContext(
            **{
                **context.job_context.__dict__,
                "parameters": parameters,
                "parameters_sha256": canonical_sha256(parameters),
            }
        ),
    )

    workflow = GenerateEnvelope.model_validate(
        await _build(context),
        strict=True,
    ).payload.workflow

    assert "short copper bob" in workflow["output-00-13"]["inputs"]["text"]
    assert "silver pixie cut" in workflow["output-01-13"]["inputs"]["text"]
    assert "long indigo braid" in workflow["output-00-14"]["inputs"]["text"]
    assert "dark green curls" in workflow["output-01-14"]["inputs"]["text"]
    assert "dynamic low camera" in workflow["output-00-11"]["inputs"]["text"]
    assert "overhead action camera" in workflow["output-01-11"]["inputs"]["text"]
    assert workflow["output-00-26"]["inputs"]["seed"] == 42
    assert workflow["output-01-26"]["inputs"]["seed"] == 43


@pytest.mark.asyncio
async def test_controlled_duo_marker_and_capabilities_fail_closed(
    worker_input_context: WorkerInputContext,
) -> None:
    graph = json.loads(CONTROLLED_DUO_BALANCED_WORKFLOW_BODY)
    graph["99"]["inputs"]["character_a_mask_node_id"] = "10"
    tampered = json.dumps(graph, separators=(",", ":")).encode()
    context = _controlled_duo_context(
        worker_input_context,
        workflow_body=tampered,
        isolation_mode="balanced",
    )
    with pytest.raises(WorkerInputError, match="workflow evidence is invalid"):
        await _build(context)

    missing_capability = _controlled_duo_context(
        worker_input_context,
        workflow_body=CONTROLLED_DUO_BALANCED_WORKFLOW_BODY,
        isolation_mode="balanced",
        capabilities=[],
    )
    with pytest.raises(WorkerInputError, match="workflow capability is invalid"):
        await _build(missing_capability)

    wrong_slot_graph = json.loads(CONTROLLED_DUO_STRICT_WORKFLOW_BODY)
    wrong_slot_graph["22"]["inputs"]["positive"] = ["13", 0]
    wrong_slot = json.dumps(wrong_slot_graph, separators=(",", ":")).encode()
    wrong_slot_context = _controlled_duo_context(
        worker_input_context,
        workflow_body=wrong_slot,
        isolation_mode="strict",
    )
    with pytest.raises(WorkerInputError, match="workflow evidence is invalid"):
        await _build(wrong_slot_context)

    extra_prompt_graph = json.loads(CONTROLLED_DUO_BALANCED_WORKFLOW_BODY)
    extra_prompt_graph["98"] = {
        "class_type": "CLIPTextEncode",
        "inputs": {"clip": ["3", 0], "text": "unreviewed alternate conditioning"},
    }
    extra_prompt = json.dumps(extra_prompt_graph, separators=(",", ":")).encode()
    extra_prompt_context = _controlled_duo_context(
        worker_input_context,
        workflow_body=extra_prompt,
        isolation_mode="balanced",
    )
    with pytest.raises(WorkerInputError, match="workflow evidence is invalid"):
        await _build(extra_prompt_context)

    bypass_lora_graph = json.loads(CONTROLLED_DUO_BALANCED_WORKFLOW_BODY)
    bypass_lora_graph["26"]["inputs"]["model"] = ["1", 0]
    bypass_lora = json.dumps(bypass_lora_graph, separators=(",", ":")).encode()
    bypass_lora_context = _controlled_duo_context(
        worker_input_context,
        workflow_body=bypass_lora,
        isolation_mode="balanced",
    )
    with pytest.raises(WorkerInputError, match="workflow evidence is invalid"):
        await _build(bypass_lora_context)

    extra_output_graph = json.loads(CONTROLLED_DUO_BALANCED_WORKFLOW_BODY)
    extra_output_graph["97"] = {
        "class_type": "SaveImageWebsocket",
        "inputs": {"images": ["27", 0]},
    }
    extra_output = json.dumps(extra_output_graph, separators=(",", ":")).encode()
    extra_output_context = _controlled_duo_context(
        worker_input_context,
        workflow_body=extra_output,
        isolation_mode="balanced",
    )
    with pytest.raises(WorkerInputError, match="workflow evidence is invalid"):
        await _build(extra_output_context)


@pytest.mark.asyncio
async def test_controlled_trio_renders_three_masked_prompt_lanes(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _controlled_trio_context(worker_input_context)

    workflow = GenerateEnvelope.model_validate(
        await _build(context),
        strict=True,
    ).payload.workflow

    assert not any(
        isinstance(node, dict) and node.get("class_type") == CONTROLLED_TRIO_MARKER_NODE_CLASS
        for node in workflow.values()
    )
    assert workflow["22"]["inputs"]["mask"] == ["7", 0]
    assert workflow["23"]["inputs"]["mask"] == ["10", 0]
    assert workflow["24"]["inputs"]["mask"] == ["13", 0]
    assert workflow["25"]["inputs"]["mask"] == ["7", 0]
    assert workflow["26"]["inputs"]["mask"] == ["10", 0]
    assert workflow["27"]["inputs"]["mask"] == ["13", 0]
    assert "short copper bob" in workflow["16"]["inputs"]["text"]
    assert "one arm raised" in workflow["16"]["inputs"]["text"]
    assert "long indigo braid" in workflow["17"]["inputs"]["text"]
    assert "seated between" in workflow["17"]["inputs"]["text"]
    assert "silver curls" in workflow["18"]["inputs"]["text"]
    assert "kneeling" in workflow["18"]["inputs"]["text"]
    assert "exactly three clearly adult characters" in workflow["14"]["inputs"]["text"]
    assert "coordinated pose" in workflow["14"]["inputs"]["text"]
    assert workflow["35"]["inputs"]["positive"] == ["30", 0]
    assert workflow["35"]["inputs"]["negative"] == ["33", 0]
    assert (
        sum(
            isinstance(node, dict) and node.get("class_type") == "KSampler"
            for node in workflow.values()
        )
        == 1
    )
    assert require_comfy_workflow_deliverability(workflow)
    validate_approved_workflow(workflow, DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES)


@pytest.mark.asyncio
async def test_controlled_trio_marker_and_capability_fail_closed(
    worker_input_context: WorkerInputContext,
) -> None:
    missing_capability = _controlled_trio_context(
        worker_input_context,
        capabilities=[],
    )
    with pytest.raises(WorkerInputError, match="workflow capability is invalid"):
        await _build(missing_capability)

    graph = json.loads(CONTROLLED_TRIO_BALANCED_WORKFLOW_BODY)
    graph["99"]["inputs"]["character_c_mask_node_id"] = "10"
    tampered = json.dumps(graph, separators=(",", ":")).encode()
    tampered_context = _controlled_trio_context(
        worker_input_context,
        workflow_body=tampered,
    )
    with pytest.raises(WorkerInputError, match="workflow evidence is invalid"):
        await _build(tampered_context)

    missing_lane_graph = json.loads(CONTROLLED_TRIO_BALANCED_WORKFLOW_BODY)
    del missing_lane_graph["24"]
    missing_lane = json.dumps(missing_lane_graph, separators=(",", ":")).encode()
    missing_lane_context = _controlled_trio_context(
        worker_input_context,
        workflow_body=missing_lane,
    )
    with pytest.raises(WorkerInputError, match="workflow evidence is invalid"):
        await _build(missing_lane_context)

    extra_output_graph = json.loads(CONTROLLED_TRIO_BALANCED_WORKFLOW_BODY)
    extra_output_graph["97"] = {
        "class_type": "SaveImageWebsocket",
        "inputs": {"images": ["36", 0]},
    }
    extra_output = json.dumps(extra_output_graph, separators=(",", ":")).encode()
    extra_output_context = _controlled_trio_context(
        worker_input_context,
        workflow_body=extra_output,
    )
    with pytest.raises(WorkerInputError, match="workflow evidence is invalid"):
        await _build(extra_output_context)


@pytest.mark.asyncio
async def test_controlled_trio_multi_output_keeps_three_prompt_lanes_independent(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _controlled_trio_context(worker_input_context)
    parameters = dict(context.job_context.parameters)
    generation = dict(parameters["generation"])  # type: ignore[arg-type]
    first = {**generation, "outputs_per_job": 1}
    second = {
        **first,
        "character_a_prompt": "black pixie cut, red coat",
        "character_b_prompt": "dark green curls, gold dress",
        "character_c_prompt": "long blue braid, white suit",
        "character_c_pose_prompt": "standing behind A and B with both arms raised",
        "interaction_prompt": "all three running in one coordinated formation",
        "camera_prompt": "overhead action camera",
        "seed": 43,
    }
    parameters.update(
        {
            "schema_version": 2,
            "generation": {**first, "outputs_per_job": 2},
            "output_generations": [first, second],
            "output_prompt_resolutions": [{"seed": 42}, {"seed": 43}],
        }
    )
    context = replace(
        context,
        job_context=SaladJobInputContext(
            **{
                **context.job_context.__dict__,
                "parameters": parameters,
                "parameters_sha256": canonical_sha256(parameters),
            }
        ),
    )

    workflow = GenerateEnvelope.model_validate(
        await _build(context),
        strict=True,
    ).payload.workflow

    assert "silver curls" in workflow["output-00-18"]["inputs"]["text"]
    assert "long blue braid" in workflow["output-01-18"]["inputs"]["text"]
    assert "kneeling" in workflow["output-00-18"]["inputs"]["text"]
    assert "both arms raised" in workflow["output-01-18"]["inputs"]["text"]
    assert "coordinated pose" in workflow["output-00-14"]["inputs"]["text"]
    assert "coordinated formation" in workflow["output-01-14"]["inputs"]["text"]
    assert workflow["output-00-35"]["inputs"]["seed"] == 42
    assert workflow["output-01-35"]["inputs"]["seed"] == 43


@pytest.mark.asyncio
async def test_controlled_trio_envelope_budget_fails_before_upload_intents(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _controlled_trio_context(worker_input_context)
    async with context.database.sessions() as session:
        provider = SaladWorkerJobInputProvider(
            session=session,
            store=context.store,
            signing_key_id="worker-key-1",
            signing_private_key=SecretStr(SIGNING_PRIVATE_KEY),
            artifact_manifest=context.artifact_manifest,
            artifact_manifest_sha256=context.artifact_manifest.manifest_sha256,
            runtime_admission_id=RUNTIME_ADMISSION_ID,
            runtime_worker_instance_id=RUNTIME_WORKER_INSTANCE_ID,
            max_envelope_bytes=4096,
            now=lambda: NOW,
        )
        with pytest.raises(WorkerInputError, match="signed worker request budget"):
            await provider.build_job_input(context.job_context)

    async with context.database.sessions() as session:
        asset_count = int(await session.scalar(select(func.count(Asset.id))) or 0)
    assert asset_count == 0


@pytest.mark.asyncio
async def test_controlled_trio_max_internal_fanout_fits_the_signed_envelope(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _controlled_trio_context(worker_input_context)
    parameters = dict(context.job_context.parameters)
    generation = dict(parameters["generation"])  # type: ignore[arg-type]
    output_generations = [
        {
            **generation,
            "outputs_per_job": 1,
            "seed": 42 + output_index,
            "character_a_pose_prompt": (
                f'output {output_index}, reaching toward the center, quoted "pose"'
            ),
            "interaction_prompt": (
                "all three adults in one coordinated pose, "
                f"variation {output_index}, camera-left to camera-right"
            ),
        }
        for output_index in range(8)
    ]
    parameters.update(
        {
            "schema_version": 2,
            "generation": {**output_generations[0], "outputs_per_job": 8},
            "output_generations": output_generations,
            "output_prompt_resolutions": [{"seed": 42 + output_index} for output_index in range(8)],
        }
    )
    parameters_sha256 = canonical_sha256(parameters)
    context = replace(
        context,
        job_context=SaladJobInputContext(
            **{
                **context.job_context.__dict__,
                "expected_output_count": 8,
                "parameters": parameters,
                "parameters_sha256": parameters_sha256,
            }
        ),
    )
    async with context.database.sessions() as session:
        job = await session.get(GenerationJob, context.job_context.generation_job_id)
        assert job is not None
        job.expected_output_count = 8
        job.parameters = parameters
        job.parameters_sha256 = parameters_sha256
        await session.commit()

    request = await _build(context)
    envelope = GenerateEnvelope.model_validate(request, strict=True)
    assert len(envelope.payload.uploads) == 8
    assert len(json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8")) <= (
        256 * 1024
    )


@pytest.mark.parametrize("preset", list(TrioCompositionPreset))
def test_controlled_trio_identity_regions_are_disjoint_and_bounded(
    preset: TrioCompositionPreset,
) -> None:
    generation = GenerationParameters(
        composition_mode="trio",
        duo_contract_version=3,
        composition_preset_id=preset,
        prompt="three adults in a coordinated scene",
        character_a_prompt="short copper hair, teal jacket",
        character_b_prompt="long indigo hair, ivory coat",
        character_c_prompt="silver curls, crimson dress",
        interaction_prompt="coordinated group pose",
        camera_prompt="all three characters visible",
        seed=42,
        width=1024,
        height=1536,
        steps=28,
        sampler="euler",
        scheduler="normal",
    )

    bindings = controlled_trio_bindings(generation)
    assert bindings is not None
    regions = [bindings[f"character_{label}"] for label in ("a", "b", "c")]
    assert all(isinstance(region, dict) for region in regions)
    for region in regions:
        assert isinstance(region, dict)
        assert 0 <= region["x"] < generation.width
        assert 0 <= region["y"] < generation.height
        assert region["x"] + region["width"] <= generation.width
        assert region["y"] + region["height"] <= generation.height
    for left, right in ((0, 1), (0, 2), (1, 2)):
        left_region = regions[left]
        right_region = regions[right]
        assert isinstance(left_region, dict)
        assert isinstance(right_region, dict)
        horizontal_overlap = max(left_region["x"], right_region["x"]) < min(
            left_region["x"] + left_region["width"],
            right_region["x"] + right_region["width"],
        )
        vertical_overlap = max(left_region["y"], right_region["y"]) < min(
            left_region["y"] + left_region["height"],
            right_region["y"] + right_region["height"],
        )
        assert not (horizontal_overlap and vertical_overlap)


@pytest.mark.parametrize("preset", list(DuoCompositionPreset))
def test_controlled_duo_preset_bindings_are_disjoint_and_bounded(
    preset: DuoCompositionPreset,
) -> None:
    generation = GenerationParameters(
        composition_mode="duo",
        duo_contract_version=2,
        composition_preset_id=preset,
        prompt="dynamic anime composition",
        character_a_prompt="short copper hair, teal jacket",
        character_b_prompt="long indigo hair, ivory coat",
        interaction_prompt="back to back",
        camera_prompt="dramatic camera",
        seed=42,
        width=1024,
        height=1536,
        steps=28,
        sampler="euler",
        scheduler="normal",
    )

    bindings = _controlled_duo_bindings(generation)
    assert bindings is not None
    character_a = bindings["character_a"]
    character_b = bindings["character_b"]
    assert isinstance(character_a, dict)
    assert isinstance(character_b, dict)
    expected_regions = {
        DuoCompositionPreset.FLEXIBLE: ((24, 48, 472, 1440), (536, 48, 472, 1440)),
        DuoCompositionPreset.CLOSE_PORTRAIT: ((40, 120, 448, 1288), (536, 120, 448, 1288)),
        DuoCompositionPreset.OVERHEAD: ((72, 184, 408, 1104), (552, 104, 400, 1168)),
        DuoCompositionPreset.LOW_ANGLE: ((32, 336, 464, 1152), (536, 168, 464, 1320)),
        DuoCompositionPreset.DIAGONAL_DEPTH: ((24, 464, 536, 1032), (592, 80, 400, 800)),
        DuoCompositionPreset.BACK_TO_BACK: ((48, 136, 440, 1288), (536, 136, 440, 1288)),
        DuoCompositionPreset.FULL_BODY: ((80, 48, 392, 1440), (552, 48, 392, 1440)),
    }
    assert (
        character_a["x"],
        character_a["y"],
        character_a["width"],
        character_a["height"],
    ) == expected_regions[preset][0]
    assert (
        character_b["x"],
        character_b["y"],
        character_b["width"],
        character_b["height"],
    ) == expected_regions[preset][1]
    for region in (character_a, character_b):
        assert 0 <= region["x"] < generation.width
        assert 0 <= region["y"] < generation.height
        assert region["x"] + region["width"] <= generation.width
        assert region["y"] + region["height"] <= generation.height
    assert character_a["width"] % 8 == character_b["width"] % 8 == 0
    horizontal_overlap = max(character_a["x"], character_b["x"]) < min(
        character_a["x"] + character_a["width"],
        character_b["x"] + character_b["width"],
    )
    vertical_overlap = max(character_a["y"], character_b["y"]) < min(
        character_a["y"] + character_a["height"],
        character_b["y"] + character_b["height"],
    )
    assert not (horizontal_overlap and vertical_overlap)
    assert bindings["base_steps"] == 28
    assert bindings["refinement_steps"] == 14
    assert bindings["refinement_denoise"] == 0.42


def test_controlled_duo_default_node_allowlist_is_core_only() -> None:
    assert {
        "ConditioningSetMask",
        "FeatherMask",
        "MaskComposite",
        "SetLatentNoiseMask",
        "SolidMask",
    }.issubset(DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES)
    assert CONTROLLED_DUO_MARKER_NODE_CLASS not in DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES
    assert CONTROLLED_TRIO_MARKER_NODE_CLASS not in DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES


def test_generation_parameters_keep_single_mode_backward_compatible_and_guard_duo() -> None:
    legacy = GenerationParameters(
        prompt="one adult fictional character",
        seed=1,
        width=1024,
        height=1024,
        steps=20,
        sampler="euler",
        scheduler="normal",
    )
    assert legacy.composition_mode == "single"
    assert legacy.character_a_prompt == ""
    assert legacy.character_b_prompt == ""
    assert "detailer_steps" not in legacy.model_dump(mode="json")
    for invalid_steps in (0, 201, True, 2.5):
        with pytest.raises(ValueError):
            GenerationParameters.model_validate(
                {**legacy.model_dump(), "detailer_steps": invalid_steps}
            )

    with pytest.raises(ValueError, match="requires both character prompts"):
        GenerationParameters.model_validate(
            {
                **legacy.model_dump(mode="json"),
                "composition_mode": "duo",
                "character_a_prompt": "nico robin",
            }
        )


@pytest.mark.asyncio
async def test_legacy_generation_parameters_receive_detailer_and_clip_defaults(
    worker_input_context: WorkerInputContext,
) -> None:
    parameters = dict(worker_input_context.job_context.parameters)
    generation = dict(parameters["generation"])  # type: ignore[arg-type]
    for field_name in (
        "clip_skip",
        "detailer_prompt",
        "detailer_negative_prompt",
        "detailer_feather",
    ):
        generation.pop(field_name)
    parameters["generation"] = generation
    legacy_context = replace(
        worker_input_context,
        job_context=SaladJobInputContext(
            **{
                **worker_input_context.job_context.__dict__,
                "parameters": parameters,
                "parameters_sha256": canonical_sha256(parameters),
            }
        ),
    )
    context = _profile_context(
        legacy_context,
        workflow_body=BASE_DETAILER_WORKFLOW_BODY,
        detector=True,
    )

    envelope = GenerateEnvelope.model_validate(await _build(context), strict=True)
    workflow = envelope.payload.workflow
    assert workflow["3"]["inputs"]["stop_at_clip_layer"] == -2
    assert workflow["16"]["inputs"]["text"] == "private test prompt"
    assert workflow["17"]["inputs"]["text"] == "bad anatomy"
    assert workflow["14"]["inputs"]["feather"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("geometry_case", ("hardcoded_canvas", "chained_upscalers"))
async def test_rejects_oversized_exact_rendered_workflow_before_upload_grants(
    worker_input_context: WorkerInputContext,
    geometry_case: str,
) -> None:
    if geometry_case == "hardcoded_canvas":
        graph = json.loads(WORKFLOW_BODY)
        graph["8"]["inputs"]["width"] = 16384
        graph["8"]["inputs"]["height"] = 64
    else:
        graph = json.loads(HIRES_WORKFLOW_BODY)
        graph["8"]["inputs"]["width"] = 1024
        graph["8"]["inputs"]["height"] = 1024
        graph["10"]["inputs"]["scale_by"] = 2.0
        graph["10-second"] = {
            "class_type": "LatentUpscaleBy",
            "inputs": {
                "samples": ["10", 0],
                "scale_by": 2.0,
                "upscale_method": "bislerp",
            },
        }
        graph["11"]["inputs"]["latent_image"] = ["10-second", 0]
    workflow_body = json.dumps(graph, separators=(",", ":")).encode()
    context = _profile_context(
        worker_input_context,
        workflow_body=workflow_body,
    )

    with pytest.raises(WorkerInputError, match="geometry"):
        await _build(context)

    async with context.database.sessions() as session:
        asset_count = await session.scalar(select(func.count(Asset.id)))
    assert asset_count == 0


@pytest.mark.asyncio
async def test_synthetic_production_prompt_reaches_immutable_raw_masters(
    worker_input_context: WorkerInputContext,
) -> None:
    request = await _build(worker_input_context)
    executor = _SyntheticComfyExecutor()
    uploader = _StagingUploader(worker_input_context.store)
    application = create_worker_app(
        settings=WorkerSettings(
            environment=WorkerEnvironment.TEST,
            verification_keys={"worker-key-1": VERIFICATION_PUBLIC_KEY},
            allowed_upload_origin=UPLOAD_ORIGIN,
            artifact_manifest_sha256=worker_input_context.artifact_manifest.manifest_sha256,
            runtime_admission_id=RUNTIME_ADMISSION_ID,
            runtime_worker_instance_id=RUNTIME_WORKER_INSTANCE_ID,
        ),
        executor=executor,
        uploader=uploader,
        now=lambda: NOW,
    )

    with TestClient(application) as client:
        response = client.post(
            "/jobs/generate",
            json=request,
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"
    assert len(executor.workflows) == 1
    assert executor.workflows[0]["2-lora-1"] == {
        "class_type": "LoraLoader",
        "inputs": {
            "model": ["1", 0],
            "clip": ["1", 1],
            "lora_name": "style-runtime.safetensors",
            "strength_model": 0.75,
            "strength_clip": 0.75,
        },
    }

    asset_ids = [UUID(item["asset_id"]) for item in response.json()["outputs"]]
    async with worker_input_context.database.sessions() as session:
        for asset_id in asset_ids:
            finalized = await finalize_raw_master(
                session,
                worker_input_context.store,
                asset_id=asset_id,
                max_bytes=1_000_000,
                actor="synthetic-contract",
            )
            assert finalized.object_key.startswith("masters/")
        assets = list(
            (
                await session.scalars(
                    select(Asset).where(Asset.id.in_(asset_ids)).order_by(Asset.output_index)
                )
            ).all()
        )

    assert [asset.state for asset in assets] == [
        AssetState.AVAILABLE,
        AssetState.AVAILABLE,
    ]
    assert all(asset.object_key in worker_input_context.store.objects for asset in assets)


@pytest.mark.asyncio
async def test_anima_uses_split_runtime_artifacts_and_model_only_loras(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _anima_context(worker_input_context)

    workflow = GenerateEnvelope.model_validate(
        await _build(context),
        strict=True,
    ).payload.workflow

    assert workflow["1"]["inputs"]["unet_name"] == "anima-base-runtime.safetensors"
    assert workflow["3"]["inputs"]["clip_name"] == "anima-text-runtime.safetensors"
    assert workflow["4"]["inputs"]["vae_name"] == "anima-vae-runtime.safetensors"
    assert workflow["2-lora-1"] == {
        "class_type": "LoraLoaderModelOnly",
        "inputs": {
            "model": ["1", 0],
            "lora_name": "style-runtime.safetensors",
            "strength_model": 0.75,
        },
    }
    assert workflow["8"]["inputs"]["model"] == ["2-lora-1", 0]
    assert not any(
        node["class_type"] in {"CheckpointLoaderSimple", "LoraLoader"} for node in workflow.values()
    )
    validate_approved_workflow(workflow, DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES)


@pytest.mark.asyncio
async def test_anima_detailer_uses_split_runtime_artifacts_and_face_detector(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _anima_context(
        worker_input_context,
        workflow_body=ANIMA_DETAILER_WORKFLOW_BODY,
        detector=True,
    )

    workflow = GenerateEnvelope.model_validate(
        await _build(context),
        strict=True,
    ).payload.workflow

    assert workflow["13"] == {
        "class_type": "UltralyticsDetectorProvider",
        "inputs": {"model_name": "bbox/face-yolov8m.pt"},
    }
    assert workflow["14"]["class_type"] == "FaceDetailer"
    assert workflow["14"]["inputs"]["image"] == ["9", 0]
    assert workflow["14"]["inputs"]["model"] == ["2-lora-1", 0]
    assert workflow["14"]["inputs"]["clip"] == ["3", 0]
    assert workflow["14"]["inputs"]["vae"] == ["4", 0]
    assert workflow["14"]["inputs"]["positive"] == ["16", 0]
    assert workflow["14"]["inputs"]["negative"] == ["17", 0]
    assert workflow["15"]["inputs"]["images"] == ["14", 0]
    validate_approved_workflow(workflow, DEFAULT_APPROVED_WORKFLOW_NODE_CLASSES)


@pytest.mark.asyncio
@pytest.mark.parametrize("progressive", [False, True])
async def test_anima_separate_face_steps_change_only_the_face_node(
    worker_input_context: WorkerInputContext,
    progressive: bool,
) -> None:
    context = _anima_context(
        worker_input_context, workflow_body=ANIMA_DETAILER_WORKFLOW_BODY, detector=True
    )

    async def render(steps: int | None):
        parameters = dict(context.job_context.parameters)
        generation = {**parameters["generation"], "steps": 30}
        if steps is not None:
            generation["detailer_steps"] = steps
        parameters["generation"] = generation
        if progressive:
            parameters.update(
                schema_version=2,
                output_generations=[
                    {**generation, "seed": 42 + i, "outputs_per_job": 1} for i in range(2)
                ],
                output_prompt_resolutions=[{"seed": 42}, {"seed": 43}],
            )
        job = replace(
            context.job_context,
            parameters=parameters,
            parameters_sha256=canonical_sha256(parameters),
        )
        return GenerateEnvelope.model_validate(
            await _build(replace(context, job_context=job)), strict=True
        ).payload.workflow

    legacy = await render(None)
    optimized = await render(20)
    face_nodes = [node for node in legacy.values() if node["class_type"] == "FaceDetailer"]
    assert len(face_nodes) == (2 if progressive else 1)
    for node in face_nodes:
        assert node["inputs"]["steps"] == 30
        node["inputs"]["steps"] = 20
    assert legacy == optimized
    assert any(
        node["class_type"] == "KSampler" and node["inputs"]["steps"] == 30
        for node in optimized.values()
    )


@pytest.mark.asyncio
async def test_separate_face_steps_rejects_unreviewed_template(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _anima_context(worker_input_context)
    parameters = dict(context.job_context.parameters)
    parameters["generation"] = {**parameters["generation"], "detailer_steps": 20}
    job = replace(
        context.job_context, parameters=parameters, parameters_sha256=canonical_sha256(parameters)
    )
    with pytest.raises(WorkerInputError, match="separate face steps"):
        await _build(replace(context, job_context=job))


@pytest.mark.asyncio
async def test_anima_rejects_a_missing_split_runtime_artifact(
    worker_input_context: WorkerInputContext,
) -> None:
    context = _anima_context(worker_input_context)
    context = replace(
        context,
        artifact_manifest=create_artifact_manifest(
            tuple(
                artifact
                for artifact in context.artifact_manifest.artifacts
                if artifact.kind != ArtifactKind.VAE
            )
        ),
    )

    with pytest.raises(WorkerInputError, match="support artifacts"):
        await _build(context)


@pytest.mark.asyncio
async def test_rebuild_resigns_incomplete_upload_grants_on_the_exact_intents(
    worker_input_context: WorkerInputContext,
) -> None:
    first = GenerateEnvelope.model_validate(await _build(worker_input_context), strict=True)
    second = GenerateEnvelope.model_validate(await _build(worker_input_context), strict=True)

    assert [grant.asset_id for grant in first.payload.uploads] == [
        grant.asset_id for grant in second.payload.uploads
    ]
    assert [grant.upload_attempt_id for grant in first.payload.uploads] == [
        grant.upload_attempt_id for grant in second.payload.uploads
    ]
    assert [grant.fields["key"] for grant in first.payload.uploads] == [
        grant.fields["key"] for grant in second.payload.uploads
    ]


@pytest.mark.asyncio
async def test_rebuild_maps_active_verification_to_salad_input_deferral(
    worker_input_context: WorkerInputContext,
) -> None:
    first = GenerateEnvelope.model_validate(await _build(worker_input_context), strict=True)
    first_keys = [grant.fields["key"] for grant in first.payload.uploads]
    first_attempt_ids = [grant.upload_attempt_id for grant in first.payload.uploads]
    async with worker_input_context.database.sessions() as session:
        asset = await session.scalar(
            select(Asset).where(
                Asset.generation_job_id == worker_input_context.job_context.generation_job_id,
                Asset.output_index == 0,
            )
        )
        assert asset is not None
        asset.state = AssetState.VERIFYING
        asset.verification_lease_owner = "active-collector"
        asset.verification_lease_expires_at = datetime.now(UTC) + timedelta(minutes=5)
        await session.commit()

    with pytest.raises(SaladJobInputDeferredError):
        await _build(worker_input_context)

    async with worker_input_context.database.sessions() as session:
        assets = list(
            (
                await session.scalars(
                    select(Asset)
                    .where(
                        Asset.generation_job_id
                        == worker_input_context.job_context.generation_job_id
                    )
                    .order_by(Asset.output_index)
                )
            ).all()
        )

    assert [asset.staging_object_key for asset in assets] == first_keys
    assert [asset.asset_metadata["upload_attempt_id"] for asset in assets] == first_attempt_ids
    assert assets[0].state == AssetState.VERIFYING
    assert assets[1].state == AssetState.UPLOADING


@pytest.mark.asyncio
async def test_rebuild_salvages_visible_prior_upload_before_rotating_grant(
    worker_input_context: WorkerInputContext,
) -> None:
    first = GenerateEnvelope.model_validate(await _build(worker_input_context), strict=True)
    original = _png((25, 50, 75))
    await _StagingUploader(worker_input_context.store).upload(
        grant=first.payload.uploads[0],
        content=original,
        media_type="image/png",
    )

    second = GenerateEnvelope.model_validate(await _build(worker_input_context), strict=True)
    async with worker_input_context.database.sessions() as session:
        asset = await session.get(Asset, UUID(first.payload.uploads[0].asset_id))

    assert asset is not None
    assert asset.state == AssetState.AVAILABLE
    assert asset.object_key is not None
    assert worker_input_context.store.objects[asset.object_key].body == original
    assert second.payload.uploads[0].asset_id == first.payload.uploads[0].asset_id
    assert second.payload.uploads[0].upload_attempt_id != (
        first.payload.uploads[0].upload_attempt_id
    )


@pytest.mark.asyncio
async def test_rejects_parameter_digest_mismatch(
    worker_input_context: WorkerInputContext,
) -> None:
    bad_context = SaladJobInputContext(
        **{
            **worker_input_context.job_context.__dict__,
            "parameters_sha256": "0" * 64,
        }
    )
    async with worker_input_context.database.sessions() as session:
        provider = SaladWorkerJobInputProvider(
            session=session,
            store=worker_input_context.store,
            signing_key_id="worker-key-1",
            signing_private_key=SecretStr(SIGNING_PRIVATE_KEY),
            artifact_manifest=worker_input_context.artifact_manifest,
            artifact_manifest_sha256=(worker_input_context.artifact_manifest.manifest_sha256),
            runtime_admission_id=RUNTIME_ADMISSION_ID,
            runtime_worker_instance_id=RUNTIME_WORKER_INSTANCE_ID,
        )
        with pytest.raises(WorkerInputError, match="integrity"):
            await provider.build_job_input(bad_context)


@pytest.mark.asyncio
async def test_rejects_changed_workflow_bytes(
    worker_input_context: WorkerInputContext,
) -> None:
    worker_input_context.store.put_for_test(
        worker_input_context.workflow_key,
        b'{"changed":true}',
        content_type="application/json",
    )

    with pytest.raises(WorkerInputError, match="integrity"):
        await _build(worker_input_context)


@pytest.mark.asyncio
async def test_rejects_release_artifact_outside_the_materialized_worker_manifest(
    worker_input_context: WorkerInputContext,
) -> None:
    parameters = dict(worker_input_context.job_context.parameters)
    raw_checkpoint = parameters["checkpoint"]
    assert isinstance(raw_checkpoint, dict)
    parameters["checkpoint"] = {**raw_checkpoint, "sha256": "c" * 64}
    context = SaladJobInputContext(
        **{
            **worker_input_context.job_context.__dict__,
            "parameters": parameters,
            "parameters_sha256": canonical_sha256(parameters),
        }
    )

    async with worker_input_context.database.sessions() as session:
        provider = SaladWorkerJobInputProvider(
            session=session,
            store=worker_input_context.store,
            signing_key_id="worker-key-1",
            signing_private_key=SecretStr(SIGNING_PRIVATE_KEY),
            artifact_manifest=worker_input_context.artifact_manifest,
            artifact_manifest_sha256=(worker_input_context.artifact_manifest.manifest_sha256),
            runtime_admission_id=RUNTIME_ADMISSION_ID,
            runtime_worker_instance_id=RUNTIME_WORKER_INSTANCE_ID,
        )
        with pytest.raises(WorkerInputError, match="worker manifest"):
            await provider.build_job_input(context)
        assert list(await session.scalars(select(Asset))) == []


@pytest.mark.asyncio
async def test_rejects_unknown_or_structural_template_bindings(
    worker_input_context: WorkerInputContext,
) -> None:
    for marker in ("generation.missing", "generation"):
        body = json.dumps({"1": {"inputs": {"value": {"$gen": marker}}}}).encode()
        worker_input_context.store.put_for_test(
            worker_input_context.workflow_key,
            body,
            content_type="application/json",
        )
        parameters = dict(worker_input_context.job_context.parameters)
        raw_workflow = parameters["workflow"]
        assert isinstance(raw_workflow, dict)
        workflow = dict(raw_workflow)
        workflow["sha256"] = hashlib.sha256(body).hexdigest()
        parameters["workflow"] = workflow
        bad_context = SaladJobInputContext(
            **{
                **worker_input_context.job_context.__dict__,
                "parameters": parameters,
                "parameters_sha256": canonical_sha256(parameters),
            }
        )
        async with worker_input_context.database.sessions() as session:
            provider = SaladWorkerJobInputProvider(
                session=session,
                store=worker_input_context.store,
                signing_key_id="worker-key-1",
                signing_private_key=SecretStr(SIGNING_PRIVATE_KEY),
                artifact_manifest=worker_input_context.artifact_manifest,
                artifact_manifest_sha256=(worker_input_context.artifact_manifest.manifest_sha256),
                runtime_admission_id=RUNTIME_ADMISSION_ID,
                runtime_worker_instance_id=RUNTIME_WORKER_INSTANCE_ID,
            )
            with pytest.raises(WorkerInputError, match="binding"):
                await provider.build_job_input(bad_context)


@pytest.mark.asyncio
async def test_upload_grant_ttl_must_cover_acceptance_and_execution(
    worker_input_context: WorkerInputContext,
) -> None:
    async with worker_input_context.database.sessions() as session:
        with pytest.raises(ValueError, match="cover execution"):
            SaladWorkerJobInputProvider(
                session=session,
                store=worker_input_context.store,
                signing_key_id="worker-key-1",
                signing_private_key=SecretStr(SIGNING_PRIVATE_KEY),
                artifact_manifest=worker_input_context.artifact_manifest,
                artifact_manifest_sha256=(worker_input_context.artifact_manifest.manifest_sha256),
                runtime_admission_id=RUNTIME_ADMISSION_ID,
                runtime_worker_instance_id=RUNTIME_WORKER_INSTANCE_ID,
                signature_ttl_seconds=7200,
                upload_grant_ttl_seconds=8000,
            )


@pytest.mark.asyncio
async def test_anima_style_layers_preserve_explicit_face_prompt_and_seed(
    worker_input_context: WorkerInputContext,
) -> None:
    ctx = _anima_context(
        worker_input_context, workflow_body=ANIMA_DETAILER_WORKFLOW_BODY, detector=True
    )
    parameters = dict(ctx.job_context.parameters)
    parameters["generation"] = {
        **parameters["generation"],
        "style_prefix": "ink",
        "scene_direction": "Left of frame.",
    }
    ctx = replace(
        ctx,
        job_context=replace(
            ctx.job_context, parameters=parameters, parameters_sha256=canonical_sha256(parameters)
        ),
    )
    graph = GenerateEnvelope.model_validate(await _build(ctx)).payload.workflow
    texts = {n["inputs"]["text"] for n in graph.values() if n["class_type"] == "CLIPTextEncode"}
    assert "ink, private test prompt, Left of frame." in texts
    assert "ink, expressive face" in texts
    assert graph["8"]["inputs"]["seed"] == 42


@pytest.mark.asyncio
async def test_moss_snapref_signed_progressive_job(
    worker_input_context: WorkerInputContext, tmp_path: Path
) -> None:
    ctx = worker_input_context
    body = MOSS_BODY
    assert hashlib.sha256(body).hexdigest() == MOSS_WORKFLOW
    ctx.store.put_for_test(ctx.workflow_key, body, content_type="application/json")
    manifest = create_artifact_manifest(
        tuple(
            ModelArtifactSpec(
                kind=kind,
                logical_name=f"moss-{kind.value}",
                target_filename=name,
                sha256=sha,
                exact_size_bytes=size,
                max_size_bytes=size,
                source_object_id=f"models/{name}",
                source_object_version_id="v1",
            )
            for sha, (kind, name, size) in MOSS_STACK.items()
        )
    )
    key = "masters/reference.png"
    image = _png((90, 125, 155))
    digest = hashlib.sha256(image).hexdigest()
    ctx.store.put_for_test(key, image)
    master_id = uuid4()
    async with ctx.database.sessions() as session:
        version = await session.get(ReleaseVersion, ctx.job_context.release_version_id)
        previous = GenerationJob(
            release_version_id=version.id,
            logical_key="9" * 64,
            parameters={},
            parameters_sha256="1" * 64,
            provider="salad",
            expected_output_count=1,
        )
        session.add(previous)
        await session.flush()
        session.add(
            Asset(
                id=master_id,
                release_id=version.release_id,
                generation_job_id=previous.id,
                output_index=0,
                kind=AssetKind.RAW_MASTER,
                state=AssetState.AVAILABLE,
                storage_backend="memory",
                storage_bucket=ctx.store.bucket,
                object_key=key,
                object_version_id=ctx.store.objects[key].version_id,
                sha256=digest,
                content_type="image/png",
                image_format="PNG",
                width=32,
                height=24,
                byte_size=len(image),
            )
        )
        await session.commit()
    params = dict(ctx.job_context.parameters)
    generation = {
        **params["generation"],
        "style_asset_id": str(master_id),
        "style_sha256": digest,
        "style_strength": 0.8,
    }
    params.update(
        schema_version=2,
        loras=[],
        checkpoint={
            **params["checkpoint"],
            "sha256": MOSS_MODEL,
            "storage_key": "models/" + MOSS_STACK[MOSS_MODEL][1],
        },
        workflow={**params["workflow"], "sha256": MOSS_WORKFLOW},
        generation=generation,
        output_generations=[{**generation, "outputs_per_job": 1, "seed": i} for i in (42, 43)],
        output_prompt_resolutions=[{"seed": 42}, {"seed": 43}],
    )
    ctx = replace(
        ctx,
        artifact_manifest=manifest,
        job_context=replace(
            ctx.job_context, parameters=params, parameters_sha256=canonical_sha256(params)
        ),
    )
    request = await _build(ctx)
    envelope = GenerateEnvelope.model_validate(request, strict=True)
    reference = envelope.payload.style_reference
    assert reference.sha256 != digest and key not in reference.url
    preview_key = next(k for k in ctx.store.objects if k.startswith("dashboard-previews/"))
    preview = ctx.store.objects[preview_key]
    assert preview.version_id in reference.url and preview_key in reference.url
    assert reference.sha256 == hashlib.sha256(preview.body).hexdigest()
    assert "https:" not in json.dumps(envelope.payload.workflow)
    assert envelope.payload.workflow["11"]["inputs"]["strength"] == 0.8
    assert envelope.payload.workflow["11"]["inputs"]["mode"] == "Style"
    assert envelope.payload.workflow["2"]["inputs"]["type"] == "moss_image"

    class Download:
        async def download(self, *, url, expected_bytes):
            assert expected_bytes == len(preview.body) and url == reference.url
            return preview.body

    class Execute(_SyntheticComfyExecutor):
        def execute(self, workflow):
            assert (tmp_path / f"style-{reference.sha256}.png").is_file()
            return super().execute(workflow)[:1]

    executor = Execute()
    app = create_worker_app(
        settings=WorkerSettings(
            environment=WorkerEnvironment.TEST,
            verification_keys={"worker-key-1": VERIFICATION_PUBLIC_KEY},
            runtime_admission_id=RUNTIME_ADMISSION_ID,
            runtime_worker_instance_id=RUNTIME_WORKER_INSTANCE_ID,
            allowed_upload_origin=UPLOAD_ORIGIN,
            artifact_manifest_sha256=manifest.manifest_sha256,
        ),
        style_directory=tmp_path,
        executor=executor,
        uploader=_StagingUploader(ctx.store),
        payload_downloader=Download(),
        now=lambda: NOW,
    )
    with TestClient(app) as client:
        response = client.post("/jobs/generate", json=request)
        assert response.status_code == 200, response.text[:150]
    assert len(executor.workflows) == 2
    assert not (tmp_path / f"style-{reference.sha256}.png").exists()
