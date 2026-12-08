import json
import shutil
import subprocess
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from gen_automation.config import Settings
from gen_automation.i2v_worker import eros_v1
from gen_automation.i2v_worker.h3_variants import H3_V1_MODELS, h3_job_matches_variant
from gen_automation.i2v_worker.media import resolve_generation_settings
from gen_automation.i2v_worker.models import GenerationSettings
from gen_automation.i2v_worker.workflow import load_workflow_template, render_workflow
from gen_automation.services.i2v_environment import i2v_worker_model_objects
from tests.test_h3_lokken_config import legacy_settings, manifest_values


def setting(**kwargs):
    return GenerationSettings.model_validate(
        {"profile": "minimax_h3", "h3_model_variant": "eros_v1", **kwargs}
    )


@pytest.mark.parametrize("mode", ["preview", "full"])
@pytest.mark.parametrize("attention", ["dense", "sla", "vsa"])
def test_reference_workflow(mode, attention):
    value = setting(seed=42, h3_v1={"mode": mode, "attention": attention})
    resolved = resolve_generation_settings(value, source_width=1120, source_height=1664)
    geo = eros_v1.geometry(resolved)
    assert (resolved.width, resolved.height) == (1120, 1664)
    template = load_workflow_template(
        Path(__file__).resolve().parents[1] / "workflows/minimax-h3-eros-ref2va.api.json",
        profile="minimax_h3",
    )
    paths = {k: v[2] for k, v in H3_V1_MODELS.items()}
    graph, seed, _ = render_workflow(
        template,
        settings=resolved,
        job_id=UUID(int=1),
        attempt_id=UUID(int=2),
        input_filename="ref.png",
        positive_prompt="<Picture 1> waves.",
        negative_prompt="",
        model_paths=paths,
    )
    assert seed == 42
    assert graph["2"]["inputs"]["unet_name"] == eros_v1.CHECKPOINT[2]
    assert graph["6"]["inputs"]["width"] == geo.base_width
    assert graph["v1-first"]["inputs"]["image"] == graph["6"]["inputs"]["ref_images.ref_image_0"]
    assert graph["6"]["inputs"]["prompt"] == "<Picture 1> waves."
    assert graph["15"]["inputs"]["samples"] == ["v1-split", 1]
    assert graph["v1-split"]["inputs"]["av_latent"] == ["12", 1]
    assert graph["10"]["inputs"]["sampler_name"] == "lcm"
    assert graph["11"]["inputs"]["steps"] == 8
    assert graph["11"]["inputs"]["scheduler"] == "simple"
    assert ("v1-sparse" in graph) == (attention != "dense")
    if attention != "dense":
        spec = graph["v1-sparse"]["inputs"]
        assert (spec["selection"], spec["selection.keep_percent"], spec["start_percent"]) == (
            attention,
            13 if attention == "sla" else 10,
            0.2,
        )
    if mode == "full":
        assert graph["v1-up"]["inputs"]["mode.width"] == geo.output_width
        assert graph["v1-sigmas"]["inputs"]["scheduler"] == "linear_quadratic"
        assert graph["v1-refine"]["inputs"]["noise"] == graph["12"]["inputs"]["noise"]
        assert graph["v1-second"]["inputs"]["latent"] == ["v1-av", 0]
        assert graph["13"]["inputs"]["samples"] == ["v1-refine", 0]
    else:
        assert "v1-up" not in graph and geo.output_width == geo.base_width
        assert graph["13"]["inputs"]["samples"] == ["v1-split", 0]
    assert GenerationSettings.model_validate(value.model_dump()) == value


def test_dashboard_v1_only(client):
    s = client.app.state.settings
    s.i2v_profile = "minimax_h3"
    s.i2v_h3_model_variant = "eros_v1"
    s.i2v_h3_advanced_sampling_enabled = True
    response = client.get("/dashboard/animations")
    assert response.status_code == 200
    page = response.text
    for part in (
        "Eros Max v1.0",
        'name="v1_mode"',
        'name="v1_attention"',
        'value="lcm" selected',
        'value="linear_quadratic" selected',
        "Restore Eros v1 defaults",
    ):
        assert part in page
    assert 'name="lokken_rtx_scale"' not in page
    assert "Eros Max Beta 5" not in page


def config(models):
    original = legacy_settings()
    return Settings.model_validate(
        {
            **original.model_dump(),
            **manifest_values(models),
            "i2v_h3_model_variant": "eros_v1",
            "i2v_h3_first_frame_enabled": True,
        }
    )


def test_exact_runtime_manifest():
    assert {obj.role for obj in i2v_worker_model_objects(config(H3_V1_MODELS))} == set(H3_V1_MODELS)
    assert not h3_job_matches_variant(
        {"profile": "minimax_h3", "h3_model_variant": "eros_beta5"}, "eros_v1"
    )
    assert (
        "h3_v1"
        not in GenerationSettings(profile="minimax_h3", h3_model_variant="eros_beta5").model_dump()
    )


@pytest.mark.parametrize("role", H3_V1_MODELS)
def test_no_alternate_models(role):
    models = dict(H3_V1_MODELS)
    _, size, name = models[role]
    models[role] = ("c" * 64, size, name)
    with pytest.raises(ValidationError):
        config(models)


@pytest.mark.parametrize(
    "override",
    [
        {"h3_image_mode": "reference"},
        {"cfg": 2},
        {"match_source_resolution": True},
        {"h3_v1": {"mode": "invalid"}},
        {"h3_v1": {"target_megapixels": 9}},
        {"h3_model_variant": "eros_beta5", "h3_v1": {}},
    ],
)
def test_invalid_settings(override):
    with pytest.raises(ValidationError):
        setting(**override)


def test_v1_dashboard_roundtrips_preview_full_and_source_aspect():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for dashboard behavior")
    script = r"""
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync('src/gen_automation/static/i2v.js','utf8');
const v1Defaults={mode:'full',attention:'sla',base_megapixels:.3,target_megapixels:1};
const fields={width:768,height:1344,match_source_aspect:true,match_source_resolution:false,
 v1_mode:'full',v1_attention:'sla',lokken_base_megapixels:.3,lokken_target_megapixels:1,
 h3_refine_steps:3,h3_refine_scheduler:'linear_quadratic',h3_refine_denoise:.3};
const elements=Object.fromEntries(Object.entries(fields).map(([name,value])=>[
 name,typeof value==='boolean'?{name,type:'checkbox',checked:value}:{name,value:String(value)}]));
const state={selected:{sourceWidth:810,sourceHeight:1440},loraSelections:new Map(),loraCatalog:[]};
const summary={},ctx=vm.createContext({erosV1:true,lokken:false,isH3:true,h3ModelVariant:'eros_v1',
 h3AdvancedSamplingEnabled:true,v1Defaults,state,form:{elements},q:()=>summary,CSS:{escape:v=>v},
 workerSettingDefaults:{profile:'minimax_h3',h3_model_variant:'eros_v1'},
 advanced:{querySelectorAll:()=>Object.values(elements),
 querySelector:s=>elements[s.match(/name="([^"]+)"/)?.[1]]},root:{querySelector:()=>null},
 loraList:{querySelectorAll:()=>[]},loraWriteBlocked:()=>false,setLoraSelections:()=>{},updateDuration:()=>{}});
const section=src.slice(src.indexOf('  function collectSettings('),
 src.indexOf('  function setLoraSelections('));
vm.runInContext(section,ctx);
vm.runInContext("applySettings({h3_v1:{mode:'preview',attention:'vsa',base_megapixels:.4}})",ctx);
assert(elements.h3_refine_steps.disabled);assert.match(summary.textContent,/no second pass/);
const preview=JSON.parse(JSON.stringify(vm.runInContext('collectSettings()',ctx)));
assert.equal(preview.h3_v1.mode,'preview');assert.equal(preview.h3_v1.attention,'vsa');
assert.equal(preview.h3_v1.base_megapixels,.4);assert(!('h3_lokken' in preview));
elements.v1_mode.value='full';elements.v1_attention.value='dense';elements.lokken_target_megapixels.value='1.3';
vm.runInContext('syncAspectControls()',ctx);assert.equal(elements.h3_refine_scheduler.disabled,false);
const full=JSON.parse(JSON.stringify(vm.runInContext('collectSettings()',ctx)));
assert.equal(full.width,810);assert.equal(full.height,1440);assert(!('v1_mode' in full));
console.log(JSON.stringify({full,summary:summary.textContent}));
"""
    out = subprocess.run(  # noqa: S603 - fixed in-repo JS, no user arguments
        [node, "-e", script],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    result = json.loads(out.stdout)
    full = GenerationSettings.model_validate(result["full"])
    size = eros_v1.geometry(full)
    assert full.h3_v1.mode == "full" and full.h3_v1.attention == "dense"
    assert f"refined output {size.output_width} \u00d7 {size.output_height}" in result["summary"]
