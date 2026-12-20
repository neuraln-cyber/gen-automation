"""Solo studio contracts for local presets and dashboard assets."""

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1] / "src/gen_automation"


def test_bulk_edits_restore_only_unchanged_draft_inputs() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the batch editor contract")
    script = (ROOT / "static/studio.js").read_text(encoding="utf-8")
    code = script[script.index("const bulk =") : script.index("const refreshSpecs")]
    harness = """
const assert = require("node:assert/strict");
class Field {
  constructor(value=""){this.value=value;this.max=80000;this.events={};}
  addEventListener(key,fn){this.events[key]=fn;}
  click(){this.events.click();}
}
const elements = new Map();
const form = {querySelector:s=>elements.get(s),contains:()=>true,
  dispatchEvent:()=>updateBulk(rows.length)};
const bulkNode = {querySelector:form.querySelector};
elements.set("[data-batch-bulk]",bulkNode);
for(const name of ["bulk-count","bulk-orientation","apply-batches","undo-batches","bulk-feedback"]){
  elements.set("[data-"+name+"]", new Field());
}
const rows=["4","17"].map(n=>({image_count:new Field(n),orientation:new Field("inherit")}));
const batches=()=>rows, field=(row,name)=>row[name];
class CustomEvent {}
"""
    assertions = """
const countInput = elements.get("[data-bulk-count]");
const applyButton = elements.get("[data-apply-batches]");
countInput.value="bad";
applyButton.click();
assert.deepEqual(rows.map(row=>row.image_count.value),["4","17"]);
countInput.value="12";
elements.get("[data-bulk-orientation]").value="portrait";
applyButton.click();
assert.ok(rows.every(row=>row.image_count.value==="12" && row.orientation.value==="portrait"));
undo.click();
assert.deepEqual(rows.map(row=>row.image_count.value),["4","17"]);
assert.ok(rows.every(row=>row.orientation.value==="inherit"));
countInput.value="10";
applyButton.click();
rows[0].image_count.value="21";
undo.click();
assert.equal(rows[0].image_count.value,"21");
assert.ok(undo.hidden);
"""
    result = subprocess.run(  # noqa: S603 - local harness with an executable resolved from PATH
        [node],
        input=harness + code + assertions,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_incremental_gallery_order_activity_and_review_scope() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the studio UI contracts")
    script = (ROOT / "static/dashboard.js").read_text(encoding="utf-8")
    code = (
        script[script.index("const compareAssets =") : script.index("const renderLatestAsset =")]
        + script[script.index("const reviewMatches =") : script.index("let bulkBindings;")]
        + script[
            script.index("function renderGenerationActivity") : script.index(
                "function initializeGenerationProgress"
            )
        ]
        + script[
            script.index("const addAssets =") : script.index(
                "const schedule =", script.index("const addAssets =")
            )
        ]
    )
    harness = """
const assert = require("node:assert/strict");
const assets = new Map(), expected = 5, events = [], cards = [];
const grid = {insertBefore(card, before) {
  assert.ok(!cards.includes(card), 'existing card moved');
  if (before) assert.ok(cards.includes(before));
  cards.splice(before ? cards.indexOf(before) : cards.length, 0, card);
}};
const document = {dispatchEvent:event => events.push(event.detail)};
class CustomEvent { constructor(name, options) {this.detail = options.detail;} }
const normalizedAsset = position => ({position, assetId:String(position)});
const createAssetCard = asset => ({id:asset.assetId});
let latest;
const renderLatestAsset = asset => {latest = asset.position;};
const renderCount = () => {};
addAssets([3,5,4]);
assert.equal(latest,4);
addAssets([2,3,1]);
assert.equal(latest,1);
assert.deepEqual(cards.map(c=>c.id),['1','2','3','4','5']);
assert.equal(events[1].addedCards.length,2);
assert.equal(addAssets([4]),0);
assert.equal(events.length,2);
const card={dataset:{batchIndex:'0',decision:'accept',selectedForX:'true'}};
assert.ok(reviewMatches(card,'accept','0'));
assert.ok(reviewMatches(card,'x',''));
assert.ok(!reviewMatches(card,'reject','0'));
assert.ok(!reviewMatches(card,'all','1'));
const fields = {}, node = {querySelector:k => fields[k] ||= {}};
const activity = {running:1,submitted:2,seconds_per_image:20,last_save_seconds:10,
  remaining_seconds:600};
renderGenerationActivity(node, activity);
assert.equal(fields['[data-activity-eta]'].textContent,'~10m');
assert.equal(fields['[data-activity-age]'].textContent,'10s ago');
renderGenerationActivity(node,{running:0,submitted:3,notice:'waiting'});
assert.equal(fields['[data-activity-eta]'].textContent,'—');
assert.equal(fields['[data-activity-notice]'].hidden,false);
renderGenerationActivity(node,null);
assert.ok(node.hidden);
"""
    result = subprocess.run(  # noqa: S603 - local harness with an executable resolved from PATH
        [node],
        input=code + harness,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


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
const urls = [];
let provideCursor = false;
const fetch = async url => {
  urls.push(url);
  calls++;
  return {ok:true,json:async()=>({items:[],next_cursor:provideCursor?'abc':null})};
};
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
  // Simulate a count/feed mismatch across a terminal cursor. Only one
  // catch-up pass is allowed, and completion must not loop on a bad feed.
  provideCursor = true;
  initializeLiveGeneratedAssets();
  await timer.callback();
  tick(1,true);
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(urls.at(-1).includes("cursor=abc"));
  assert.equal(timer.delay,0);
  await timer.callback();
  assert.ok(!urls.at(-1).includes("cursor="));
  tick(1,true);
  assert.equal(calls,7);
})().catch(err=>{console.error(err);process.exitCode=1;});
"""
    result = subprocess.run(  # noqa: S603 - local harness with an executable resolved from PATH
        [node], input=code + harness, text=True, capture_output=True, timeout=10, check=False
    )
    assert result.returncode == 0, result.stderr
