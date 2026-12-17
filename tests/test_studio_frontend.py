"""Solo studio contracts for local presets and dashboard assets."""

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1] / "src/gen_automation"


def test_dashboard_assets_are_served_without_embedding_styles(client: TestClient) -> None:
    page = client.get("/dashboard")
    assert page.status_code == 200
    assert "<style>" not in page.text
    for filename in ("dashboard_base.css", "studio.css", "studio.js"):
        url = f"/static/{filename}"
        assert url in page.text
        assert client.get(url).status_code == 200


def test_additive_import_preserves_old_ids_settings_and_queues() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the preset merge contract")
    script = (ROOT / "static/dashboard.js").read_text(encoding="utf-8")
    code = script[
        script.index("const appendImportedPresets") : script.index(
            "function initializeAutomationPresets"
        )
    ]
    harness = """
const assert = require("node:assert/strict");
const old = Array.from({length: 30}, (_, i) =>
  ({id: String(i), name: "Set " + i, profile: {width: 512 + i * 8}}));
const original = JSON.stringify(old);
const incoming = {id: "3", name: "SET 2", profile: {width: 896}, batch_plan: [{image_count: 7}]};
const result = appendImportedPresets(old, [incoming, incoming]);
assert.equal(result.length, 32);
assert.equal(JSON.stringify(result.slice(2)), original);
assert.equal(JSON.stringify(old), original);
assert.deepEqual(result[0].batch_plan, incoming.batch_plan);
assert.equal(result[1].profile.width, 896);
assert.equal(new Set(result.map(item => item.id)).size, 32);
assert.equal(new Set(result.map(item => item.name.toLowerCase())).size, 32);
assert.equal(incoming.id, "3");
"""
    result = subprocess.run(  # noqa: S603 - local test with an executable resolved from PATH
        [node], input=code + harness, text=True, capture_output=True, timeout=10, check=False
    )
    assert result.returncode == 0, result.stderr


def test_preview_refresh_is_driven_by_progress_not_repeated_counts() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the preview refresh contract")
    script = (ROOT / "static/dashboard.js").read_text(encoding="utf-8")
    code = script[
        script.index("function initializeLiveGeneratedAssets") : script.index(
            "function initializeGenerationProgress"
        )
    ]
    harness = """
const assert = require("node:assert/strict");
const listeners = {};
class HTMLElement {}
const panel = new HTMLElement();
panel.dataset = {liveAssetsUrl: "/feed"};
panel.querySelector = s => s === "[data-live-assets-grid]" ? new HTMLElement() : null;
panel.querySelectorAll = () => [];
const document = {querySelector: () => panel, visibilityState: "visible",
  addEventListener: (k,v) => {listeners[k] = v;}};
const window = {location:{href:"https://example.test/"}, clearTimeout(){},
  setTimeout: (callback, delay) => {timer = {callback, delay}; return 1;}};
let timer, calls = 0;
const integerValue = (x, fallback) => x ?? fallback;
const isRecord = x => Boolean(x);
const fetch = async () => {calls++;return {ok:true,json:async()=>({items:[]})}};
initializeLiveGeneratedAssets();
const tick = (generated, terminal=false) =>
  listeners["gen-automation:generation-progress"]({detail:{generated,terminal}});
(async()=>{
  await timer.callback();
  assert.equal(timer.delay,30000);
  tick(0); tick(0);
  assert.equal(calls,1);
  tick(1); tick(1);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls,2);
  assert.equal(timer.delay,5000);
  document.visibilityState = "hidden"; tick(2);
  assert.equal(calls,2);
  document.visibilityState = "visible"; listeners.visibilitychange();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls,3);
  tick(2,true);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls,4);
  tick(3); listeners.visibilitychange();
  assert.equal(calls,4);
})().catch(err=>{console.error(err);process.exitCode=1;});
"""
    result = subprocess.run(  # noqa: S603 - local harness with an executable resolved from PATH
        [node], input=code + harness, text=True, capture_output=True, timeout=10, check=False
    )
    assert result.returncode == 0, result.stderr
