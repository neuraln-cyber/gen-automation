"""Exercise the actual nonroot Comfy node schemas, without GPU, weights or sampling."""

from pathlib import Path
from uuid import UUID

from gen_automation.i2v_worker.h3_variants import H3_V1_MODELS
from gen_automation.i2v_worker.models import GenerationSettings
from gen_automation.i2v_worker.workflow import load_workflow_template, render_workflow


def verify_eros_v1(nodes):
    from comfy_api.internal import _ComfyNodeInternal
    from comfy_api.latest import _io

    registry = nodes.NODE_CLASS_MAPPINGS
    template = load_workflow_template(
        Path("/opt/i2v/workflows/minimax-h3-eros-ref2va.api.json"), profile="minimax_h3"
    )
    for mode in ("preview", "full"):
        for attention in ("sla", "vsa", "dense"):
            settings = GenerationSettings.model_validate(
                {
                    "profile": "minimax_h3",
                    "h3_model_variant": "eros_v1",
                    "h3_v1": {"mode": mode, "attention": attention},
                }
            )
            graph = render_workflow(
                template,
                settings=settings,
                job_id=UUID(int=1),
                attempt_id=UUID(int=2),
                input_filename="reference.png",
                positive_prompt="Leaves move.",
                negative_prompt="",
                model_paths={key: item[2] for key, item in H3_V1_MODELS.items()},
            )[0]
            for node in graph.values():
                cls = registry[node["class_type"]]
                spec = cls.INPUT_TYPES()
                if issubclass(cls, _ComfyNodeInternal):
                    spec, _, _ = _io.get_finalized_class_inputs(spec, node["inputs"])
                required = spec.get("required", {})
                allowed = required | spec.get("optional", {})
                assert set(required) <= set(node["inputs"]) <= set(allowed), node["class_type"]
                for key, value in node["inputs"].items():
                    if isinstance(value, list):
                        source = registry[graph[value[0]]["class_type"]]
                        actual = source.RETURN_TYPES[value[1]]
                        assert actual == "*" or allowed[key][0] in ("*", actual), (key, actual)
