"""Single-image adaptation of TenStrip v1 + Lokken Ref simple v1f (no RTX)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from gen_automation.i2v_worker.h3_lokken import LokkenGeometry, megapixel_canvas

if TYPE_CHECKING:
    from gen_automation.i2v_worker.models import GenerationSettings

VARIANT = "eros_v1"
RECIPE = "eros-v1-ref2va-simple-1f-native"
CHECKPOINT = (
    "267331410282a5dab628632d62db1fbac4e96f4e3f8d488099cf33a58bb8e1d2",
    20197375632,
    "10Eros_Max_8stepTurbo_v1.0_ref2va_orthfix_int8.safetensors",
)
UPSCALE_ROLE = "h3_v1_upscaler"
UPSCALER = (
    "6e0f35692784ba2376704a48a90fb07f90aef76ef21200d5525d6627a54fe909",
    364308928,
    "minimax_h3_latent_upscaler_2d_conv_v1_fp16.safetensors",
)


def geometry(settings: GenerationSettings) -> LokkenGeometry:
    opts = settings.h3_v1
    if settings.h3_model_variant != VARIANT or opts is None:
        raise ValueError("Missing Eros v1 recipe")
    bw, bh = megapixel_canvas(settings.width, settings.height, opts.base_megapixels)
    rw, rh = megapixel_canvas(bw, bh, opts.target_megapixels)
    if min(bw, bh) < 128 or max(rw, rh) > 4096 or rw <= bw or rh <= bh:
        raise ValueError("Eros v1 aspect or resolution exceeds the worker envelope")
    ow, oh = (bw, bh) if opts.mode == "preview" else (rw, rh)
    return LokkenGeometry(bw, bh, rw, rh, ow, oh)


def build(graph: dict[str, Any], settings: GenerationSettings) -> dict[str, Any]:
    opts = settings.h3_v1
    assert opts is not None
    size = geometry(settings)

    def put(key: str, kind: str, **inputs: object) -> None:
        graph[key] = {"class_type": kind, "inputs": inputs}

    # Preserve the frozen LoRA chain attached to the shift node.
    model = ["7", 0]
    if opts.attention != "dense":
        vsa = opts.attention == "vsa"
        put(
            "v1-sparse",
            "BlockSparseAttention",
            model=model,
            selection=opts.attention,
            **{"selection.keep_percent": 10.0 if vsa else 13.0},
            start_percent=0.2,
            end_percent=1.0,
            dense_blocks="",
            min_tokens=12288,
            extra_tokens=0 if vsa else 256,
            sink_conditioning="exact_kv_and_rows",
            verbose=False,
        )
        model = ["v1-sparse", 0]
    put("h3-kitchen", "ModelAttentionBackend", model=model, attention="comfy kitchen attention")
    model = ["h3-kitchen", 0]
    put(
        "v1-image",
        "ImageScale",
        image=["1", 0],
        upscale_method="lanczos",
        width=size.refine_width,
        height=size.refine_height,
        crop="center",
    )
    graph["6"]["inputs"].update(
        width=size.base_width,
        height=size.base_height,
        **{"ref_images.ref_image_0": ["v1-image", 0]},
    )

    def guide(name: str, latent: list[object]) -> None:
        put(
            name,
            "MiniMaxH3AddGuide",
            positive=["6", 0],
            latent=latent,
            vae=["4", 0],
            image=["v1-image", 0],
            frame_idx=0,
        )

    guide("v1-first", ["6", 1])
    graph["9"]["inputs"].update(model=model, conditioning=["v1-first", 0])
    graph["11"]["inputs"].update(model=model, denoise=settings.h3_denoise)
    put("v1-split", "LTXVSeparateAVLatent", av_latent=["12", 1])
    graph["15"]["inputs"]["samples"] = ["v1-split", 1]
    graph["13"]["inputs"]["samples"] = ["v1-split", 0]
    if opts.mode == "full":
        put(
            "v1-up",
            "MinimaxH3LatentUpscalerNode2D",
            latent=["v1-split", 0],
            model_name=UPSCALER[2],
            mode="target dimensions",
            **{
                "mode.width": size.refine_width,
                "mode.height": size.refine_height,
                "temporal_chunking.chunk_frames": 32,
            },
            align=32,
            sharpness=1,
            temporal_chunking="chunked",
            force_unload=True,
            device="cuda",
            precision="fp16",
        )
        put("v1-av", "LTXVConcatAVLatent", video_latent=["v1-up", 0], audio_latent=["v1-split", 1])
        guide("v1-second", ["v1-av", 0])
        put("v1-guider", "BasicGuider", model=model, conditioning=["v1-second", 0])
        put(
            "v1-sigmas",
            "BasicScheduler",
            model=model,
            scheduler=settings.h3_refine_scheduler,
            steps=settings.h3_refine_steps,
            denoise=settings.h3_refine_denoise,
        )
        put(
            "v1-refine",
            "SamplerCustomAdvanced",
            noise=["8", 0],
            sampler=["10", 0],
            guider=["v1-guider", 0],
            sigmas=["v1-sigmas", 0],
            latent_image=["v1-av", 0],
        )
        graph["13"]["inputs"]["samples"] = ["v1-refine", 0]
    return graph
