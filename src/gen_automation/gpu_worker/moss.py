"""One reviewed 3090 pilot stack. No filename heuristics, fallback or auto-download."""

from gen_automation.gpu_worker.artifacts import ArtifactKind, ModelArtifactSpec

MOSS_WORKFLOW = "3138d18b4b3dfa1747ed70fe3fbccf046240bfddaf8a19bab928aa74a24326ab"
MOSS_MODEL = "234e8fa8106bf2ac7f83586feb97054cf6e11a23e7cb2c5adfc808031d27b50b"
MOSS_ENCODER = "32e3787472f708fa5f83624acbf5ef23f7fc89c439e05065ea57cfe5a97f025a"
MOSS_VAE = "d8d52ba036475f5fb07c8b435e176d3d97ebfa82f0d1a1c317f9cc1e25bd013b"
MOSS_SNAPREF = "b8ab715273184e04524ac20be11fde44883d8a54acb3a330a5953fae3584eae9"
MOSS_STACK = {
    MOSS_MODEL: (ArtifactKind.DIFFUSION_MODEL, "miaomiao_moss_v11_int8.safetensors", 5413697704),
    MOSS_ENCODER: (ArtifactKind.TEXT_ENCODER, "qwen3.5_9b_int8_convrot.safetensors", 9748121532),
    MOSS_VAE: (ArtifactKind.VAE, "flux2-vae_small.safetensors", 249521340),
    MOSS_SNAPREF: (ArtifactKind.LORA, "snapref_moss_v4_fp8.safetensors", 740043664),
}


def valid_moss_stack(artifacts: tuple[ModelArtifactSpec, ...]) -> bool:
    return (
        len(artifacts) == len(MOSS_STACK)
        and {
            a.sha256: (a.kind, a.target_filename, a.exact_size_bytes)
            for a in artifacts
            if a.source_object_version_id
        }
        == MOSS_STACK
    )
