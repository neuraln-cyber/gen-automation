(() => {
  "use strict";

  const root = document.querySelector("[data-i2v-studio]");
  if (!root) return;

  const apiBase = root.dataset.apiBase || "/api/v1/i2v";
  const csrfToken = root.dataset.csrfToken || "";
  const canManage = root.dataset.canManage === "true";
  const hiresProfileEnabled = root.dataset.hiresProfileEnabled === "true";
  const initialLoraProfileEnabled = root.dataset.loraProfileEnabled === "true";
  const videoProfile = root.dataset.videoProfile || "wan22";
  const isH3 = videoProfile === "minimax_h3";
  const h3ModelVariant = root.dataset.h3ModelVariant || "turbo_v2";
  const h3AdvancedSamplingEnabled = root.dataset.h3AdvancedSamplingEnabled === "true";
  const sourceResolutionEnabled = root.dataset.sourceResolutionEnabled === "true";
  const h3DiagnosticsEnabled = root.dataset.h3DiagnosticsEnabled === "true";
  const h3FirstFrameEnabled = root.dataset.h3FirstFrameEnabled === "true";
  const erosAuthorRecipe = isH3 && h3ModelVariant === "eros_beta5" && root.dataset.erosAuthorRecipe === "true";
  const erosV1 = isH3 && h3ModelVariant === "eros_v1";
  const lokken = isH3 && h3ModelVariant === "eros_beta7_lokken";
  const v1Defaults = {mode: "full", attention: "sla", base_megapixels: 0.3, target_megapixels: 1};
  const erosBeta7 = isH3 && ["eros_beta7", "eros_beta7_lokken"].includes(h3ModelVariant);
  const lokkenDefaults = {base_megapixels: 0.3, target_megapixels: 1, rtx_scale: 1.2, grain_strength: 0.005, encoder_preset: "medium"};
  const maxImageBytes = Number(root.dataset.maxImageBytes || 0);
  const scope = document.body.dataset.automationStorageScope || "operator";
  const legacyDraftKey = `i2v-draft-v2:${videoProfile}:${scope}`;
  const draftKey = isH3 && h3AdvancedSamplingEnabled
    ? `i2v-draft-v3:${videoProfile}:${h3ModelVariant}:${scope}`
    : (isH3 ? legacyDraftKey : `i2v-draft-v1:${scope}`);
  const form = root.querySelector("[data-generation-form]");
  const advanced = root.querySelector("[data-advanced-settings]");
  const sourceLibrary = root.querySelector("[data-source-library]");
  const selectedCard = root.querySelector("[data-selected-source]");
  const assetIdForm = root.querySelector("[data-asset-id-form]");
  const assetIdInput = root.querySelector("[data-asset-id-input]");
  const assetIdButton = root.querySelector("[data-select-asset-id]");
  const assetIdStatus = root.querySelector("[data-asset-id-status]");
  const enqueueButton = root.querySelector("[data-enqueue]");
  const globalStatus = root.querySelector("[data-global-status]");
  const presetSelect = root.querySelector("[data-preset-select]");
  const queue = root.querySelector("[data-job-queue]");
  const videoGrid = root.querySelector("[data-video-grid]");
  const loraList = root.querySelector("[data-lora-list]");
  const loraStatus = root.querySelector("[data-lora-status]");
  const loraEffective = root.querySelector("[data-lora-effective]");
  const loraEffectiveText = root.querySelector("[data-lora-effective-text]");
  const clearLorasButton = root.querySelector("[data-clear-loras]");
  const presetDialog = root.querySelector("[data-preset-dialog]");
  const presetDialogForm = root.querySelector("[data-preset-dialog-form]");
  const presetName = root.querySelector("[data-preset-name]");
  const draftState = root.querySelector("[data-draft-state]");
  const sourcePageSize = 24;
  const state = {
    selected: null,
    presets: [],
    jobs: [],
    sourceLimit: sourcePageSize,
    loraCatalog: [],
    loraSelections: new Map(),
    loraProfileEnabled: initialLoraProfileEnabled,
    loraCatalogLoaded: false,
    loraCatalogError: false,
    maximumLoraSelections: 0,
  };
  const assetIdPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/iu;
  const maxLoopDurationSeconds = 25;
  const maxLoopCycles = 20;
  const workerSettingDefaults = {
    profile: videoProfile,
    frame_count: 81,
    fps: 16,
    width: 576,
    height: 1024,
    match_source_aspect: false,
    seed: -1,
    steps: 4,
    high_end_step: 2,
    cfg: 1,
    high_shift: 5,
    low_shift: 5,
    sampler: "euler",
    scheduler: "linear_quadratic",
    interpolation: "none",
    upscale: "none",
    loop: false,
    loop_count: 2,
    color_transfer: false,
    tiled_vae: false,
    face_fidelity: "stable_expression",
    runpod_authorization: "sfw",
    loras: [],
  };
  if (isH3) Object.assign(workerSettingDefaults, {
    frame_count: 124, fps: 24, steps: 4, scheduler: "simple",
    face_fidelity: "off", video_shift: 8, audio_shift: 4, match_source_aspect: true,
    h3_loras: [],
    match_source_resolution: false,
    h3_save_base_video: false,
  });
  const h3SamplingDefaults = {
    steps: ["eros_beta5", "eros_beta7"].includes(h3ModelVariant) ? 8 : (["hybrid_v2", "fl2va_int8"].includes(h3ModelVariant) ? 20 : 4), cfg: 1,
    sampler: erosBeta7 ? "er_sde" : (["hybrid_v2", "fl2va_int8", "eros_beta5"].includes(h3ModelVariant) ? "res_multistep" : "euler"),
    scheduler: erosBeta7 ? "sgm_uniform" : "simple",
    video_shift: ["hybrid_v2", "fl2va_int8", "eros_beta5", "eros_beta7"].includes(h3ModelVariant) ? 12 : 8,
    audio_shift: ["fl2va_int8", "eros_beta5", "eros_beta7"].includes(h3ModelVariant) ? 3 : 4,
    h3_denoise: 1, h3_refine_steps: erosBeta7 ? 3 : (h3ModelVariant === "eros_beta5" ? 4 : 1), h3_refine_cfg: 1, h3_refine_denoise: erosBeta7 ? 0.3 : 0.2,
    h3_refine_sampler: null, h3_refine_scheduler: "simple",
  };
  if (erosV1) Object.assign(h3SamplingDefaults, {steps: 8, cfg: 1, sampler: "lcm", scheduler: "simple", video_shift: 12, audio_shift: 3, h3_attention_backend: "comfy_kitchen", h3_image_mode: "first_frame", h3_refine_steps: 3, h3_refine_denoise: 0.3, h3_refine_scheduler: "linear_quadratic", h3_v1: {...v1Defaults}});
  if (erosAuthorRecipe) Object.assign(h3SamplingDefaults, {
    steps: 6, sampler: "er_sde", scheduler: "beta57", h3_attention_backend: "comfy_kitchen",
  });
  if (erosBeta7) h3SamplingDefaults.h3_attention_backend = "comfy_kitchen";
  if (lokken) Object.assign(h3SamplingDefaults, {
    steps: 8, video_shift: 12, audio_shift: 3, h3_image_mode: "first_frame",
    h3_latent_contrast: 1, h3_lokken: {...lokkenDefaults},
  });
  if (isH3 && ["eros_beta5", "eros_beta7"].includes(h3ModelVariant)) h3SamplingDefaults.h3_latent_contrast = 1;
  if (isH3 && h3AdvancedSamplingEnabled) Object.assign(workerSettingDefaults, h3SamplingDefaults);
  if (isH3 && ["eros_beta5", "eros_beta7"].includes(h3ModelVariant)) Object.assign(workerSettingDefaults, {width: 768, height: 1344});
  if (lokken || erosV1) Object.assign(workerSettingDefaults, h3SamplingDefaults, {
    width: 768, height: 1344, h3_model_variant: h3ModelVariant,
  });
  let saveTimer = null;

  const q = (selector) => root.querySelector(selector);
  const text = (tag, value, className = "") => {
    const node = document.createElement(tag);
    node.textContent = value;
    if (className) node.className = className;
    return node;
  };

  async function api(path, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = new Headers(options.headers || {});
    if (method !== "GET" && method !== "HEAD") headers.set("X-CSRF-Token", csrfToken);
    if (options.body && !(options.body instanceof FormData)) headers.set("Content-Type", "application/json");
    const response = await fetch(`${apiBase}${path}`, {
      credentials: "same-origin",
      ...options,
      method,
      headers,
    });
    if (!response.ok) {
      let detail = `Request failed (${response.status})`;
      try {
        const payload = await response.json();
        if (typeof payload.detail === "string") detail = payload.detail;
        else if (Array.isArray(payload.detail)) detail = payload.detail.map((item) => item.msg).join("; ");
      } catch (_) { /* response was not JSON */ }
      throw new Error(detail);
    }
    if (response.status === 204) return null;
    return response.json();
  }

  function announce(message, error = false) {
    globalStatus.textContent = message;
    globalStatus.classList.toggle("error", error);
    globalStatus.hidden = !message;
  }

  function friendlyBytes(value) {
    if (!Number.isFinite(value) || value <= 0) return "Unknown size";
    const units = ["B", "KB", "MB", "GB"];
    let size = value;
    let index = 0;
    while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
    return `${size.toFixed(index ? 1 : 0)} ${units[index]}`;
  }

  function friendlyDate(value) {
    if (!value) return "Not reported";
    const parsed = new Date(value);
    return Number.isNaN(parsed.valueOf()) ? "Not reported" : parsed.toLocaleString();
  }

  function setSelected(selected) {
    state.selected = selected;
    selectedCard.hidden = !selected;
    if (selected) {
      const selectedImage = q("[data-selected-image]");
      selectedImage.hidden = !selected.preview;
      if (selected.preview) selectedImage.src = selected.preview;
      else selectedImage.removeAttribute("src");
      q("[data-selected-name]").textContent = selected.name;
      q("[data-selected-size]").textContent = selected.detail || "Ready";
    }
    sourceLibrary.querySelectorAll(".i2v-source-card").forEach((card) => {
      card.classList.toggle("selected", selected?.assetId === card.dataset.assetId);
    });
    syncAspectControls();
    updateSubmitState();
    scheduleDraftSave();
  }

  function updateSubmitState() {
    const copies = Math.max(1, Number(form.elements.batch_count.value) || 1);
    const promptConflict = selectedManualPromptConflicts().length > 0;
    const loraBlocked = loraWriteBlocked();
    const resolutionError = sourceResolutionError();
    enqueueButton.disabled = !hiresProfileEnabled || !canManage || !state.selected || !form.elements.positive_prompt.value.trim() || promptConflict || loraBlocked || Boolean(resolutionError);
    q("[data-submit-summary]").textContent = !hiresProfileEnabled
      ? "Video generation is paused pending worker and cost checks"
      : loraBlocked
      ? loraBlockMessage()
      : resolutionError
      ? resolutionError
      : state.selected
      ? `${copies} ${copies === 1 ? "generation" : "generations"} will be added to the queue`
      : "Select a source to continue";
    q("[data-preset-save]").disabled = !canManage || loraBlocked;
    updatePresetButtons();
  }

  async function loadSources({ append = false } = {}) {
    const items = await api(`/source-images?limit=${state.sourceLimit}`);
    if (!append) sourceLibrary.replaceChildren();
    if (!items.length) {
      if (!append) {
        sourceLibrary.append(text("p", "No completed generation images are available yet.", "muted"));
      }
      return;
    }
    const existingAssetIds = new Set(
      [...sourceLibrary.querySelectorAll("[data-asset-id]")]
        .map((card) => card.dataset.assetId)
        .filter(Boolean),
    );
    items.forEach((item) => {
      if (existingAssetIds.has(item.asset_id)) return;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "i2v-source-card";
      button.dataset.assetId = item.asset_id;
      const image = document.createElement("img");
      image.src = item.preview_url;
      image.alt = item.display_name;
      image.loading = "lazy";
      button.append(image, text("span", item.display_name));
      button.addEventListener("click", () => setSelected({
        kind: "asset",
        assetId: item.asset_id,
        name: item.display_name,
        preview: item.preview_url,
        sourceWidth: item.width,
        sourceHeight: item.height,
        detail: `${item.width} × ${item.height} · ${friendlyBytes(item.byte_size)}`,
      }));
      sourceLibrary.append(button);
    });
    q("[data-load-more-sources]").hidden = state.sourceLimit >= 200 || items.length < state.sourceLimit;
    if (state.selected?.assetId) setSelected(state.selected);
  }

  function activateSourceTab(name) {
    root.querySelectorAll("[data-source-tab]").forEach((button) => {
      const active = button.dataset.sourceTab === name;
      button.classList.toggle("active", active);
      button.setAttribute("aria-selected", String(active));
    });
    root.querySelectorAll("[data-source-view]").forEach((view) => {
      view.hidden = view.dataset.sourceView !== name;
    });
  }

  function setAssetIdStatus(message, error = false) {
    assetIdStatus.textContent = message;
    assetIdStatus.classList.toggle("error", error);
  }

  async function selectAssetById(event) {
    event.preventDefault();
    const assetId = assetIdInput.value.trim();
    assetIdInput.value = assetId;
    assetIdInput.setCustomValidity("");
    if (!assetIdPattern.test(assetId)) {
      const message = "Enter a complete asset UUID, including its four hyphens.";
      assetIdInput.setCustomValidity(message);
      setAssetIdStatus(message, true);
      assetIdInput.reportValidity();
      return;
    }

    assetIdForm.setAttribute("aria-busy", "true");
    assetIdInput.disabled = true;
    assetIdButton.disabled = true;
    assetIdButton.textContent = "Selecting…";
    setAssetIdStatus("Registering the generated image…");
    try {
      const input = await api("/inputs/from-asset", {
        method: "POST",
        body: JSON.stringify({ asset_id: assetId }),
      });
      const registeredAssetId = input.asset_id || assetId;
      form.elements.match_source_aspect.checked = true;
      setSelected({
        kind: "input",
        inputId: input.input_id,
        assetId: registeredAssetId,
        name: input.display_name,
        preview: `${apiBase}/source-images/${registeredAssetId}/preview/${input.sha256.slice(0, 16)}.jpg`,
        sourceWidth: input.width,
        sourceHeight: input.height,
        detail: `${input.width} × ${input.height} · ${friendlyBytes(input.byte_size)}`,
      });
      setAssetIdStatus(`Selected ${input.width} × ${input.height} source image.`);
      announce("Generated image selected. Add motion direction and queue the generation.");
    } catch (error) {
      setAssetIdStatus(error.message, true);
      announce(error.message, true);
    } finally {
      assetIdForm.setAttribute("aria-busy", "false");
      assetIdInput.disabled = !canManage;
      assetIdButton.disabled = !canManage;
      assetIdButton.textContent = "Use image";
    }
  }

  function uploadDirect(grant, file, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open(grant.method, grant.url, true);
      Object.entries(grant.headers || {}).forEach(([name, value]) => xhr.setRequestHeader(name, value));
      xhr.upload.addEventListener("progress", (event) => {
        if (event.lengthComputable) onProgress(Math.round((event.loaded / event.total) * 100));
      });
      xhr.addEventListener("load", () => {
        if (xhr.status >= 200 && xhr.status < 300) resolve();
        else reject(new Error(`Private storage rejected the upload (${xhr.status})`));
      });
      xhr.addEventListener("error", () => reject(new Error("The image upload could not reach private storage")));
      if (grant.method.toUpperCase() === "POST") {
        const body = new FormData();
        Object.entries(grant.fields || {}).forEach(([name, value]) => body.append(name, value));
        body.append("file", file);
        xhr.send(body);
      } else {
        xhr.setRequestHeader("Content-Type", grant.content_type);
        xhr.send(file);
      }
    });
  }

  async function uploadImage(file) {
    if (!file) return;
    if (!["image/jpeg", "image/png", "image/webp"].includes(file.type)) {
      announce("Choose a JPEG, PNG, or WebP image.", true); return;
    }
    if (maxImageBytes && file.size > maxImageBytes) {
      announce(`The image exceeds the ${friendlyBytes(maxImageBytes)} upload limit.`, true); return;
    }
    const box = q("[data-upload-progress]");
    const meter = q("[data-upload-meter]");
    const percent = q("[data-upload-percent]");
    const uploadStatus = q("[data-upload-status]");
    box.hidden = false;
    meter.value = 0;
    percent.textContent = "0%";
    uploadStatus.textContent = "Preparing private upload…";
    try {
      const grant = await api("/inputs/uploads", {
        method: "POST",
        body: JSON.stringify({ display_name: file.name, content_type: file.type }),
      });
      uploadStatus.textContent = "Uploading directly to private storage…";
      await uploadDirect(grant, file, (value) => { meter.value = value; percent.textContent = `${value}%`; });
      uploadStatus.textContent = "Verifying image…";
      const input = await api(`/inputs/uploads/${grant.upload_id}:complete`, {
        method: "POST",
        body: JSON.stringify({ display_name: file.name }),
      });
      meter.value = 100;
      percent.textContent = "100%";
      uploadStatus.textContent = "Verified and ready";
      setSelected({
        kind: "input", inputId: input.input_id, name: input.display_name, preview: "",
        sourceWidth: input.width, sourceHeight: input.height,
        detail: `${input.width} × ${input.height} · ${friendlyBytes(input.byte_size)}`,
      });
      announce("Image verified. Add motion direction and queue the generation.");
    } catch (error) {
      uploadStatus.textContent = "Upload failed";
      announce(error.message, true);
    }
  }

  function collectSettings() {
    if (loraWriteBlocked()) throw new Error(loraBlockMessage());
    const contrast = advanced.querySelector('[name="h3_latent_contrast"]');
    if (contrast && (contrast.value.trim() === "" || !Number.isFinite(Number(contrast.value)) || Number(contrast.value) < 0 || Number(contrast.value) > 3)) {
      throw new Error("Enter a finite Eros latent contrast between 0 and 3 (1 = unchanged).");
    }
    if (contrast?.disabled && Number(contrast.value) !== 1) {
      throw new Error("This saved contrast setting awaits the matching worker update. Set 1 for unchanged output.");
    }
    if ([...loraList.querySelectorAll('input[type="number"]')].some((field) => !field.disabled && !field.validity.valid)) {
      throw new Error("Enter a valid finite strength for each selected LoRA.");
    }
    const settings = { ...workerSettingDefaults };
    const resolutionError = sourceResolutionError();
    if (resolutionError) throw new Error(resolutionError);
    const numbers = new Set(["frame_count", "fps", "width", "height", "seed", "steps", "high_end_step", "cfg", "high_shift", "low_shift", "loop_count", "video_shift", "audio_shift", "h3_denoise", "h3_refine_steps", "h3_refine_cfg", "h3_refine_denoise", "h3_latent_contrast"]);
    advanced.querySelectorAll("input[name], select[name]").forEach((field) => {
      if (field.name.startsWith("lokken_") || field.name.startsWith("v1_")) return;
      if (field.type === "checkbox") settings[field.name] = field.checked;
      else if (numbers.has(field.name)) settings[field.name] = Number(field.value);
      else settings[field.name] = field.value;
    });
    if (lokken) {
      settings.h3_lokken = Object.fromEntries(Object.keys(lokkenDefaults).map((name) => [
        name, name === "encoder_preset" ? form.elements[`lokken_${name}`].value
          : Number(form.elements[`lokken_${name}`].value),
      ]));
    }
    const authorization = root.querySelector("#i2v-runpod-authorization");
    if (erosV1) settings.h3_v1 = {
      mode: form.elements.v1_mode.value, attention: form.elements.v1_attention.value,
      base_megapixels: Number(form.elements.lokken_base_megapixels.value), target_megapixels: Number(form.elements.lokken_target_megapixels.value),
    };
    settings.runpod_authorization = authorization?.checked ? "written_permission" : "sfw";
    if (isH3) {
      if (h3AdvancedSamplingEnabled) {
        settings.h3_model_variant = h3ModelVariant;
        settings.h3_refine_sampler = settings.h3_refine_sampler || null;
      }
      if (settings.match_source_resolution) settings.match_source_aspect = false;
      settings.loras = [];
      settings.h3_loras = [...state.loraSelections].map(([artifactId, strength]) => ({
        artifact_id: artifactId,
        sha256: state.loraCatalog.find((entry) => entry.catalog_id === artifactId).sha256,
        strength,
      }));
    } else settings.loras = [...state.loraSelections].map(([catalogId, strength]) => ({
      catalog_id: catalogId, strength,
    }));
    return settings;
  }

  function applySettings(settings = {}) {
    const resolved = { ...workerSettingDefaults, ...settings };
    if (lokken) {
      Object.entries({...lokkenDefaults, ...resolved.h3_lokken}).forEach(([name, value]) => {
        form.elements[`lokken_${name}`].value = String(value);
      });
    }
    if (erosV1) {
      const o = {...v1Defaults, ...resolved.h3_v1};
      form.elements.v1_mode.value = o.mode;
      form.elements.v1_attention.value = o.attention;
      form.elements.lokken_base_megapixels.value = o.base_megapixels;
      form.elements.lokken_target_megapixels.value = o.target_megapixels;
    }
    // Reusing a saved snapshot without the new field keeps its historical mode.
    if (isH3 && ["eros_beta5", "eros_beta7"].includes(h3ModelVariant)) {
      resolved.h3_image_mode = settings.h3_image_mode || "reference";
      resolved.h3_attention_backend = settings.h3_attention_backend || (erosBeta7 ? "comfy_kitchen" : "default");
      resolved.h3_latent_contrast = settings.h3_latent_contrast ?? 1;
    }
    Object.entries(resolved).forEach(([name, value]) => {
      if (name === "loras" || name === "h3_loras") return;
      if (name === "runpod_authorization") {
        const authorization = root.querySelector("#i2v-runpod-authorization");
        if (authorization) authorization.checked = value === "written_permission";
        return;
      }
      const field = advanced.querySelector(`[name="${CSS.escape(name)}"]`);
      if (!field) return;
      if (field.type === "checkbox") field.checked = Boolean(value);
      else field.value = value == null ? "" : String(value);
    });
    const selections = isH3 ? resolved.h3_loras : resolved.loras;
    setLoraSelections(Array.isArray(selections) ? selections : []);
    syncAspectControls();
    updateDuration();
  }

  function sourceNativeDimensions(sourceWidth, sourceHeight) {
    if (!(sourceWidth > 0 && sourceHeight > 0)) return null;
    if (isH3 && ["eros_beta5", "eros_beta7"].includes(h3ModelVariant)) {
      const scale = Math.min(768 / Math.min(sourceWidth, sourceHeight), 2048 / Math.max(sourceWidth, sourceHeight), Math.sqrt(768 * 1344 / (sourceWidth * sourceHeight)));
      return {width: Math.max(32, Math.floor(sourceWidth * scale / 32) * 32), height: Math.max(32, Math.floor(sourceHeight * scale / 32) * 32)};
    }
    const sourceRatio = sourceWidth / sourceHeight;
    let best = null;
    for (let width = 32; width <= 1024; width += 32) {
      for (let height = 32; height <= 1024; height += 32) {
        const pixels = width * height;
        if (pixels < 520000 || pixels > 830000) continue;
        const error = Math.abs(Math.log((width / height) / sourceRatio));
        if (!best || error < best.error || (error === best.error && pixels > best.pixels)) {
          best = { width, height, pixels, error };
        }
      }
    }
    return best;
  }

  function h3BaseDimensions(width, height) {
    const scale = Math.min(1, 768 / Math.min(width, height), Math.sqrt(768 * 1344 / (width * height)));
    return {
      width: Math.max(32, Math.floor(width * scale / 32) * 32),
      height: Math.max(32, Math.floor(height * scale / 32) * 32),
    };
  }

  function syncAspectControls() {
    if (lokken || erosV1) {
      const automatic = Boolean(form.elements.match_source_aspect.checked);
      form.elements.width.disabled = automatic;
      form.elements.height.disabled = automatic;
      form.elements.match_source_resolution.checked = false;
      form.elements.match_source_resolution.disabled = true;
      const w = automatic ? state.selected?.sourceWidth : Number(form.elements.width.value);
      const h = automatic ? state.selected?.sourceHeight : Number(form.elements.height.value);
      if (erosV1) {
        const preview = form.elements.v1_mode.value === "preview";
        ["h3_refine_steps", "h3_refine_denoise", "h3_refine_scheduler"].forEach(name => {form.elements[name].disabled = preview;});
      }
      if (!(w > 0 && h > 0)) return;
      // Python round/Comfy use ties-to-even, unlike JavaScript Math.round.
      const evenRound = (v) => v % 1 === 0.5 ? 2 * Math.round(v / 2) : Math.round(v);
      const canvas = (width, height, mp) => {
        const th = Math.sqrt(mp * 1024 * 1024 / (width / height));
        return [Math.max(32, evenRound(th * width / height / 32) * 32), Math.max(32, evenRound(th / 32) * 32)];
      };
      const base = canvas(w, h, Number(form.elements.lokken_base_megapixels.value));
      const refine = canvas(...base, Number(form.elements.lokken_target_megapixels.value));
      const scale = erosV1 ? 1 : Number(form.elements.lokken_rtx_scale.value);
      const out = refine.map((v) => Math.max(8, evenRound(Math.trunc(v * scale) / 8) * 8));
      if (automatic) {
        form.elements.width.value = String(w);
        form.elements.height.value = String(h);
      }
      q("[data-resolution-summary]").textContent = erosV1
        ? `Preview ${base.join(" × ")} · ${form.elements.v1_mode.value === "full" ? `refined output ${refine.join(" × ")}` : "no second pass"} · 24 fps.`
        : `Base ${base.join(" × ")} → 3D upscale/refinement ${refine.join(" × ")} → RTX output ${out.join(" × ")} · first-pass audio, 24 fps.`;
      return;
    }
    const modeSummary = q("[data-image-mode-summary]");
    if (modeSummary) modeSummary.textContent = form.elements.h3_image_mode?.value === "first_frame"
      ? "Optional native reference + frame-zero guide. This extension is not an Eros-author recommended recipe; later frames can still change."
      : "Native REF2VA: the author uses the standard Comfy templates and reference prompting. The input is a reference, not a forced first frame.";
    const original = isH3 && Boolean(form.elements.match_source_resolution?.checked);
    if (isH3) {
      form.elements.match_source_aspect.disabled = original;
      if (original) form.elements.match_source_aspect.checked = false;
      const diagnostic = form.elements.h3_save_base_video;
      if (diagnostic) {
        diagnostic.disabled = !original || !h3DiagnosticsEnabled;
        if (diagnostic.disabled) diagnostic.checked = false;
      }
    }
    if (original) {
      form.elements.width.disabled = true;
      form.elements.height.disabled = true;
      const width = state.selected?.sourceWidth;
      const height = state.selected?.sourceHeight;
      const error = sourceResolutionError();
      if (!error && width && height) {
        form.elements.width.value = String(Math.ceil(width / 32) * 32);
        form.elements.height.value = String(Math.ceil(height / 32) * 32);
      }
      const canvasWidth = Number(form.elements.width.value);
      const canvasHeight = Number(form.elements.height.value);
      const base = h3BaseDimensions(canvasWidth, canvasHeight);
      const needsUpscale = base.width !== canvasWidth || base.height !== canvasHeight;
      q("[data-resolution-summary]").textContent = error || (width && height
        ? `Output: ${width} × ${height} · base: ${base.width} × ${base.height}` + (needsUpscale
          ? ` → H3 AI upscale + refinement: ${canvasWidth} × ${canvasHeight}; ${form.elements.h3_refine_steps?.value || 1} steps, CFG ${form.elements.h3_refine_cfg?.value || 1}, denoise ${form.elements.h3_refine_denoise?.value || 0.2}. Only added padding is trimmed; audio is preserved.`
          : ". This source fits the base canvas; no upscaling pass is needed.")
        : "Select an image to match its original output size.");
      return;
    }
    const automatic = form.elements.match_source_aspect.checked;
    form.elements.width.disabled = automatic;
    form.elements.height.disabled = automatic;
    if (isH3) q("[data-resolution-summary]").textContent = automatic
      ? "Standard-size generation preserves the source aspect, not its pixel resolution."
      : "Custom canvas; width and height must be divisible by 32, within the standard 1.03 MP profile.";
    if (!automatic) return;
    const dimensions = sourceNativeDimensions(
      state.selected?.sourceWidth,
      state.selected?.sourceHeight,
    );
    if (!dimensions) return;
    form.elements.width.value = String(dimensions.width);
    form.elements.height.value = String(dimensions.height);
  }

  function sourceResolutionError() {
    if (!isH3 || !form.elements.match_source_resolution?.checked) return "";
    if (!sourceResolutionEnabled) return "Original resolution is waiting for the matching H3 worker update.";
    if (!state.selected) return "";
    const width = state.selected.sourceWidth;
    const height = state.selected.sourceHeight;
    if (!Number.isInteger(width) || !Number.isInteger(height)) return "Reselect the source image to load its original dimensions.";
    if (width < 32 || height < 32 || width > 2048 || height > 2048) return "Original-resolution H3 images must be between 32 and 2048 pixels per side.";
    if (width % 2 || height % 2) return "Exact H.264 output requires an image with even width and height.";
    return "";
  }

  function setLoraSelections(values = []) {
    state.loraSelections.clear();
    values.forEach((selection) => {
      const identity = isH3 ? selection?.artifact_id : selection?.catalog_id;
      if (typeof identity !== "string") return;
      const strength = Number(selection.strength);
      if (Number.isFinite(strength)) state.loraSelections.set(identity, strength);
    });
    if (values.length && state.loraCatalogLoaded && !state.loraProfileEnabled) {
      announce(
        "This saved item contains LoRAs that are unavailable on the current profile. Clear them before queueing or saving.",
        true,
      );
    }
    renderLoraCatalog();
    syncLoraPromptPreview();
  }

  function renderLoraCatalog() {
    loraList.replaceChildren();
    const available = state.loraCatalog.filter((entry) => entry.available);
    const unavailable = [...state.loraSelections.keys()].filter((catalogId) => (
      !available.some((entry) => entry.catalog_id === catalogId)
    ));
    if (unavailable.length) {
      loraList.append(text(
        "p",
        `Saved LoRA selections are unavailable (${unavailable.join(", ")}). Clear them before saving or queueing.`,
        "i2v-lora-warning",
      ));
    }
    if (!available.length) {
      loraList.append(text("p", state.loraProfileEnabled
        ? (isH3 ? "No verified H3 files yet. Upload your file in Manage H3 LoRA files, wait for verification, then refresh here." : "No reviewed LoRAs are installed on this worker profile.")
        : "The current worker remains on the no-LoRA baseline.", "muted"));
      clearLorasButton.disabled = !canManage || state.loraSelections.size === 0;
      return;
    }
    const search = root.querySelector("[data-h3-lora-search]")?.value.trim().toLocaleLowerCase() || "";
    available.filter((entry) => !search || `${entry.display_name} ${entry.trigger_words.join(" ")}`.toLocaleLowerCase().includes(search)).forEach((entry) => {
      const selectedStrength = state.loraSelections.get(entry.catalog_id);
      const enabled = selectedStrength !== undefined;
      const card = document.createElement("article");
      card.className = "i2v-lora-card";
      card.dataset.loraCatalogId = entry.catalog_id;
      card.classList.toggle("selected", enabled);

      const toggleLabel = document.createElement("label");
      toggleLabel.className = "i2v-lora-toggle";
      const toggle = document.createElement("input");
      toggle.type = "checkbox";
      toggle.checked = enabled;
      toggle.disabled = !canManage;
      toggle.setAttribute("aria-label", `Enable ${entry.display_name}`);
      const title = document.createElement("span");
      const promptTerms = entry.trigger_words.length
        ? `Prompt terms: ${entry.trigger_words.join(", ")}`
        : "No trained trigger";
      title.append(
        text("strong", entry.display_name),
        text("small", promptTerms),
      );
      toggleLabel.append(toggle, title);

      const strengthLabel = document.createElement("label");
      strengthLabel.className = "i2v-lora-strength";
      strengthLabel.append(document.createTextNode("Strength"));
      const strength = document.createElement("input");
      strength.type = "number";
      strength.min = String(entry.minimum_strength);
      strength.max = String(entry.maximum_strength);
      strength.step = String(entry.strength_step);
      strength.value = String(selectedStrength ?? entry.recommended_initial_strength);
      strength.disabled = !canManage || !enabled;
      strength.required = enabled;
      strength.setAttribute("aria-label", `${entry.display_name} strength`);
      strengthLabel.append(strength);

      const usage = entry.credit_required ? "Creator credit required." : "Creator credit optional.";
      const commercial = entry.commercial_use?.length
        ? `Source commercial-use metadata: ${entry.commercial_use.join(", ")}.`
        : "Source metadata records no commercial-use option.";
      const derivatives = entry.derivatives_allowed
        ? "Model derivatives permitted by recorded source metadata."
        : "Model derivatives not permitted by recorded source metadata.";
      const attribution = document.createElement("p");
      attribution.className = "i2v-lora-source";
      if (!isH3) {
        attribution.append(document.createTextNode(entry.credit_required
          ? `Credit ${entry.creator_name}. Source: `
          : `Creator ${entry.creator_name}. Source: `));
        const sourceLink = document.createElement("a");
        sourceLink.href = entry.canonical_source_url;
        sourceLink.target = "_blank";
        sourceLink.rel = "noopener noreferrer";
        sourceLink.textContent = "canonical Civitai model";
        attribution.append(sourceLink);
        entry.canonical_version_urls.forEach((versionUrl, index) => {
          attribution.append(document.createTextNode(index === 0 ? " · exact high version: " : " · exact low version: "));
          const versionLink = document.createElement("a");
          versionLink.href = versionUrl;
          versionLink.target = "_blank";
          versionLink.rel = "noopener noreferrer";
          versionLink.textContent = index === 0 ? "high" : "low";
          attribution.append(versionLink);
        });
      }
      const guidance = text("p", isH3
        ? `${friendlyBytes(entry.byte_size)} · Model strength: 1 is the default; follow the file's author guidance. Trigger words are optional and added only by you.`
        : [
        `${entry.strength_guidance}.`,
        `${entry.prompt_behavior}.`,
        entry.usage_notes,
        usage,
        commercial,
        derivatives,
      ].join(" "), "i2v-lora-guidance");
      toggle.addEventListener("change", () => {
        if (
          toggle.checked
          && state.maximumLoraSelections > 0
          && state.loraSelections.size >= state.maximumLoraSelections
        ) {
          toggle.checked = false;
          announce(`Choose at most ${state.maximumLoraSelections} reviewed LoRAs.`, true);
          return;
        }
        if (toggle.checked) state.loraSelections.set(entry.catalog_id, Number(strength.value));
        else state.loraSelections.delete(entry.catalog_id);
        renderLoraCatalog();
        syncLoraPromptPreview();
        scheduleDraftSave();
      });
      strength.addEventListener("input", () => {
        if (strength.validity.valid) {
          state.loraSelections.set(entry.catalog_id, Number(strength.value));
        }
        syncLoraPromptPreview();
        scheduleDraftSave();
      });
      card.append(toggleLabel, strengthLabel, guidance, attribution);
      if (isH3 && entry.trigger_words.length) {
        const addTriggers = text("button", "Add trigger words", "secondary-button");
        addTriggers.type = "button";
        addTriggers.disabled = !canManage || !enabled;
        addTriggers.addEventListener("click", () => {
          entry.trigger_words.forEach((trigger) => {
            form.elements.positive_prompt.value = appendPromptTriggerOnce(form.elements.positive_prompt.value, trigger);
          });
          syncLoraPromptPreview();
          scheduleDraftSave();
        });
        card.append(addTriggers);
      }
      loraList.append(card);
    });
    clearLorasButton.disabled = !canManage || state.loraSelections.size === 0;
  }

  function syncLoraPromptPreview() {
    const selected = state.loraCatalog.filter((entry) => (
      state.loraSelections.has(entry.catalog_id)
    ));
    loraEffective.hidden = selected.length === 0;
    if (!selected.length) { updateSubmitState(); return; }
    if (isH3) {
      loraEffectiveText.textContent = selected.map((entry) => `${entry.display_name}: ${state.loraSelections.get(entry.catalog_id)}`).join(" · ");
      updateSubmitState();
      return;
    }
    const triggers = selected.flatMap((entry) => entry.automatic_trigger_words);
    const manual = selected.filter((entry) => (
      entry.automatic_trigger_words.length === 0 && entry.trigger_words.length > 0
    ));
    const authoredPrompt = form.elements.positive_prompt.value.trim();
    const appended = [];
    const present = [];
    let effectivePrompt = authoredPrompt;
    triggers.forEach((trigger) => {
      if (hasPromptTrigger(effectivePrompt, trigger)) present.push(trigger);
      else appended.push(trigger);
      effectivePrompt = appendPromptTriggerOnce(effectivePrompt, trigger);
    });
    const parts = [`Effective positive prompt: ${effectivePrompt || "(empty)"}`];
    if (appended.length) parts.push(`Worker appends once: ${appended.join(", ")}`);
    if (present.length) parts.push(`Already present: ${present.join(", ")}`);
    manual.forEach((entry) => {
      parts.push(`Choose one for ${entry.display_name}: ${entry.trigger_words.join(" / ")}`);
    });
    selectedManualPromptConflicts().forEach((entry) => {
      parts.push(`Remove conflicting ${entry.display_name} terms: choose exactly one.`);
    });
    selected.filter((entry) => entry.trigger_words.length === 0).forEach((entry) => {
      parts.push(`${entry.display_name}: descriptive prompt only`);
    });
    loraEffectiveText.textContent = parts.join(" · ");
    updateSubmitState();
  }

  function selectedManualPromptConflicts() {
    if (isH3) return [];
    const prompt = form.elements.positive_prompt.value.trim();
    return state.loraCatalog.filter((entry) => (
      state.loraSelections.has(entry.catalog_id)
      && entry.automatic_trigger_words.length === 0
      && entry.trigger_words.filter((trigger) => hasPromptTrigger(prompt, trigger)).length > 1
    ));
  }

  function unavailableLoraSelections() {
    const availableIds = new Set(
      state.loraCatalog.filter((entry) => entry.available).map((entry) => entry.catalog_id),
    );
    return [...state.loraSelections.keys()].filter((catalogId) => !availableIds.has(catalogId));
  }

  function loraWriteBlocked() {
    return (state.loraProfileEnabled && (!state.loraCatalogLoaded || state.loraCatalogError))
      || unavailableLoraSelections().length > 0;
  }

  function loraBlockMessage() {
    if (isH3) {
      if (state.loraCatalogError) return "Could not refresh your H3 library. Retry Refresh library before queueing or saving.";
      if (!state.loraCatalogLoaded) return "Loading your H3 library…";
      return "A saved H3 LoRA is unavailable. Refresh the library or clear the selection before queueing.";
    }
    if (state.loraCatalogError) return "The reviewed LoRA catalog could not be verified; queue and preset writes are blocked.";
    if (!state.loraCatalogLoaded) return "Waiting for the reviewed LoRA catalog before queueing or saving.";
    return "Saved LoRA selections are unavailable. Clear them before queueing or saving.";
  }

  function promptTriggerPattern(trigger, global = false) {
    const escaped = trigger.replace(/[.*+?^${}()|[\]\\]/gu, "\\$&");
    return new RegExp(`(?<!\\w)${escaped}(?!\\w)`, global ? "giu" : "iu");
  }

  function hasPromptTrigger(prompt, trigger) {
    return promptTriggerPattern(trigger).test(prompt);
  }

  function appendPromptTriggerOnce(prompt, trigger) {
    const matches = [...prompt.matchAll(promptTriggerPattern(trigger, true))];
    if (!matches.length) return prompt ? `${prompt}, ${trigger}` : trigger;
    if (matches.length === 1) return prompt;
    const firstEnd = (matches[0].index || 0) + matches[0][0].length;
    const pieces = [prompt.slice(0, firstEnd)];
    let cursor = firstEnd;
    matches.slice(1).forEach((match) => {
      pieces.push(prompt.slice(cursor, match.index));
      cursor = (match.index || 0) + match[0].length;
    });
    pieces.push(prompt.slice(cursor));
    return pieces.join("");
  }

  async function loadLoraCatalog() {
    try {
      const catalog = await api(isH3 ? "/h3-loras" : "/loras");
      state.loraProfileEnabled = catalog.profile_enabled;
      state.maximumLoraSelections = Number(catalog.maximum_selections) || 0;
      state.loraCatalog = Array.isArray(catalog.loras) ? catalog.loras : [];
      state.loraCatalogLoaded = true;
      state.loraCatalogError = false;
      loraStatus.textContent = catalog.message;
      renderLoraCatalog();
      syncLoraPromptPreview();
      if (!state.loraProfileEnabled && state.loraSelections.size) {
        announce(
          "Saved reviewed LoRA settings cannot be reused on the current profile. Clear them before queueing or saving.",
          true,
        );
      }
    } catch (error) {
      state.loraCatalogLoaded = false;
      state.loraCatalogError = true;
      loraStatus.textContent = "The LoRA library could not be verified. No settings will be silently removed.";
      renderLoraCatalog();
      updateSubmitState();
      throw error;
    }
  }

  function updateDuration() {
    if (isH3) {
      q("[data-duration]").textContent = `${(Number(form.elements.frame_count.value) / 24).toFixed(2)} seconds at 24 fps`;
      return;
    }
    const frames = Number(form.elements.frame_count.value) || 0;
    const fps = Number(form.elements.fps.value) || 0;
    const loopToggle = form.elements.loop;
    const stableExpression = form.elements.face_fidelity.value === "stable_expression";
    if (stableExpression) loopToggle.checked = false;
    loopToggle.disabled = stableExpression;
    const loopEnabled = loopToggle.checked;
    const loopField = form.elements.loop_count;
    const cycleFrames = Math.max(1, (frames * 2) - 2);
    const allowedCycles = Math.min(
      maxLoopCycles,
      Math.floor((maxLoopDurationSeconds * fps) / cycleFrames),
    );
    loopField.disabled = !loopEnabled;
    loopField.max = String(Math.max(1, allowedCycles));
    if (allowedCycles > 0) {
      loopField.setCustomValidity("");
      if (Number(loopField.value) > allowedCycles) loopField.value = String(allowedCycles);
    } else if (loopEnabled) {
      loopField.setCustomValidity("One ping-pong cycle exceeds the 25-second limit.");
    } else {
      loopField.setCustomValidity("");
    }
    const loopCount = Math.max(1, Number(loopField.value) || 1);
    const outputFrames = form.elements.loop.checked
      ? cycleFrames * loopCount
      : frames;
    q("[data-duration]").textContent = `${(outputFrames / Math.max(1, fps)).toFixed(2)} seconds`;
  }

  function draftPayload() {
    return {
      positive_prompt: form.elements.positive_prompt.value,
      negative_prompt: form.elements.negative_prompt.value,
      batch_count: form.elements.batch_count.value,
      settings: collectSettings(),
    };
  }

  function scheduleDraftSave() {
    clearTimeout(saveTimer);
    draftState.textContent = "Saving draft…";
    saveTimer = setTimeout(() => {
      try { localStorage.setItem(draftKey, JSON.stringify(draftPayload())); draftState.textContent = "Draft saved locally"; }
      catch (_) { draftState.textContent = "Draft could not be saved"; }
    }, 300);
    updateSubmitState();
  }

  function restoreDraft() {
    try {
      const current = localStorage.getItem(draftKey);
      const migrating = !current && isH3 && h3AdvancedSamplingEnabled;
      const draft = JSON.parse(current || (migrating ? localStorage.getItem(legacyDraftKey) : null) || "null");
      if (!draft) return;
      form.elements.positive_prompt.value = draft.positive_prompt || "";
      form.elements.negative_prompt.value = draft.negative_prompt || "";
      form.elements.batch_count.value = draft.batch_count || "1";
      const modelChanged = isH3 && (draft.settings?.h3_model_variant || "turbo_v2") !== h3ModelVariant;
      const cleanEros = modelChanged && ["eros_beta5", "eros_beta7", "eros_v1"].includes(h3ModelVariant);
      applySettings(cleanEros ? { ...workerSettingDefaults, h3_model_variant: h3ModelVariant }
        : modelChanged ? { ...draft.settings, ...h3SamplingDefaults, h3_model_variant: h3ModelVariant,
          ...(lokken ? {match_source_resolution: false, h3_save_base_video: false, h3_refine_sampler: null} : {}),
        } : (draft.settings || {}));
      if (modelChanged) draftState.textContent = cleanEros
        ? "Eros defaults loaded. Prompts preserved; select LoRAs explicitly for this model. The old model draft remains saved."
        : "New checkpoint: creator sampling defaults loaded. Your prompts and LoRAs were preserved; the old draft remains saved.";
    } catch (_) { localStorage.removeItem(draftKey); }
  }

  async function loadPresets() {
    state.presets = (await api("/presets")).filter((item) => (item.settings.profile || "wan22") === videoProfile
      && (!isH3 || (item.settings.h3_model_variant || "turbo_v2") === h3ModelVariant));
    const selected = presetSelect.value;
    presetSelect.replaceChildren(new Option("Custom settings", ""));
    state.presets.forEach((item) => presetSelect.add(new Option(item.name, item.preset_id)));
    if (state.presets.some((item) => item.preset_id === selected)) presetSelect.value = selected;
    updatePresetButtons();
  }

  function updatePresetButtons() {
    const selected = Boolean(presetSelect.value);
    q("[data-preset-update]").disabled = !canManage || !selected || loraWriteBlocked();
    q("[data-preset-delete]").disabled = !canManage || !selected;
  }

  function applyPreset(preset) {
    form.elements.positive_prompt.value = preset.positive_prompt;
    form.elements.negative_prompt.value = preset.negative_prompt;
    applySettings(preset.settings);
    scheduleDraftSave();
  }

  async function createPreset(name, description) {
    const preset = await api("/presets", { method: "POST", body: JSON.stringify({
      name, description,
      positive_prompt: form.elements.positive_prompt.value,
      negative_prompt: form.elements.negative_prompt.value,
      settings: collectSettings(),
    }) });
    await loadPresets();
    presetSelect.value = preset.preset_id;
    updatePresetButtons();
    announce(`Preset “${preset.name}” saved.`);
  }

  async function resolveInput() {
    if (!state.selected) throw new Error("Select a source image first");
    if (state.selected.inputId) return state.selected.inputId;
    const input = await api("/inputs/from-asset", {
      method: "POST", body: JSON.stringify({ asset_id: state.selected.assetId }),
    });
    state.selected.inputId = input.input_id;
    return input.input_id;
  }

  async function enqueue(event) {
    event.preventDefault();
    if (!form.reportValidity()) return;
    enqueueButton.disabled = true;
    enqueueButton.textContent = "Adding to queue…";
    try {
      const inputId = await resolveInput();
      const result = await api("/jobs", { method: "POST", body: JSON.stringify({
        input_id: inputId,
        preset_id: presetSelect.value || null,
        positive_prompt: form.elements.positive_prompt.value,
        negative_prompt: form.elements.negative_prompt.value,
        settings: collectSettings(),
        batch_count: Number(form.elements.batch_count.value),
      }) });
      announce(`${result.jobs.length} ${result.jobs.length === 1 ? "generation" : "generations"} added to the queue.`);
      await Promise.all([loadQueue(), loadWorker()]);
    } catch (error) { announce(error.message, true); }
    finally { enqueueButton.textContent = "Queue generation"; updateSubmitState(); }
  }

  function jobStatusLabel(value) {
    return value === "claimed" ? "Waiting for worker" : value.replaceAll("_", " ");
  }

  function statusChip(value) {
    const chip = text("span", jobStatusLabel(value), `status ${value}`);
    if (value === "claimed") chip.title = "Reserved for dispatch; video processing has not started yet.";
    return chip;
  }

  function queueAction(label, action, disabled = false) {
    const button = document.createElement("button");
    button.type = "button"; button.textContent = label; button.disabled = disabled || !canManage;
    button.addEventListener("click", action);
    return button;
  }

  async function jobAction(path, confirmation) {
    if (confirmation && !window.confirm(confirmation)) return;
    try { await api(path, { method: "POST" }); await Promise.all([loadQueue(), loadWorker(), loadOutputs()]); }
    catch (error) { announce(error.message, true); }
  }

  async function moveJob(job, direction) {
    const queued = state.jobs.filter((item) => item.state === "queued");
    const index = queued.findIndex((item) => item.job_id === job.job_id);
    const neighbor = queued[index + direction];
    if (!neighbor) return;
    const payload = direction < 0
      ? { job_id: job.job_id, before_job_id: neighbor.job_id }
      : { job_id: job.job_id, after_job_id: neighbor.job_id };
    try { await api("/queue", { method: "PATCH", body: JSON.stringify(payload) }); await loadQueue(); }
    catch (error) { announce(error.message, true); }
  }

  function renderQueue() {
    queue.replaceChildren();
    if (!state.jobs.length) { queue.append(text("li", "The queue is empty. Add a generation when you’re ready.", "i2v-empty")); return; }
    const queued = state.jobs.filter((item) => item.state === "queued");
    state.jobs.forEach((job) => {
      const item = document.createElement("li"); item.className = "i2v-job"; item.dataset.jobId = job.job_id;
      const head = document.createElement("div"); head.className = "i2v-job-head";
      const position = job.queue_position == null ? jobStatusLabel(job.state) : `Queue #${job.queue_position}`;
      head.append(text("strong", position), statusChip(job.state));
      const prompt = text("p", job.positive_prompt || "No positive prompt");
      const meta = text("div", `${String(job.job_id).slice(0, 8)} · ${friendlyDate(job.created_at)}`, "i2v-job-meta");
      const actions = document.createElement("div"); actions.className = "i2v-job-actions";
      if (job.state === "queued") {
        const index = queued.findIndex((candidate) => candidate.job_id === job.job_id);
        actions.append(
          queueAction("↑", () => moveJob(job, -1), index === 0),
          queueAction("↓", () => moveJob(job, 1), index === queued.length - 1),
        );
      }
      if (["queued", "claimed", "running"].includes(job.state)) {
        actions.append(queueAction("Cancel", () => jobAction(`/jobs/${job.job_id}:cancel`, "Cancel this generation?")));
      }
      if (["failed", "cancelled"].includes(job.state)) actions.append(queueAction("Retry", () => jobAction(`/jobs/${job.job_id}:retry`)));
      const reuse = queueAction("Use settings", () => {
        form.elements.positive_prompt.value = job.positive_prompt;
        form.elements.negative_prompt.value = job.negative_prompt;
        applySettings(job.settings_snapshot || {});
        form.scrollIntoView({ behavior: "smooth", block: "start" });
        scheduleDraftSave();
      });
      actions.append(reuse);
      item.append(head, prompt, meta, actions); queue.append(item);
    });
  }

  async function loadQueue() { state.jobs = await api("/jobs"); renderQueue(); }

  async function loadWorker() {
    try {
      const worker = await api("/worker");
      const deployment = worker.deployment;
      const workerState = worker.status_available ? deployment?.state || "unknown" : "unknown";
      q("[data-worker-state]").textContent = worker.cost_guard_reason ? "Paused by cost guard" : !worker.configured ? "Disabled" : worker.status_available ? workerState.replaceAll("_", " ") : "Awaiting fresh status";
      q("[data-worker-message]").textContent = worker.message;
      q("[data-worker-dot]").className = `i2v-worker-dot ${workerState}`;
      q("[data-worker-cost]").textContent = `${worker.private_model_delivery ? "Private delivery configured" : "Private delivery not configured"} · Idle shutdown: ${worker.idle_timeout_seconds == null ? "not configured" : `${Math.round(worker.idle_timeout_seconds / 60)} min`}. Salad GPU time is billed separately from delivery.`;
      const resume = q("[data-worker-resume]");
      resume.hidden = !worker.can_resume || !canManage;
      resume.onclick = async () => {
        if (!window.confirm("Resume the video queue? This may start a paid Salad GPU. Only continue after resolving the timeout cause.")) return;
        resume.disabled = true;
        try {
          await api("/worker:resume", { method: "POST", body: JSON.stringify({
            deployment_id: deployment.deployment_id, expected_guard_at: deployment.metadata.cost_guard_at,
          }) });
          await loadWorker();
        } catch (error) { announce(error.message, true); }
        finally { resume.disabled = false; }
      };
      const facts = q("[data-worker-facts]"); facts.hidden = !deployment;
      if (deployment) {
        q("[data-worker-machine]").textContent = deployment.provider_instance_id || "Provider has not assigned one";
        q("[data-worker-heartbeat]").textContent = friendlyDate(deployment.last_heartbeat_at);
        q("[data-worker-job]").textContent = deployment.current_job_id ? String(deployment.current_job_id).slice(0, 8) : "None";
      }
    } catch (error) {
      q("[data-worker-resume]").hidden = true;
      q("[data-worker-state]").textContent = "Status unavailable";
      q("[data-worker-message]").textContent = error.message;
      q("[data-worker-dot]").className = "i2v-worker-dot unknown";
    }
  }

  async function loadOutputs() {
    const items = await api("/outputs/recent?limit=24");
    videoGrid.replaceChildren();
    if (!items.length) { videoGrid.append(text("p", "No completed videos yet. Successful generations will appear here.", "muted")); return; }
    items.forEach((item) => {
      const output = item.output;
      let playbackUrl = item.playback_url;
      let downloadSuffix = "";
      const card = document.createElement("article"); card.className = "i2v-video-card";
      const video = document.createElement("video");
      video.src = item.playback_url; video.controls = true; video.preload = "none"; video.playsInline = true;
      const body = document.createElement("div"); body.className = "i2v-video-body";
      const heading = document.createElement("div");
      heading.append(text("strong", `Video ${String(output.output_id).slice(0, 8)}`), statusChip("succeeded"));
      const facts = text("p", `${output.width} × ${output.height} · ${output.frame_count} frames · ${output.fps} fps · ${(output.duration_ms / 1000).toFixed(2)}s`);
      const actions = document.createElement("div"); actions.className = "i2v-video-actions";
      const download = document.createElement("button"); download.className = "secondary-button"; download.type = "button"; download.textContent = "Download";
      download.addEventListener("click", async () => {
        const selectedUrl = playbackUrl;
        const selectedSuffix = downloadSuffix;
        download.disabled = true;
        download.textContent = "Downloading…";
        let url;
        try {
          // Fetch the playback grant through the private delivery route. Naming
          // the local Blob avoids an attachment query that bypasses CloudFront.
          const response = await fetch(selectedUrl, { credentials: "same-origin" });
          if (!response.ok) throw new Error(`Video download failed (${response.status})`);
          url = URL.createObjectURL(await response.blob());
          const link = document.createElement("a");
          link.href = url; link.download = `video-${output.output_id}${selectedSuffix}.mp4`;
          document.body.append(link); link.click(); link.remove();
        } catch (error) { announce(error.message, true); }
        finally {
          if (url) setTimeout(() => URL.revokeObjectURL(url), 60000);
          download.disabled = false; download.textContent = "Download";
        }
      });
      const reuse = document.createElement("button"); reuse.className = "secondary-button"; reuse.type = "button"; reuse.textContent = "Use settings";
      reuse.addEventListener("click", () => {
        const job = state.jobs.find((candidate) => candidate.job_id === output.job_id);
        if (!job) { announce("The source job is outside the current history.", true); return; }
        if ((job.settings_snapshot?.profile || "wan22") !== videoProfile
          || (isH3 && (job.settings_snapshot?.h3_model_variant || "turbo_v2") !== h3ModelVariant)) {
          announce("This video used a different model. Its settings cannot be applied here.", true); return;
        }
        form.elements.positive_prompt.value = job.positive_prompt;
        form.elements.negative_prompt.value = job.negative_prompt;
        applySettings(job.settings_snapshot || {}); scheduleDraftSave(); form.scrollIntoView({ behavior: "smooth" });
      });
      actions.append(download, reuse); body.append(heading, facts, actions); card.append(video, body); videoGrid.append(card);
      if (item.base_video) {
        const chooser = document.createElement("div"); chooser.className = "i2v-video-actions";
        const finalButton = text("button", "Final video", "secondary-button"); finalButton.type = "button";
        const baseButton = text("button", "Before upscale", "secondary-button"); baseButton.type = "button";
        function choose(base) {
          video.pause();
          playbackUrl = base ? item.base_video.playback_url : item.playback_url;
          downloadSuffix = base ? "-before-upscale" : "";
          video.src = playbackUrl;
          const size = base ? item.base_video : output;
          facts.textContent = `${base ? "Before upscale" : "Final"}: ${size.width} × ${size.height} · ${output.frame_count} frames · ${output.fps} fps · Seed ${output.metadata?.seed ?? "unknown"}`;
          finalButton.setAttribute("aria-pressed", String(!base));
          baseButton.setAttribute("aria-pressed", String(base));
        }
        finalButton.addEventListener("click", () => choose(false));
        baseButton.addEventListener("click", () => choose(true));
        chooser.append(finalButton, baseButton); body.insertBefore(chooser, actions);
        body.append(text("p", "Same generation and LoRAs. The base clip is smaller; compare distortion and detail, not pixel dimensions alone.", "muted"));
        choose(false);
      }
    });
  }

  root.querySelectorAll("[data-source-tab]").forEach((button) => button.addEventListener("click", () => activateSourceTab(button.dataset.sourceTab)));
  q("[data-refresh-library]").addEventListener("click", () => {
    state.sourceLimit = sourcePageSize;
    loadSources().catch((error) => announce(error.message, true));
  });
  q("[data-load-more-sources]").addEventListener("click", () => {
    state.sourceLimit = Math.min(200, state.sourceLimit + sourcePageSize);
    loadSources({ append: true }).catch((error) => announce(error.message, true));
  });
  assetIdForm.addEventListener("submit", selectAssetById);
  assetIdInput.addEventListener("input", () => {
    assetIdInput.setCustomValidity("");
    setAssetIdStatus("Paste an exact generated-image asset UUID.");
  });
  q("[data-clear-source]").addEventListener("click", () => setSelected(null));
  q("[data-upload-file]").addEventListener("change", (event) => uploadImage(event.target.files[0]));
  const dropzone = q("[data-upload-dropzone]");
  ["dragenter", "dragover"].forEach((name) => dropzone.addEventListener(name, (event) => { event.preventDefault(); dropzone.classList.add("dragging"); }));
  ["dragleave", "drop"].forEach((name) => dropzone.addEventListener(name, (event) => { event.preventDefault(); dropzone.classList.remove("dragging"); }));
  dropzone.addEventListener("drop", (event) => uploadImage(event.dataTransfer.files[0]));
  form.addEventListener("submit", enqueue);
  q("[data-h3-defaults]")?.addEventListener("click", () => {
    applySettings({ ...collectSettings(), ...h3SamplingDefaults });
    scheduleDraftSave();
    announce(lokken
      ? "Lokken recipe defaults restored, including MP targets and post-processing. Prompts, LoRAs, seed, duration and chosen aspect are unchanged."
      : "Creator sampling defaults restored; prompts, LoRAs, seed and dimensions unchanged.");
  });
  q("[data-h3-contrast-reset]")?.addEventListener("click", () => {
    form.elements.h3_latent_contrast.value = "1";
    scheduleDraftSave();
    announce("Contrast reset to 1.0 (unchanged output). Other settings are preserved.");
  });
  q("[data-eros-style-preset]")?.addEventListener("click", () => {
    const prompt = form.elements.positive_prompt;
    try {
      const formatted = window.buildErosReferencePrompt(prompt.value, form.elements.h3_image_mode?.value === "first_frame");
      if (formatted.length > prompt.maxLength) throw new Error("The formatted prompt would exceed the prompt limit; your original text was kept.");
      prompt.value = formatted;
    } catch (error) {
      announce(error.message, true);
      return;
    }
    syncLoraPromptPreview();
    scheduleDraftSave();
    prompt.focus();
    announce("Editable REF2VA scaffold added. Review subjects, motion, sound and music before queueing. No settings or LoRAs changed.");
  });
  form.addEventListener("input", (event) => {
    if (event.target.name === "match_source_resolution" && !event.target.checked) {
      form.elements.match_source_aspect.checked = true;
    }
    if (["match_source_aspect", "match_source_resolution", "h3_image_mode", "h3_refine_steps", "h3_refine_cfg", "h3_refine_denoise"].includes(event.target.name)
      || ((lokken || erosV1) && ["width", "height", "lokken_base_megapixels", "lokken_target_megapixels", "lokken_rtx_scale", "v1_mode"].includes(event.target.name))) syncAspectControls();
    if (["frame_count", "fps", "loop", "loop_count", "face_fidelity"].includes(event.target.name)) updateDuration();
    if (event.target.name === "positive_prompt") syncLoraPromptPreview();
    scheduleDraftSave();
  });
  form.addEventListener("change", scheduleDraftSave);
  clearLorasButton.addEventListener("click", () => {
    state.loraSelections.clear();
    renderLoraCatalog();
    syncLoraPromptPreview();
    scheduleDraftSave();
  });
  q("[data-h3-lora-search]")?.addEventListener("input", renderLoraCatalog);
  q("[data-refresh-loras]")?.addEventListener("click", () => {
    loadLoraCatalog().catch((error) => announce(error.message, true));
  });
  q("[data-refresh-queue]").addEventListener("click", () => loadQueue().catch((error) => announce(error.message, true)));
  q("[data-refresh-outputs]").addEventListener("click", () => loadOutputs().catch((error) => announce(error.message, true)));

  presetSelect.addEventListener("change", () => {
    const preset = state.presets.find((item) => item.preset_id === presetSelect.value);
    if (preset) applyPreset(preset); updatePresetButtons();
  });
  q("[data-preset-save]").addEventListener("click", () => {
    presetName.disabled = false;
    presetDialog.showModal();
    presetName.focus();
  });
  presetDialog.addEventListener("close", () => {
    presetDialogForm.reset();
    presetName.disabled = true;
  });
  q("[data-preset-update]").addEventListener("click", async () => {
    const preset = state.presets.find((item) => item.preset_id === presetSelect.value); if (!preset) return;
    try {
      await api(`/presets/${preset.preset_id}`, { method: "PUT", body: JSON.stringify({
        name: preset.name, description: preset.description,
        positive_prompt: form.elements.positive_prompt.value,
        negative_prompt: form.elements.negative_prompt.value,
        settings: collectSettings(), expected_lock_version: preset.lock_version,
      }) });
      await loadPresets(); announce(`Preset “${preset.name}” updated.`);
    } catch (error) { announce(error.message, true); }
  });
  q("[data-preset-delete]").addEventListener("click", async () => {
    const preset = state.presets.find((item) => item.preset_id === presetSelect.value); if (!preset || !window.confirm(`Delete “${preset.name}”?`)) return;
    try { await api(`/presets/${preset.preset_id}`, { method: "DELETE" }); presetSelect.value = ""; await loadPresets(); announce("Preset deleted."); }
    catch (error) { announce(error.message, true); }
  });
  presetDialogForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (event.submitter?.value === "cancel") { presetDialog.close(); return; }
    const data = new FormData(event.currentTarget);
    try { await createPreset(String(data.get("name") || ""), String(data.get("description") || "")); presetDialog.close(); }
    catch (error) { announce(error.message, true); }
  });

  if (!canManage) {
    assetIdInput.disabled = true;
    assetIdButton.disabled = true;
    form.querySelectorAll("input, textarea, select, button").forEach((element) => { element.disabled = true; });
    announce("Your account can view image-to-video activity but cannot change the queue.");
  }
  if (isH3 && ["eros_beta5", "eros_beta7"].includes(h3ModelVariant) && form.elements.h3_image_mode) {
    form.elements.h3_image_mode.value = (erosBeta7 || erosAuthorRecipe) ? "reference" : (h3FirstFrameEnabled ? "first_frame" : "reference");
  }
  restoreDraft(); syncAspectControls(); updateDuration(); updateSubmitState();
  Promise.allSettled([
    loadSources(),
    loadLoraCatalog(),
    loadPresets(),
    loadQueue(),
    loadWorker(),
    loadOutputs(),
  ]).then((results) => {
    const failed = results.find((result) => result.status === "rejected");
    if (failed) announce(failed.reason.message, true);
  });
  window.setInterval(() => { loadQueue().catch(() => {}); loadWorker().catch(() => {}); }, 15000);
})();
