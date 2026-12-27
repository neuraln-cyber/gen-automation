(() => {
  "use strict";

  const integerValue = (value, fallback = 0) => {
    const parsed = Number.parseInt(String(value), 10);
    return Number.isFinite(parsed) ? parsed : fallback;
  };

  const slugify = (value) => value
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 80)
    .replace(/-+$/g, "");

  const automaticExperimentSlug = (title, submissionId) => {
    const base = slugify(title).slice(0, 70).replace(/-+$/g, "") || "experiment";
    const suffix = String(submissionId || "").toLowerCase().replace(/[^0-9a-f]/g, "").slice(0, 8);
    return suffix ? `${base}-${suffix}` : base;
  };

  const optionalText = (value) => value.trim() === "" ? null : value;

  const AUTOMATION_PRESET_STORAGE_KEY = "gen-automation:generation-presets:v1";
  const AUTOMATION_DRAFT_STORAGE_KEY = "gen-automation:automation-draft:v1";
  const AUTOMATION_DRAFT_SUBMISSION_KEY = "gen-automation:automation-draft-submission:v1";
  const PENDING_IMAGE_PROFILE_KEY = "gen-automation:reuse-image-settings:v1";
  const SAME_PAGE_SCROLL_STORAGE_KEY = "gen-automation:same-page-scroll:v1";
  const X_WATERMARK_ASSET_STORAGE_KEY = "gen-automation:x-watermark-asset:v1";
  const REVIEW_COMPLETION_TIMEOUT_MS = 25000;
  const REVIEW_DECISION_REQUEST_TIMEOUT_MS = 10000;
  const REVIEW_DECISION_RETRY_DELAYS_MS = Object.freeze([400, 900, 1800, 3500, 5000]);
  const REVIEW_ACTION_FORM_SELECTOR = [
    "form[data-review-decision-form]",
    "form[data-bulk-action-form]",
    "form[data-x-selection-form]",
    "form[data-anatomy-feedback-form]",
    "form[data-review-cancel-form]",
  ].join(",");
  const scopedStorageKey = (key) => {
    const scope = document.body?.dataset.automationStorageScope?.trim() || "unknown-user";
    return `${key}:${scope}`;
  };
  const scopedAutomationDraftKey = (key) => {
    const scopeRoot = document.querySelector("[data-automation-draft-scope]");
    const draftScope = scopeRoot?.dataset.automationDraftScope?.trim() || "automation";
    if (draftScope === "automation") return scopedStorageKey(key);
    return scopedStorageKey(`${key}:${draftScope}`);
  };

  const persistSamePageScroll = () => {
    try {
      window.sessionStorage.setItem(SAME_PAGE_SCROLL_STORAGE_KEY, JSON.stringify({
        path: `${window.location.pathname}${window.location.search}`,
        x: Math.max(0, Math.round(window.scrollX)),
        y: Math.max(0, Math.round(window.scrollY)),
        saved_at: Date.now(),
      }));
    } catch (_error) {
      // Storage can be unavailable without blocking the server-rendered fallback.
    }
  };

  function initializeSamePageScrollPreservation() {
    try {
      const raw = window.sessionStorage.getItem(SAME_PAGE_SCROLL_STORAGE_KEY);
      if (raw) {
        window.sessionStorage.removeItem(SAME_PAGE_SCROLL_STORAGE_KEY);
        const saved = JSON.parse(raw);
        const currentPath = `${window.location.pathname}${window.location.search}`;
        if (
          saved
          && saved.path === currentPath
          && Number.isFinite(saved.x)
          && Number.isFinite(saved.y)
          && Date.now() - integerValue(saved.saved_at, 0) < 300000
        ) {
          window.requestAnimationFrame(() => window.scrollTo(saved.x, saved.y));
        }
      }
    } catch (_error) {
      try {
        window.sessionStorage.removeItem(SAME_PAGE_SCROLL_STORAGE_KEY);
      } catch (_storageError) {
        // No-op: scroll restoration remains a progressive enhancement.
      }
    }

    document.addEventListener("submit", (event) => {
      const form = event.target;
      if (!(form instanceof HTMLFormElement)) return;
      if (form.matches(REVIEW_ACTION_FORM_SELECTOR)) return;
      if ((form.method || "get").toLowerCase() !== "post") return;
      persistSamePageScroll();
    }, { capture: true });
  }
  const AUTOMATION_PRESET_FIELDS = Object.freeze([
    "style_prefix", "scene_direction", "style_asset_id", "style_strength",
    "composition_mode",
    "character_a_prompt",
    "character_b_prompt",
    "character_a_pose_prompt",
    "character_b_pose_prompt",
    "character_c_prompt",
    "character_c_pose_prompt",
    "duo_contract_version",
    "composition_preset_id",
    "character_a_negative_prompt",
    "character_b_negative_prompt",
    "character_c_negative_prompt",
    "duo_isolation_mode",
    "duo_quality_mode",
    "interaction_prompt",
    "camera_prompt",
    "checkpoint_id",
    "workflow_id",
    "prompt",
    "negative_prompt",
    "detailer_prompt",
    "detailer_negative_prompt",
    "prompt_variables",
    "width",
    "height",
    "cfg",
    "steps",
    "sampler",
    "scheduler",
    "clip_skip",
    "outputs_per_job",
    "hires_scale",
    "hires_denoise",
    "hires_upscale_method",
    "detailer_guide_size",
    "detailer_max_size",
    "detailer_denoise",
    "detailer_steps",
    "detailer_bbox_threshold",
    "detailer_bbox_dilation",
    "detailer_bbox_crop_factor",
    "detailer_feather",
  ]);

  const namedControl = (form, name) => form.querySelector(`[name="${name}"]`);

  const insertPromptToken = (target, token) => {
    if (!(target instanceof HTMLInputElement) && !(target instanceof HTMLTextAreaElement)) return;
    if (!token) return;
    const start = target.selectionStart ?? target.value.length;
    const end = target.selectionEnd ?? start;
    const prefix = start > 0 && !/[\s,]$/.test(target.value.slice(0, start)) ? ", " : "";
    const suffix = end < target.value.length && !/^[\s,]/.test(target.value.slice(end))
      ? ", "
      : "";
    target.setRangeText(`${prefix}${token}${suffix}`, start, end, "end");
    target.focus();
    target.dispatchEvent(new Event("input", { bubbles: true }));
  };

  const promptVariableEntries = (raw) => {
    const parsed = JSON.parse(raw || "{}");
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("Variables must be a name/value object.");
    }
    const entries = Object.entries(parsed);
    if (entries.length > 50 || entries.some(([, value]) => typeof value !== "string")) {
      throw new Error("Use at most 50 variables with text values.");
    }
    return entries;
  };

  const validatePromptVariableRows = (entries) => {
    const seen = new Set();
    let total = 0;
    return entries.map(([rawName, value]) => {
      const name = rawName.trim();
      if (!name && !value) return { name, value, ignored: true, nameError: "", valueError: "" };
      let nameError = "";
      if (!/^[A-Za-z][A-Za-z0-9_ -]{0,63}$/.test(name)) {
        nameError = "Start with a letter; use up to 64 letters, numbers, spaces, underscores, or hyphens.";
      } else if (seen.has(name)) {
        nameError = `The variable ${name} is already defined.`;
      }
      seen.add(name);
      total += value.length;
      const valueError = value.length > 20_000
        ? "Keep each variable value within 20,000 characters."
        : total > 100_000 ? "Keep all variable values within 100,000 characters in total." : "";
      return { name, value, ignored: false, nameError, valueError };
    });
  };

  function initializePromptVariables() {
    const form = document.querySelector("[data-automation-form]");
    const manager = form?.querySelector("[data-prompt-variables]");
    const data = manager?.querySelector("[data-prompt-variables-data]");
    const list = manager?.querySelector("[data-prompt-variable-list]");
    const template = manager?.querySelector("[data-prompt-variable-template]");
    const add = manager?.querySelector("[data-prompt-variable-add]");
    const empty = manager?.querySelector("[data-prompt-variables-empty]");
    const status = manager?.querySelector("[data-prompt-variables-status]");
    const reset = manager?.querySelector("[data-prompt-variables-reset]");
    if (!(form instanceof HTMLFormElement) || !(data instanceof HTMLTextAreaElement)
        || !(list instanceof HTMLElement) || !(template instanceof HTMLTemplateElement)
        || !(add instanceof HTMLButtonElement)) return;

    let lastPrompt = null;
    let parseError = "";
    const rows = () => Array.from(list.querySelectorAll("[data-prompt-variable-row]"));
    const showStatus = (text, invalid = false) => {
      if (!status) return;
      status.textContent = text;
      status.classList.toggle("warning", invalid);
    };
    const sync = () => {
      if (parseError) return false;
      const currentRows = rows();
      const validated = validatePromptVariableRows(currentRows.map((row) => [
        row.querySelector("[data-prompt-variable-name]").value,
        row.querySelector("[data-prompt-variable-value]").value,
      ]));
      let firstError = "";
      validated.forEach((entry, index) => {
        const row = currentRows[index];
        const name = row.querySelector("[data-prompt-variable-name]");
        const value = row.querySelector("[data-prompt-variable-value]");
        const insert = row.querySelector("[data-prompt-variable-insert]");
        name.setCustomValidity(entry.nameError);
        value.setCustomValidity(entry.valueError);
        name.setAttribute("aria-invalid", String(Boolean(entry.nameError)));
        value.setAttribute("aria-invalid", String(Boolean(entry.valueError)));
        insert.textContent = entry.name ? `Insert *${entry.name}*` : "Insert token";
        insert.disabled = entry.ignored || Boolean(entry.nameError);
        firstError ||= entry.nameError || entry.valueError;
      });
      add.disabled = currentRows.length >= 50;
      if (empty) empty.hidden = currentRows.length > 0;
      if (!firstError) {
        data.value = JSON.stringify(Object.fromEntries(validated
          .filter((entry) => !entry.ignored).map(({ name, value }) => [name, value])));
      }
      manager.dataset.promptVariablesInvalid = String(Boolean(firstError));
      showStatus(firstError || (currentRows.length ? "Insert adds the token to your last focused prompt. You can also type it directly." : ""), Boolean(firstError));
      return !firstError;
    };
    const appendRow = (name = "", value = "") => {
      const fragment = template.content.cloneNode(true);
      fragment.querySelector("[data-prompt-variable-name]").value = name;
      fragment.querySelector("[data-prompt-variable-value]").value = value;
      list.append(fragment);
    };
    const restore = () => {
      list.replaceChildren();
      parseError = "";
      try {
        promptVariableEntries(data.value).forEach(([name, value]) => appendRow(name, value));
      } catch (error) {
        parseError = error.message || "Saved variables could not be read.";
      }
      if (reset) reset.hidden = !parseError;
      if (parseError) {
        manager.dataset.promptVariablesInvalid = "true";
        add.disabled = true;
        if (empty) empty.hidden = true;
        showStatus(`${parseError} Clear invalid variables to continue.`, true);
      } else {
        sync();
      }
    };
    const notifyChange = () => data.dispatchEvent(new Event("input", { bubbles: true }));
    add.addEventListener("click", () => {
      if (rows().length >= 50 || parseError) return;
      appendRow();
      sync();
      rows().at(-1)?.querySelector("[data-prompt-variable-name]").focus();
      notifyChange();
    });
    list.addEventListener("input", sync);
    list.addEventListener("click", (event) => {
      if (!(event.target instanceof Element)) return;
      const row = event.target.closest("[data-prompt-variable-row]");
      if (!row) return;
      if (event.target.closest("[data-prompt-variable-remove]")) {
        row.remove();
        sync();
        notifyChange();
      } else if (event.target.closest("[data-prompt-variable-insert]")) {
        const name = row.querySelector("[data-prompt-variable-name]");
        if (!name.checkValidity() || !name.value.trim()) return;
        const target = lastPrompt?.isConnected && !lastPrompt.disabled
          ? lastPrompt : namedControl(form, "prompt");
        if (!(target instanceof HTMLTextAreaElement)) return;
        const token = `*${name.value.trim()}*`;
        if (target.maxLength > 0 && target.value.length + token.length + 4 > target.maxLength) {
          showStatus("This prompt is too long to insert the variable token.", true);
          return;
        }
        insertPromptToken(target, token);
      }
    });
    form.addEventListener("focusin", (event) => {
      if (event.target instanceof HTMLTextAreaElement
          && event.target.matches("[data-danbooru-autocomplete]")
          && !manager.contains(event.target)) lastPrompt = event.target;
    });
    form.addEventListener("gen-automation:restore-prompt-variables", restore);
    form.addEventListener("submit", (event) => {
      if (sync()) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      const invalid = list.querySelector('[aria-invalid="true"]');
      if (invalid) {
        invalid.focus();
        invalid.reportValidity();
      } else if (reset) reset.focus();
    }, { capture: true });
    reset?.addEventListener("click", () => {
      data.value = "{}";
      restore();
      notifyChange();
    });
    restore();
  }

  const CONTROLLED_DUO_PRESETS = Object.freeze({
    flexible: Object.freeze({
      label: "Auto / flexible",
      description: "Neutral identity regions; your pose and interaction text controls the action.",
      camera: "two-character composition, both characters clearly visible",
      interaction: "",
    }),
    close_portrait: Object.freeze({
      label: "Close portrait",
      description: "Tight framing with separate identity and face regions.",
      camera: "tight two-shot portrait, eye-level camera, both faces fully visible",
      interaction: "",
    }),
    overhead: Object.freeze({
      label: "Overhead / selfie",
      description: "High camera with controlled foreshortening and two clear silhouettes.",
      camera: "high-angle overhead view, wide-angle foreshortening, both faces visible",
      interaction: "",
    }),
    low_angle: Object.freeze({
      label: "Low angle",
      description: "Ground-up framing with separate, full-height identity lanes.",
      camera: "dramatic low-angle view, full figures, strong perspective",
      interaction: "",
    }),
    diagonal_depth: Object.freeze({
      label: "Diagonal depth",
      description: "A foreground region and B rear region remain independently readable.",
      camera: "diagonal depth composition, character A foreground, character B background",
      interaction: "",
    }),
    back_to_back: Object.freeze({
      label: "Opposed regions",
      description: "Opposed identity regions create separation without choosing either pose.",
      camera: "medium two-shot, separate left and right identity regions, balanced negative space",
      interaction: "",
    }),
    full_body: Object.freeze({
      label: "Full-body duo",
      description: "Head-to-toe framing with generous separation around both figures.",
      camera: "full-body two-shot, head-to-toe framing, eye-level camera",
      interaction: "",
    }),
  });

  const CONTROLLED_TRIO_PRESETS = Object.freeze({
    trio_flexible: Object.freeze({
      label: "Auto / flexible trio",
      description: "Neutral A/B/C identity regions; freeform pose text controls the action.",
      camera: "three-character composition, all three characters clearly visible",
      interaction: "",
    }),
    trio_row: Object.freeze({
      label: "Three-column identity regions",
      description: "Three readable identity lanes with equal visual weight.",
      camera: "three-character composition, three readable columns, all faces visible",
      interaction: "",
    }),
    trio_triangle: Object.freeze({
      label: "Triangle identity regions",
      description: "Two lower identity regions and one upper region; actions remain freeform.",
      camera: "three-character composition, triangular visual hierarchy, all faces visible",
      interaction: "",
    }),
    trio_depth: Object.freeze({
      label: "Layered-depth identity regions",
      description: "Foreground, middle, and rear identity regions with distinct scale guidance.",
      camera: "three-character composition with layered depth, all identities readable",
      interaction: "",
    }),
  });

  const CONTROLLED_BATCH_OVERRIDE_FIELDS = Object.freeze([
    "character_a_prompt",
    "character_b_prompt",
    "character_c_prompt",
    "character_a_pose_prompt",
    "character_b_pose_prompt",
    "character_c_pose_prompt",
    "character_a_negative_prompt",
    "character_b_negative_prompt",
    "character_c_negative_prompt",
    "interaction_prompt",
    "camera_prompt",
  ]);

  const readStoredAutomationPresets = () => {
    try {
      const raw = window.localStorage.getItem(scopedStorageKey(AUTOMATION_PRESET_STORAGE_KEY));
      if (!raw) return [];
      const parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) return [];
      return parsed.filter((item) => (
        item && typeof item === "object"
        && typeof item.id === "string"
        && typeof item.name === "string"
        && item.profile && typeof item.profile === "object"
      ));
    } catch (_error) {
      return [];
    }
  };

  const writeStoredAutomationPresets = (presets) => {
    window.localStorage.setItem(
      scopedStorageKey(AUTOMATION_PRESET_STORAGE_KEY),
      JSON.stringify(presets),
    );
  };

  const normalizeAutomationPresetBatchPlan = (requested) => {
    if (!Array.isArray(requested) || requested.length < 1 || requested.length > 50) {
      return null;
    }
    try {
      if (JSON.stringify(requested).length > 400_000) return null;
    } catch (_error) {
      return null;
    }
    const names = new Set();
    const maximumSeed = 9223372036854775807n;
    const optionalPromptFields = [
      "negative_prompt",
      "detailer_prompt",
      "detailer_negative_prompt",
    ];
    const normalized = [];
    for (const batch of requested) {
      if (!batch || typeof batch !== "object") return null;
      const name = typeof batch.name === "string" ? batch.name : "";
      const normalizedName = name.trim();
      const nameKey = normalizedName.toLowerCase();
      if (!normalizedName || normalizedName !== name || normalizedName.length > 100
          || names.has(nameKey)) return null;
      if (!Number.isInteger(batch.image_count)
          || batch.image_count < 1 || batch.image_count > 80_000) return null;
      if (typeof batch.prompt !== "string"
          || !batch.prompt.trim() || batch.prompt.length > 20_000) return null;

      const hasWidth = batch.width !== null && typeof batch.width !== "undefined";
      const hasHeight = batch.height !== null && typeof batch.height !== "undefined";
      if (hasWidth !== hasHeight) return null;
      let width = null;
      let height = null;
      if (hasWidth) {
        if (!Number.isInteger(batch.width) || batch.width < 512 || batch.width > 4096
            || batch.width % 8 !== 0
            || !Number.isInteger(batch.height) || batch.height < 512 || batch.height > 4096
            || batch.height % 8 !== 0) return null;
        width = batch.width;
        height = batch.height;
      }

      const optionalPrompts = {};
      let optionalPromptsValid = true;
      optionalPromptFields.forEach((fieldName) => {
        const value = batch[fieldName];
        if (value === null || typeof value === "undefined"
            || (fieldName !== "negative_prompt" && value === "")) {
          optionalPrompts[fieldName] = null;
        } else if (typeof value === "string" && value.length <= 20_000) {
          optionalPrompts[fieldName] = value;
        } else {
          optionalPromptsValid = false;
        }
      });
      CONTROLLED_BATCH_OVERRIDE_FIELDS.forEach((fieldName) => {
        const value = batch[fieldName];
        if (value === null || typeof value === "undefined") {
          optionalPrompts[fieldName] = null;
        } else if (typeof value === "string" && value.length <= 20_000) {
          // For controlled overrides, an explicit empty string clears the inherited field.
          optionalPrompts[fieldName] = value;
        } else {
          optionalPromptsValid = false;
        }
      });
      if (!optionalPromptsValid) return null;

      let seed = null;
      if (batch.seed !== null && typeof batch.seed !== "undefined" && batch.seed !== "") {
        if (typeof batch.seed !== "string") return null;
        seed = batch.seed.trim();
        if (!/^-?[0-9]+$/.test(seed)) return null;
        try {
          const numericSeed = BigInt(seed);
          if (numericSeed < -1n || numericSeed > maximumSeed) return null;
        } catch (_error) {
          return null;
        }
      }

      names.add(nameKey);
      const controlledOverrides = Object.fromEntries(
        CONTROLLED_BATCH_OVERRIDE_FIELDS.map((fieldName) => (
          [fieldName, optionalPrompts[fieldName]]
        )),
      );
      normalized.push({
        name: normalizedName,
        image_count: batch.image_count,
        prompt: batch.prompt,
        negative_prompt: optionalPrompts.negative_prompt,
        detailer_prompt: optionalPrompts.detailer_prompt,
        detailer_negative_prompt: optionalPrompts.detailer_negative_prompt,
        ...controlledOverrides,
        seed,
        width,
        height,
      });
    }
    return normalized;
  };

  const collectAutomationPresetBatchPlan = (form) => {
    const planData = form.querySelector("#batch-plan-data");
    if (!(planData instanceof HTMLTextAreaElement)) return null;
    try {
      return normalizeAutomationPresetBatchPlan(JSON.parse(planData.value || "[]"));
    } catch (_error) {
      return null;
    }
  };

  const summarizeAutomationBatchPlan = (batchPlan) => ({
    batchCount: batchPlan.length,
    imageCount: batchPlan.reduce((total, batch) => total + batch.image_count, 0),
  });

  const collectAutomationProfile = (form) => {
    const fields = {};
    AUTOMATION_PRESET_FIELDS.forEach((name) => {
      const control = name === "composition_mode"
        ? (form.querySelector('[name="composition_mode"]:checked')
          || namedControl(form, "composition_mode"))
        : namedControl(form, name);
      if (control instanceof HTMLInputElement
          || control instanceof HTMLTextAreaElement
          || control instanceof HTMLSelectElement) {
        if (!control.closest?.("[data-style-mode][disabled]")) fields[name] = control.value;
      }
    });
    const loras = Array.from(form.querySelectorAll("[data-lora-native-slot]")).flatMap((slot) => {
      const idControl = slot.querySelector("[data-lora-native-id]");
      const weightControl = slot.querySelector("[data-lora-native-weight]");
      if (!(idControl instanceof HTMLSelectElement) || !idControl.value) return [];
      const catalogOption = Array.from(form.querySelectorAll("[data-lora-option]")).find(
        (option) => option.dataset.loraId === idControl.value,
      );
      return [{
        approval_id: idControl.value,
        name: catalogOption?.dataset.loraName || "",
        sha256: catalogOption?.dataset.loraSha256 || "",
        weight: weightControl instanceof HTMLInputElement ? weightControl.value : "1",
      }];
    });
    const checkpoint = namedControl(form, "checkpoint_id")?.selectedOptions?.item(0);
    const workflow = namedControl(form, "workflow_id")?.selectedOptions?.item(0);
    return {
      schema_version: 1,
      fields,
      loras,
      matches: {
        checkpoint_name: checkpoint?.dataset.checkpointName || "",
        checkpoint_sha256: checkpoint?.dataset.checkpointSha256 || "",
        workflow_name: workflow?.dataset.workflowName || "",
        workflow_version: workflow?.dataset.workflowVersion || "",
        workflow_sha256: workflow?.dataset.workflowSha256 || "",
      },
    };
  };

  const resolveLoraStack = (form, requested) => {
    if (!Array.isArray(requested)) return { missing: [], selections: [] };
    const options = Array.from(form.querySelectorAll("[data-lora-option]"));
    const seen = new Set();
    const missing = [];
    const selections = [];
    const capacity = form.querySelectorAll("[data-lora-native-slot]").length;
    if (requested.length > capacity) missing.push("Too many LoRAs for the selected model.");
    requested.slice(0, capacity).forEach((item, index) => {
      if (!item || typeof item !== "object") {
        missing.push(`LoRA ${index + 1} has invalid saved data.`);
        return;
      }
      const approvalId = typeof item.approval_id === "string" ? item.approval_id : "";
      const sha256 = typeof item.sha256 === "string" ? item.sha256.toLowerCase() : "";
      const name = typeof item.name === "string" ? item.name : "";
      let option = sha256
        ? options.find(
          (candidate) => (candidate.dataset.loraSha256 || "").toLowerCase() === sha256,
        )
        : null;
      if (!option && approvalId) {
        option = options.find((candidate) => candidate.dataset.loraId === approvalId);
      }
      if (!option && name) {
        option = options.find((candidate) => candidate.dataset.loraName === name);
      }
      if (option && option.dataset.modelFamily !== form.dataset.modelFamily) {
        missing.push(`${name || "Saved LoRA"} is incompatible with the selected model family.`);
        return;
      }
      const id = option?.dataset.loraId || "";
      const weight = String(item.weight ?? "1");
      const numericWeight = Number(weight);
      const label = name || (sha256 ? sha256.slice(0, 12) : `LoRA ${index + 1}`);
      if (!id) {
        missing.push(`${label} is not currently available.`);
        return;
      }
      if (sha256 && (option.dataset.loraSha256 || "").toLowerCase() !== sha256) {
        missing.push(`${label} exact version is unavailable; the current approved version was substituted.`);
      }
      if (seen.has(id)) {
        missing.push(`${label} is duplicated in the saved stack.`);
        return;
      }
      if (!weight.trim() || !Number.isFinite(numericWeight)
          || numericWeight < -2 || numericWeight > 2) {
        missing.push(`${label} has an invalid saved weight.`);
        return;
      }
      seen.add(id);
      selections.push({ id, weight });
    });
    return { missing, selections };
  };

  const applyAutomationProfile = (form, profile) => {
    if (!profile || typeof profile !== "object") return { applied: false, missing: [] };
    const fields = profile.fields && typeof profile.fields === "object" ? profile.fields : {};
    const variablePayload = fields.prompt_variables ?? "{}";
    try {
      if (typeof variablePayload !== "string") throw new Error("Invalid saved variables.");
      promptVariableEntries(variablePayload);
    } catch (_error) {
      return { applied: false, missing: ["Saved prompt variables are invalid."] };
    }
    form.dataset.applyingAutomationProfile = "true";
    const missing = [];
    const matchedSelects = new Set([
      "composition_mode",
      "checkpoint_id",
      "workflow_id",
    ]);
    AUTOMATION_PRESET_FIELDS.forEach((name) => {
      if (matchedSelects.has(name)) return;
      // Older presets must not keep variables from the previously selected set.
      const value = name === "prompt_variables" ? (fields[name] ?? "{}")
        : name === "style_strength" ? (fields[name] || "1")
        : ["style_prefix", "scene_direction", "style_asset_id"].includes(name) ? (fields[name] ?? "")
        : name === "detailer_steps" ? (fields[name] ?? "") : fields[name];
      const control = namedControl(form, name);
      if (typeof value !== "string") return;
      if (!(control instanceof HTMLInputElement)
          && !(control instanceof HTMLTextAreaElement)
          && !(control instanceof HTMLSelectElement)) return;
      if (control instanceof HTMLSelectElement
          && !Array.from(control.options).some((option) => option.value === value)) {
        missing.push(`Saved ${name.replaceAll("_", " ")} value is unavailable.`);
        return;
      }
      control.value = value;
    });

    form.dispatchEvent(new CustomEvent("gen-automation:restore-prompt-variables"));

    const matches = profile.matches && typeof profile.matches === "object" ? profile.matches : {};
    const matchRequiredSelect = (name, matchers, description) => {
      const control = namedControl(form, name);
      if (!(control instanceof HTMLSelectElement)) return;
      let option = null;
      matchers.some((matcher) => {
        option = Array.from(control.options).find(matcher) || null;
        return option !== null;
      });
      if (option) {
        control.value = option.value;
        return;
      }
      control.value = "";
      missing.push(`${description} is not currently approved.`);
    };
    const compositionMode = ["duo", "trio"].includes(fields.composition_mode)
      ? fields.composition_mode : "single";
    const compositionControl = form.querySelector(
      `[name="composition_mode"][value="${compositionMode}"]`,
    );
    if (compositionControl instanceof HTMLInputElement) {
      compositionControl.checked = true;
      compositionControl.dispatchEvent(new Event("change", { bubbles: true }));
    } else {
      const compositionSelect = namedControl(form, "composition_mode");
      if (compositionSelect instanceof HTMLSelectElement) {
        compositionSelect.value = compositionMode;
        compositionSelect.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }
    const checkpointSha256 = typeof matches.checkpoint_sha256 === "string"
      ? matches.checkpoint_sha256.toLowerCase()
      : "";
    const checkpointId = typeof fields.checkpoint_id === "string" ? fields.checkpoint_id : "";
    if (checkpointSha256 || checkpointId) {
      const checkpointName = typeof matches.checkpoint_name === "string"
        ? matches.checkpoint_name
        : "Saved checkpoint";
      matchRequiredSelect(
        "checkpoint_id",
        [
          (option) => Boolean(checkpointId && option.value === checkpointId),
          (option) => Boolean(checkpointSha256
            && (option.dataset.checkpointSha256 || "").toLowerCase() === checkpointSha256),
        ],
        `Checkpoint ${checkpointName}`,
      );
      const checkpointControl = namedControl(form, "checkpoint_id");
      if (checkpointControl instanceof HTMLSelectElement && checkpointControl.value) {
        // Select the compatible family before resolving the workflow and LoRA
        // stack. The applying flag keeps the profile's exact saved sampler
        // settings intact instead of replacing them with family defaults.
        checkpointControl.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }
    const workflowName = typeof matches.workflow_name === "string" ? matches.workflow_name : "";
    const workflowVersion = typeof matches.workflow_version === "string"
      ? matches.workflow_version
      : "";
    const workflowSha256 = typeof matches.workflow_sha256 === "string"
      ? matches.workflow_sha256.toLowerCase()
      : "";
    const workflowId = typeof fields.workflow_id === "string" ? fields.workflow_id : "";
    if (workflowName || workflowSha256 || workflowId) {
      matchRequiredSelect(
        "workflow_id",
        [
          (option) => Boolean(option.dataset.modelFamily === form.dataset.modelFamily
            && workflowId && option.value === workflowId),
          (option) => Boolean(workflowSha256
            && option.dataset.modelFamily === form.dataset.modelFamily
            && (option.dataset.workflowSha256 || "").toLowerCase() === workflowSha256),
          (option) => Boolean(option.dataset.modelFamily === form.dataset.modelFamily
            && workflowName && option.dataset.workflowName === workflowName
            && (!workflowVersion || option.dataset.workflowVersion === workflowVersion)),
        ],
        workflowName
          ? `Workflow ${workflowName}${workflowVersion ? ` v${workflowVersion}` : ""}`
          : "Saved workflow",
      );
    }

    if (typeof profile.batch_prompt === "string") {
      const prompt = namedControl(form, "prompt");
      if (prompt instanceof HTMLTextAreaElement) prompt.value = profile.batch_prompt;
    }
    if (typeof profile.seed === "string") {
      const seed = namedControl(form, "seed");
      if (seed instanceof HTMLInputElement) seed.value = profile.seed;
    }

    const loraResolution = resolveLoraStack(form, profile.loras);
    const loras = loraResolution.selections;
    missing.push(...loraResolution.missing);
    const slots = Array.from(form.querySelectorAll("[data-lora-native-slot]"));
    slots.forEach((slot, index) => {
      const idControl = slot.querySelector("[data-lora-native-id]");
      const weightControl = slot.querySelector("[data-lora-native-weight]");
      if (idControl instanceof HTMLSelectElement) idControl.value = loras[index]?.id || "";
      if (weightControl instanceof HTMLInputElement) weightControl.value = loras[index]?.weight || "";
    });
    window.dispatchEvent(new CustomEvent("gen-automation:apply-lora-stack", {
      detail: { selections: loras },
    }));
    form.querySelectorAll("input, textarea, select").forEach((control) => {
      control.dispatchEvent(new Event("input", { bubbles: true }));
      if (control instanceof HTMLSelectElement) {
        control.dispatchEvent(new Event("change", { bubbles: true }));
      }
    });
    delete form.dataset.applyingAutomationProfile;
    return { applied: true, missing };
  };

  function initializeImageSettingsSummary() {
    const form = document.querySelector("[data-automation-form]");
    const summary = document.querySelector("[data-image-settings-summary]");
    if (!form || !summary) return;

    const watchedFields = new Set(["width", "height", "steps", "cfg"]);
    const valueFor = (name, fallback) => {
      const control = namedControl(form, name);
      if (!(control instanceof HTMLInputElement)
          && !(control instanceof HTMLSelectElement)) return fallback;
      return control.value.trim() || fallback;
    };
    const render = () => {
      const width = valueFor("width", "—");
      const height = valueFor("height", "—");
      const steps = valueFor("steps", "—");
      const cfg = valueFor("cfg", "—");
      summary.textContent = `${width} × ${height} · ${steps} steps · CFG ${cfg}`;
    };
    const renderForSettingsChange = (event) => {
      const control = event.target;
      if ((control instanceof HTMLInputElement || control instanceof HTMLSelectElement)
          && watchedFields.has(control.name)) render();
    };

    form.addEventListener("input", renderForSettingsChange);
    form.addEventListener("change", renderForSettingsChange);
    form.addEventListener("gen-automation:profile-changed", render);
    render();
  }

  function initializePromptWildcardPickers() {
    document.querySelectorAll("[data-prompt-wildcard]").forEach((picker) => {
      if (!(picker instanceof HTMLSelectElement)
          || picker.dataset.promptWildcardInitialized === "true") return;
      const form = picker.closest("form");
      if (!(form instanceof HTMLFormElement)) return;
      picker.addEventListener("change", () => {
        const token = picker.value;
        const targetName = picker.dataset.promptWildcardTarget || "";
        const target = targetName ? namedControl(form, targetName) : null;
        picker.value = "";
        insertPromptToken(target, token);
      });
      picker.dataset.promptWildcardInitialized = "true";
    });
  }

  function consumePendingImageProfile() {
    const form = document.querySelector("[data-automation-form]");
    if (!form) return false;
    try {
      const raw = window.sessionStorage.getItem(scopedStorageKey(PENDING_IMAGE_PROFILE_KEY));
      if (!raw) return false;
      window.sessionStorage.removeItem(scopedStorageKey(PENDING_IMAGE_PROFILE_KEY));
      const payload = JSON.parse(raw);
      const result = applyAutomationProfile(form, payload);
      if (result.applied) {
        form.dataset.importedImageSettings = "true";
        form.dataset.profileImportWarning = result.missing.join(" ");
        return true;
      }
    } catch (_error) {
      try {
        window.sessionStorage.removeItem(scopedStorageKey(PENDING_IMAGE_PROFILE_KEY));
      } catch (_storageError) {
        // Reusing settings is optional when session storage is unavailable.
      }
    }
    return false;
  }

  const readStoredAutomationDraft = () => {
    try {
      const raw = window.localStorage.getItem(scopedAutomationDraftKey(AUTOMATION_DRAFT_STORAGE_KEY));
      if (!raw) return null;
      const draft = JSON.parse(raw);
      if (!draft || draft.schema_version !== 1 || !Array.isArray(draft.batch_plan)) return null;
      return draft;
    } catch (_error) {
      return null;
    }
  };

  const experimentDraftForNextRun = (draft) => ({
    schema_version: 1,
    saved_at: new Date().toISOString(),
    title: "",
    slug: "",
    seed: typeof draft.seed === "string" ? draft.seed : "",
    desired_accepted_count: typeof draft.desired_accepted_count === "string"
      ? draft.desired_accepted_count
      : "",
    submission_id: "",
    target_follows_queue: draft.target_follows_queue === true,
    profile: isRecord(draft.profile) ? draft.profile : {},
    batch_plan: draft.batch_plan.slice(0, 50),
  });

  const resetQueuedExperimentDraftIdentity = () => {
    const form = document.querySelector("[data-experiment-lab-form]");
    const releaseId = form?.dataset.experimentReleaseId || "";
    if (!(form instanceof HTMLFormElement) || !releaseId) return;
    const uuidPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
    const submittedDraftId = new URLSearchParams(window.location.search).get("draft") || "";
    if (!uuidPattern.test(releaseId) || !uuidPattern.test(submittedDraftId)) return;
    try {
      const draft = readStoredAutomationDraft();
      if (!draft || draft.submission_id !== submittedDraftId) return;
      window.localStorage.setItem(
        scopedAutomationDraftKey(AUTOMATION_DRAFT_STORAGE_KEY),
        JSON.stringify(experimentDraftForNextRun(draft)),
      );
      const submissionKey = scopedAutomationDraftKey(AUTOMATION_DRAFT_SUBMISSION_KEY);
      if (window.sessionStorage.getItem(submissionKey) === submittedDraftId) {
        window.sessionStorage.removeItem(submissionKey);
      }
    } catch (_error) {
      // A private-browser storage failure must not prevent the queued run from loading.
    }
  };

  function restoreAutomationDraft() {
    const form = document.querySelector("[data-automation-form]");
    const planData = document.querySelector("#batch-plan-data");
    if (!form || !(planData instanceof HTMLTextAreaElement)) return false;
    if (form.dataset.serverError === "true") {
      try {
        window.sessionStorage.removeItem(scopedAutomationDraftKey(AUTOMATION_DRAFT_SUBMISSION_KEY));
      } catch (_error) {
        // Storage availability must not replace the server-returned form values.
      }
      return false;
    }
    const draft = readStoredAutomationDraft();
    if (!draft) return false;
    const setTextControl = (name, value) => {
      const control = namedControl(form, name);
      if (typeof value !== "string") return;
      if (control instanceof HTMLInputElement || control instanceof HTMLTextAreaElement) {
        control.value = value;
      }
    };
    setTextControl("title", draft.title);
    setTextControl("slug", draft.slug);
    setTextControl("seed", draft.seed);
    const result = applyAutomationProfile(form, draft.profile);
    planData.value = JSON.stringify(draft.batch_plan.slice(0, 50));
    form.dataset.automationDraftRestored = "true";
    form.dataset.profileImportWarning = result.missing.join(" ");
    return true;
  }

  function initializeModelFamilyPicker() {
    const form = document.querySelector("[data-automation-form]");
    const picker = form?.querySelector("[data-model-family-picker]");
    const checkpoint = form && namedControl(form, "checkpoint_id");
    const workflow = form && namedControl(form, "workflow_id");
    if (!(form instanceof HTMLFormElement)
        || !(picker instanceof HTMLSelectElement)
        || !(checkpoint instanceof HTMLSelectElement)
        || !(workflow instanceof HTMLSelectElement)) return;

    const availableFamilies = new Set(
      Array.from(picker.options).map((option) => option.value).filter(Boolean),
    );
    const optionFamily = (option) => option?.dataset.modelFamily || "";
    const checkpointFamily = () => optionFamily(checkpoint.selectedOptions.item(0));
    const familyDefaults = Object.freeze({
      moss: Object.freeze({
        width: "768", height: "1280", steps: "30", cfg: "3.5",
        sampler: "euler", scheduler: "simple", clip_skip: "1",
      }),
      illustrious: Object.freeze({
        width: "1144",
        height: "1480",
        steps: "30",
        cfg: "6.0",
        sampler: "euler_ancestral",
        scheduler: "karras",
        clip_skip: "2",
      }),
      anima: Object.freeze({
        width: "896",
        height: "1152",
        steps: "30",
        cfg: "4.5",
        sampler: "euler",
        scheduler: "normal",
        clip_skip: "1",
      }),
    });
    const familySettingNames = Object.freeze([
      "width", "height", "steps", "cfg", "sampler", "scheduler", "clip_skip",
    ]);
    const cachedFamilySettings = new Map();
    const savedPair = new Map();
    const updateStylePanel = () => {
      const family = checkpointFamily();
      const option = workflow.selectedOptions.item(0);
      form.querySelectorAll("[data-style-mode]").forEach((panel) => {
        const active = panel.dataset.styleMode === family
          && (family === "moss" || option?.dataset.styleBlocks === "true");
        panel.hidden = !active;
        panel.disabled = !active;
      });
      const stack = form.querySelector("[data-lora-picker]")?.closest("details");
      if (stack) stack.hidden = family === "moss";
      const faceSteps = namedControl(form, "detailer_steps");
      if (faceSteps) faceSteps.disabled = option?.dataset.detailerSteps !== "true";
    };
    workflow.addEventListener("change", updateStylePanel);
    const collectFamilySettings = () => Object.fromEntries(
      familySettingNames.flatMap((name) => {
        const control = namedControl(form, name);
        return control instanceof HTMLInputElement || control instanceof HTMLSelectElement
          ? [[name, control.value]]
          : [];
      }),
    );
    const applyFamilySettings = (family) => {
      const settings = cachedFamilySettings.get(family) || familyDefaults[family];
      if (!settings) return;
      familySettingNames.forEach((name) => {
        const control = namedControl(form, name);
        if (!(control instanceof HTMLInputElement)
            && !(control instanceof HTMLSelectElement)) return;
        const value = settings[name];
        if (typeof value !== "string") return;
        control.value = value;
        control.dispatchEvent(new Event("input", { bubbles: true }));
        control.dispatchEvent(new Event("change", { bubbles: true }));
      });
    };
    const updateClipSkip = (family) => {
      const control = form.querySelector("[data-clip-skip-control]");
      const help = form.querySelector("[data-clip-skip-help]");
      if (!(control instanceof HTMLInputElement)) return;
      const ignored = family === "anima" || family === "moss";
      control.readOnly = ignored;
      if (ignored) control.setAttribute("aria-disabled", "true");
      else control.removeAttribute("aria-disabled");
      if (help) {
        help.textContent = ignored
          ? (family === "moss" ? "Not used by MOSS." : "Not used by the Anima workflow.")
          : "Applied by Illustrious workflows.";
      }
    };
    let syncing = false;

    const filterSelect = (control, family, { preserveEmpty = false } = {}) => {
      let firstMatch = null;
      Array.from(control.options).forEach((option) => {
        const matches = !option.value || optionFamily(option) === family;
        option.hidden = !matches;
        option.disabled = !matches;
        if (option.value && matches && !firstMatch) firstMatch = option;
      });
      const selected = control.selectedOptions.item(0);
      if (selected?.value && optionFamily(selected) === family) return false;
      if (preserveEmpty) {
        const changed = Boolean(selected?.value);
        control.value = "";
        return changed;
      }
      control.value = firstMatch?.value || "";
      return true;
    };

    const render = ({ applyDefaults = false } = {}) => {
      if (syncing) return;
      syncing = true;
      const family = availableFamilies.has(picker.value) ? picker.value : "";
      const previousFamily = form.dataset.modelFamily || "";
      if (applyDefaults && previousFamily && previousFamily !== family) {
        cachedFamilySettings.set(previousFamily, collectFamilySettings());
        savedPair.set(previousFamily, [checkpoint.value, workflow.value]);
        applyFamilySettings(family);
      }
      form.dataset.modelFamily = family;
      updateClipSkip(family);
      let checkpointChanged = filterSelect(checkpoint, family);
      let workflowChanged = filterSelect(workflow, family);
      if (applyDefaults && savedPair.has(family)) {
        [checkpoint.value, workflow.value] = savedPair.get(family);
        checkpointChanged = workflowChanged = true;
      }
      updateStylePanel();

      form.querySelectorAll("[data-lora-option]").forEach((button) => {
        const matches = optionFamily(button) === family;
        button.disabled = !matches;
        const item = button.closest("li");
        if (item) item.hidden = !matches;
      });
      form.querySelectorAll("[data-lora-native-slot]").forEach((slot) => {
        const idControl = slot.querySelector("[data-lora-native-id]");
        const weightControl = slot.querySelector("[data-lora-native-weight]");
        if (!(idControl instanceof HTMLSelectElement)) return;
        filterSelect(idControl, family, { preserveEmpty: true });
        const selected = idControl.selectedOptions.item(0);
        if (selected?.value && optionFamily(selected) !== family) idControl.value = "";
        if (!idControl.value && weightControl instanceof HTMLInputElement) {
          weightControl.value = "";
        }
      });
      syncing = false;

      form.dispatchEvent(new CustomEvent("gen-automation:model-family-changed", {
        detail: { modelFamily: family },
      }));
      if (checkpointChanged) checkpoint.dispatchEvent(new Event("change", { bubbles: true }));
      if (workflowChanged) workflow.dispatchEvent(new Event("change", { bubbles: true }));
      form.dispatchEvent(new CustomEvent("gen-automation:profile-changed"));
    };

    const initialFamily = checkpointFamily();
    if (availableFamilies.has(initialFamily)) picker.value = initialFamily;
    picker.addEventListener("change", () => {
      const selectedCheckpointFamily = checkpointFamily();
      if (form.dataset.applyingAutomationProfile === "true"
          && availableFamilies.has(selectedCheckpointFamily)) {
        picker.value = selectedCheckpointFamily;
      }
      render({ applyDefaults: form.dataset.applyingAutomationProfile !== "true" });
    });
    checkpoint.addEventListener("change", () => {
      if (syncing) return;
      const family = checkpointFamily();
      if (!availableFamilies.has(family) || family === picker.value) return;
      picker.value = family;
      render({ applyDefaults: form.dataset.applyingAutomationProfile !== "true" });
    });
    render();
  }

  function initializeLoraPicker() {
    const form = document.querySelector("[data-automation-form]");
    const picker = document.querySelector("[data-lora-picker]");
    const nativeContainer = document.querySelector("[data-lora-native-slots]");
    const selectedList = document.querySelector("[data-lora-selected]");
    const selectionTemplate = document.querySelector("#lora-selection-template");
    if (!form || !picker || !nativeContainer || !selectedList || !selectionTemplate) return;

    const nativeSlots = Array.from(nativeContainer.querySelectorAll("[data-lora-native-slot]"));
    if (nativeSlots.length === 0) return;

    const catalog = picker.querySelector("[data-lora-catalog]");
    const catalogOptions = Array.from(picker.querySelectorAll("[data-lora-option]"));
    const searchInput = picker.querySelector("[data-lora-search]");
    const catalogEmpty = picker.querySelector("[data-lora-catalog-empty]");
    const stackEmpty = picker.querySelector("[data-lora-stack-empty]");
    const selectionCount = picker.querySelector("[data-lora-selection-count]");
    const summary = document.querySelector("[data-lora-summary]");
    const feedback = picker.querySelector("[data-lora-feedback]");
    const clearButton = picker.querySelector("[data-lora-clear]");
    const maximumForCurrentFamily = () => {
      const familyLimit = form.dataset.modelFamily === "anima"
        ? picker.dataset.maxSelectionsAnima
        : picker.dataset.maxSelectionsIllustrious;
      return Math.min(
        nativeSlots.length,
        Math.max(
          1,
          integerValue(
            familyLimit,
            integerValue(picker.dataset.maxSelections, nativeSlots.length),
          ),
        ),
      );
    };
    let maximum = maximumForCurrentFamily();
    const optionById = new Map(
      catalogOptions.map((button) => [button.dataset.loraId, button]),
    );
    let selections = [];
    let draggedId = null;

    const setFeedback = (message, tone = "") => {
      if (!feedback) return;
      feedback.textContent = message;
      feedback.className = `lora-feedback${tone ? ` ${tone}` : ""}`;
    };

    const validWeight = (value) => {
      const parsed = Number(value);
      return String(value).trim() !== ""
        && Number.isFinite(parsed)
        && parsed >= -2
        && parsed <= 2;
    };

    const syncCanonicalSlots = () => {
      nativeSlots.forEach((slot, index) => {
        const idControl = slot.querySelector("[data-lora-native-id]");
        const weightControl = slot.querySelector("[data-lora-native-weight]");
        const selection = selections[index];
        if (idControl) idControl.value = selection ? selection.id : "";
        if (weightControl) weightControl.value = selection ? selection.weight : "";
      });
    };

    const selectedName = (id) => {
      const option = optionById.get(id);
      return option ? option.dataset.loraName || "Selected LoRA" : "Selected LoRA";
    };

    const updateCatalogFilter = () => {
      const query = searchInput ? searchInput.value.trim().toLowerCase() : "";
      const modelFamily = form.dataset.modelFamily || "";
      let visible = 0;
      catalogOptions.forEach((button) => {
        const haystack = `${button.dataset.loraName || ""} ${button.dataset.loraSha256 || ""}`
          .toLowerCase();
        const listItem = button.closest("li");
        const matchesFamily = button.dataset.modelFamily === modelFamily;
        const matches = matchesFamily && (!query || haystack.includes(query));
        button.disabled = !matchesFamily;
        if (listItem) listItem.hidden = !matches;
        if (matches) visible += 1;
      });
      if (catalogEmpty) catalogEmpty.hidden = visible !== 0;
    };

    const focusSelectionAction = (id, action) => {
      window.requestAnimationFrame(() => {
        const row = Array.from(selectedList.querySelectorAll("[data-lora-selection]"))
          .find((item) => item.dataset.loraId === id);
        const button = row && row.querySelector(`[data-lora-selection-action="${action}"]`);
        if (button) button.focus();
      });
    };

    const renderSelections = () => {
      selectedList.replaceChildren();
      selections.forEach((selection, index) => {
        const fragment = selectionTemplate.content.cloneNode(true);
        const row = fragment.querySelector("[data-lora-selection]");
        const option = optionById.get(selection.id);
        row.dataset.loraId = selection.id;
        row.querySelector("[data-lora-position]").textContent = String(index + 1);
        row.querySelector("[data-lora-selected-name]").textContent = selectedName(selection.id);
        row.querySelector("[data-lora-selected-sha256]").textContent = option
          ? (option.dataset.loraSha256 || "").slice(0, 12)
          : "";
        const weightInput = row.querySelector("[data-lora-visible-weight]");
        weightInput.value = selection.weight;
        row.querySelector('[data-lora-selection-action="up"]').disabled = index === 0;
        row.querySelector('[data-lora-selection-action="down"]').disabled = (
          index === selections.length - 1
        );
        selectedList.append(fragment);
      });

      const selectedIds = new Set(selections.map((item) => item.id));
      catalogOptions.forEach((button) => {
        const selected = selectedIds.has(button.dataset.loraId);
        button.setAttribute("aria-pressed", String(selected));
        button.classList.toggle("selected", selected);
        const action = button.querySelector("[data-lora-option-action]");
        if (action) action.textContent = selected ? "Remove" : "Add";
      });

      if (selectionCount) {
        selectionCount.textContent = `${selections.length} of ${maximum} selected`;
      }
      if (summary) {
        summary.textContent = selections.length === 0
          ? `Optional · up to ${maximum}`
          : `${selections.length} selected · up to ${maximum}`;
      }
      if (stackEmpty) stackEmpty.hidden = selections.length !== 0;
      if (clearButton) clearButton.disabled = selections.length === 0;
      syncCanonicalSlots();
      updateCatalogFilter();
      form.dispatchEvent(new CustomEvent("gen-automation:profile-changed"));
    };

    const removeSelection = (id, announce = true) => {
      const index = selections.findIndex((item) => item.id === id);
      if (index < 0) return;
      const name = selectedName(id);
      selections.splice(index, 1);
      renderSelections();
      if (announce) setFeedback(`${name} removed from the stack.`);
    };

    const addSelection = (id) => {
      const option = optionById.get(id);
      if (!option || option.dataset.modelFamily !== form.dataset.modelFamily) return;
      if (selections.some((item) => item.id === id)) {
        removeSelection(id);
        return;
      }
      if (selections.length >= maximum) {
        setFeedback(
          `This stack already has ${maximum} LoRAs. Remove one before adding another.`,
          "warning",
        );
        return;
      }
      selections.push({ id, weight: "1" });
      renderSelections();
      setFeedback(`${selectedName(id)} added. Set its weight in the selected stack.`, "success");
    };

    nativeSlots.forEach((slot) => {
      const idControl = slot.querySelector("[data-lora-native-id]");
      const weightControl = slot.querySelector("[data-lora-native-weight]");
      const id = idControl ? idControl.value : "";
      const option = optionById.get(id);
      if (!id || !option || option.dataset.modelFamily !== form.dataset.modelFamily
          || selections.some((item) => item.id === id)) return;
      selections.push({
        id,
        weight: weightControl && weightControl.value.trim() ? weightControl.value : "1",
      });
    });

    nativeContainer.hidden = true;
    picker.hidden = false;
    renderSelections();

    if (searchInput) searchInput.addEventListener("input", updateCatalogFilter);

    if (catalog) {
      catalog.addEventListener("click", (event) => {
        const button = event.target.closest("[data-lora-option]");
        if (button) addSelection(button.dataset.loraId);
      });
    }

    if (clearButton) {
      clearButton.addEventListener("click", () => {
        if (selections.length === 0) return;
        selections = [];
        renderSelections();
        setFeedback("LoRA stack cleared.");
      });
    }

    selectedList.addEventListener("input", (event) => {
      if (!event.target.matches("[data-lora-visible-weight]")) return;
      const row = event.target.closest("[data-lora-selection]");
      const selection = selections.find((item) => item.id === row.dataset.loraId);
      if (!selection) return;
      selection.weight = event.target.value;
      event.target.setCustomValidity(
        validWeight(selection.weight) ? "" : "Enter a LoRA weight between -2 and 2.",
      );
      syncCanonicalSlots();
    });

    selectedList.addEventListener("click", (event) => {
      const button = event.target.closest("[data-lora-selection-action]");
      if (!button) return;
      const row = button.closest("[data-lora-selection]");
      const id = row.dataset.loraId;
      const index = selections.findIndex((item) => item.id === id);
      if (index < 0) return;
      const action = button.dataset.loraSelectionAction;
      if (action === "remove") {
        removeSelection(id);
        const catalogButton = optionById.get(id);
        if (catalogButton) catalogButton.focus();
        return;
      }
      const nextIndex = action === "up" ? index - 1 : index + 1;
      if (nextIndex < 0 || nextIndex >= selections.length) return;
      const [selection] = selections.splice(index, 1);
      selections.splice(nextIndex, 0, selection);
      renderSelections();
      setFeedback(`${selectedName(id)} moved to position ${nextIndex + 1}.`);
      focusSelectionAction(id, action);
    });

    selectedList.addEventListener("dragstart", (event) => {
      const handle = event.target.closest(".lora-drag-handle");
      const row = handle && handle.closest("[data-lora-selection]");
      if (!row) {
        event.preventDefault();
        return;
      }
      draggedId = row.dataset.loraId;
      row.classList.add("dragging");
      if (event.dataTransfer) {
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", draggedId);
      }
    });

    selectedList.addEventListener("dragover", (event) => {
      if (!draggedId) return;
      const target = event.target.closest("[data-lora-selection]");
      if (!target || target.dataset.loraId === draggedId) return;
      event.preventDefault();
      selectedList.querySelectorAll(".drag-before, .drag-after").forEach((item) => {
        item.classList.remove("drag-before", "drag-after");
      });
      const after = event.clientY > target.getBoundingClientRect().top + target.offsetHeight / 2;
      target.classList.add(after ? "drag-after" : "drag-before");
    });

    selectedList.addEventListener("drop", (event) => {
      const target = event.target.closest("[data-lora-selection]");
      if (!draggedId || !target || target.dataset.loraId === draggedId) return;
      event.preventDefault();
      const sourceIndex = selections.findIndex((item) => item.id === draggedId);
      const targetId = target.dataset.loraId;
      const after = target.classList.contains("drag-after");
      const [selection] = selections.splice(sourceIndex, 1);
      let targetIndex = selections.findIndex((item) => item.id === targetId);
      if (after) targetIndex += 1;
      selections.splice(targetIndex, 0, selection);
      const movedId = draggedId;
      draggedId = null;
      renderSelections();
      setFeedback(`${selectedName(movedId)} moved to position ${targetIndex + 1}.`);
    });

    selectedList.addEventListener("dragend", () => {
      draggedId = null;
      selectedList.querySelectorAll(".dragging, .drag-before, .drag-after").forEach((item) => {
        item.classList.remove("dragging", "drag-before", "drag-after");
      });
    });

    window.addEventListener("gen-automation:apply-lora-stack", (event) => {
      const requested = event.detail?.selections;
      if (!Array.isArray(requested)) return;
      const seen = new Set();
      selections = requested.slice(0, maximum).flatMap((item) => {
        const id = item && typeof item.id === "string" ? item.id : "";
        const weight = String(item?.weight ?? "1");
        const option = optionById.get(id);
        if (!option || option.dataset.modelFamily !== form.dataset.modelFamily
            || seen.has(id) || !validWeight(weight)) return [];
        seen.add(id);
        return [{ id, weight }];
      });
      renderSelections();
      setFeedback("Generation preset LoRA stack applied.", "success");
    });

    const stacksByFamily = new Map();
    let activeFamily = form.dataset.modelFamily;
    form.addEventListener("gen-automation:model-family-changed", (event) => {
      const family = event.detail?.modelFamily || "";
      maximum = maximumForCurrentFamily();
      if (family !== activeFamily) {
        stacksByFamily.set(activeFamily, selections.map((entry) => ({ ...entry })));
        activeFamily = family;
        selections = stacksByFamily.get(family) || [];
      }
      const kept = selections.filter((selection) => (
        optionById.get(selection.id)?.dataset.modelFamily === family
      ));
      const removed = selections.length - kept.length;
      selections = kept;
      renderSelections();
      if (removed > 0) {
        setFeedback(
          `${removed} incompatible LoRA${removed === 1 ? " was" : "s were"} removed.`,
          "warning",
        );
      }
    });

    form.addEventListener("submit", syncCanonicalSlots, { capture: true });
  }

  function initializeAutomationBuilder() {
    const form = document.querySelector("[data-automation-form]");
    const builder = document.querySelector("#batch-builder");
    const list = document.querySelector("#batch-list");
    const template = document.querySelector("#batch-row-template");
    const planData = document.querySelector("#batch-plan-data");
    if (!form || !builder || !list || !template || !planData) return;

    const addButtons = Array.from(form.querySelectorAll("[data-add-batch]"));
    const collapseAllButton = form.querySelector("[data-collapse-batches]");
    const outputsPerJob = form.querySelector("[data-outputs-per-job]");
    const plannedJobCount = form.querySelector("[data-planned-job-count]");
    const randomEachSeedButton = form.querySelector("[data-random-each-seed]");
    const randomSeedButton = form.querySelector("[data-random-seed]");
    const batchSequenceInput = form.querySelector("[data-batch-sequence-input]");
    const batchSequenceApply = form.querySelector("[data-batch-sequence-apply]");
    const batchSequenceAppend = form.querySelector("[data-batch-sequence-append]");
    const undoRemove = form.querySelector("[data-undo-remove-batch]");
    let removedBatch = null;
    const batchSequenceStatus = form.querySelector("[data-batch-sequence-status]");
    const defaultPrompt = form.querySelector("[data-default-prompt]");
    const defaultNegative = form.querySelector("[data-default-negative]");
    const defaultDetailer = form.querySelector("[data-default-detailer]");
    const defaultDetailerNegative = form.querySelector("[data-default-detailer-negative]");
    const defaultSeed = form.querySelector("[data-default-seed]");
    const widthInput = namedControl(form, "width");
    const heightInput = namedControl(form, "height");
    const detailerGuideSize = namedControl(form, "detailer_guide_size");
    const detailerMaxSize = namedControl(form, "detailer_max_size");
    const titleInput = form.querySelector("[data-title-input]");
    const slugInput = form.querySelector("[data-slug-input]");
    const submitButtons = Array.from(form.querySelectorAll(".queue-submit"));
    const experimentLabMode = form.matches("[data-experiment-lab-form]");
    const automaticSlug = experimentLabMode
      && slugInput instanceof HTMLInputElement
      && slugInput.hasAttribute("data-automatic-slug");
    const serverDisabled = submitButtons.some((button) => button.disabled);
    const submissionId = namedControl(form, "submission_id")?.value || "";
    const maximumProviderJobs = 10_000;
    const signedOutputsPerJobCap = Math.max(
      1,
      integerValue(form.dataset.signedOutputsPerJobCap, 25),
    );
    let lastPrompt = null;
    let slugWasEdited = !automaticSlug && Boolean(slugInput && slugInput.value.trim());
    let previousDefaultPrompt = defaultPrompt ? defaultPrompt.value : "";
    let previousDefaultNegative = defaultNegative ? defaultNegative.value : "";
    const maximumFinalSetSize = Math.max(1, integerValue(form.dataset.maxFinalSetSize, 500));

    builder.hidden = false;
    document.documentElement.classList.add("dashboard-enhanced");
    if (defaultPrompt) defaultPrompt.required = false;

    const rowControls = new WeakMap();
    const field = (row, name) => {
      if (!rowControls.has(row)) {
        rowControls.set(row, new Map(Array.from(row.querySelectorAll("[data-batch-field]"),
          input => [input.dataset.batchField, input])));
      }
      return rowControls.get(row).get(name);
    };
    const activeCompositionMode = () => {
      const requested = form.querySelector('[name="composition_mode"]:checked')?.value
        || namedControl(form, "composition_mode")?.value;
      return ["duo", "trio"].includes(requested) ? requested : "single";
    };
    const controlledCompositionIsActive = () => {
      const mode = activeCompositionMode();
      const version = namedControl(form, "duo_contract_version")?.value;
      return (mode === "duo" && version === "2") || (mode === "trio" && version === "3");
    };
    const activeControlledOverrideFields = () => {
      if (!controlledCompositionIsActive()) return new Set();
      const mode = activeCompositionMode();
      return new Set(CONTROLLED_BATCH_OVERRIDE_FIELDS.filter((name) => (
        mode === "trio" || !name.startsWith("character_c_")
      )));
    };
    const emptyControlledBatchOverrides = () => Object.fromEntries(
      CONTROLLED_BATCH_OVERRIDE_FIELDS.map((name) => [name, null]),
    );
    const overrideToggle = (row, name) => row.querySelector(
      `[data-batch-override-toggle="${name}"]`,
    );
    const renderBatchOverrideControls = (row) => {
      const activeFields = activeControlledOverrideFields();
      const section = row.querySelector("[data-batch-controlled-overrides]");
      if (section instanceof HTMLElement) section.hidden = activeFields.size === 0;
      row.querySelectorAll("[data-batch-trio-only]").forEach((node) => {
        if (node instanceof HTMLElement) node.hidden = activeCompositionMode() !== "trio";
      });
      CONTROLLED_BATCH_OVERRIDE_FIELDS.forEach((name) => {
        const control = field(row, name);
        const toggle = overrideToggle(row, name);
        const active = activeFields.has(name);
        const enabled = active && toggle instanceof HTMLInputElement && toggle.checked;
        if (toggle instanceof HTMLInputElement) toggle.disabled = !active;
        if (control instanceof HTMLTextAreaElement) control.disabled = !enabled;
        const picker = row.querySelector(`[data-batch-wildcard-target="${name}"]`);
        if (picker instanceof HTMLSelectElement) picker.disabled = !active;
      });
    };

    const readRow = (row) => {
      const seedInput = field(row, "seed");
      const orientation = field(row, "orientation").value;
      const defaultWidth = integerValue(widthInput?.value, 0);
      const defaultHeight = integerValue(heightInput?.value, 0);
      const shortSide = Math.min(defaultWidth, defaultHeight);
      const longSide = Math.max(defaultWidth, defaultHeight);
      const dimensions = orientation === "portrait"
        ? { width: shortSide, height: longSide }
        : orientation === "landscape"
          ? { width: longSide, height: shortSide }
          : { width: null, height: null };
      const activeFields = activeControlledOverrideFields();
      const controlledOverrides = Object.fromEntries(
        CONTROLLED_BATCH_OVERRIDE_FIELDS.map((name) => {
          const toggle = overrideToggle(row, name);
          return [
            name,
            activeFields.has(name) && toggle instanceof HTMLInputElement && toggle.checked
              ? field(row, name).value
              : null,
          ];
        }),
      );
      return {
        name: field(row, "name").value.trim(),
        image_count: integerValue(field(row, "image_count").value, 0),
        prompt: field(row, "prompt").value,
        // An empty negative prompt explicitly disables the shared negative prompt.
        negative_prompt: field(row, "negative_prompt").value,
        detailer_prompt: optionalText(field(row, "detailer_prompt").value),
        detailer_negative_prompt: optionalText(field(row, "detailer_negative_prompt").value),
        ...controlledOverrides,
        // Keep the decimal text exact; valid backend seeds extend beyond JS's safe integer range.
        seed: seedInput.value.trim() === "" ? null : seedInput.value.trim(),
        ...dimensions,
      };
    };

    const batchRows = () => Array.from(list.querySelectorAll("[data-batch-row]"));
    const clearBatchSeedOverrides = () => {
      batchRows().forEach((row) => {
        const seedInput = field(row, "seed");
        if (seedInput instanceof HTMLInputElement) seedInput.value = "";
      });
    };
    const wildcardPattern = /__([a-z0-9]+(?:[._/-][a-z0-9]+)*)__/g;
    const knownWildcards = new Set(
      Array.from(template.content.querySelectorAll("[data-batch-wildcard] option")).flatMap(
        (option) => {
          const match = /^__([a-z0-9]+(?:[._/-][a-z0-9]+)*)__$/.exec(option.value);
          return match ? [match[1]] : [];
        },
      ),
    );
    const firstWildcardPattern = /__([a-z0-9]+(?:[._/-][a-z0-9]+)*)__/;

    const promptForSequenceWildcard = (wildcard) => {
      const token = `__${wildcard}__`;
      const startingPrompt = defaultPrompt ? defaultPrompt.value : "";
      if (firstWildcardPattern.test(startingPrompt)) {
        return startingPrompt.replace(firstWildcardPattern, token);
      }
      return [startingPrompt.trim(), token].filter(Boolean).join(", ");
    };

    const parseBatchSequence = () => {
      if (!(batchSequenceInput instanceof HTMLTextAreaElement)) return [];
      const lines = batchSequenceInput.value
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter(Boolean);
      if (lines.length === 0) throw new Error("Enter at least one wildcard batch.");
      if (lines.length > 50) throw new Error("A queue can contain at most 50 batches.");

      const labelCounts = new Map();
      return lines.map((line, index) => {
        const parts = line.split(/\s+/);
        if (parts.length !== 2) {
          throw new Error(`Line ${index + 1} must use: image-count wildcard-name.`);
        }
        const imageCount = /^[1-9][0-9]*$/.test(parts[0])
          ? integerValue(parts[0], 0)
          : 0;
        const wildcard = parts[1];
        if (imageCount < 1 || imageCount > 80_000) {
          throw new Error(`Line ${index + 1} image count must be between 1 and 80,000.`);
        }
        if (!knownWildcards.has(wildcard)) {
          throw new Error(`Line ${index + 1} uses unknown wildcard __${wildcard}__.`);
        }
        const occurrence = (labelCounts.get(wildcard) || 0) + 1;
        labelCounts.set(wildcard, occurrence);
        return {
          name: occurrence === 1 ? wildcard : `${wildcard} ${occurrence}`,
          image_count: imageCount,
          prompt: promptForSequenceWildcard(wildcard),
          negative_prompt: defaultNegative ? defaultNegative.value : "",
          detailer_prompt: null,
          detailer_negative_prompt: null,
          ...emptyControlledBatchOverrides(),
          seed: null,
          width: null,
          height: null,
        };
      });
    };

    const nextUniqueName = (preferred, ignoredRow = null) => {
      const used = new Set(
        batchRows()
          .filter((row) => row !== ignoredRow)
          .map((row) => field(row, "name").value.trim().toLowerCase())
          .filter(Boolean),
      );
      const base = preferred.trim() || "Batch";
      if (!used.has(base.toLowerCase())) return base;
      let suffix = 2;
      while (used.has(`${base} ${suffix}`.toLowerCase())) suffix += 1;
      return `${base} ${suffix}`;
    };

    const newBatchDefaults = () => ({
      name: nextUniqueName(`Batch ${batchRows().length + 1}`),
      image_count: Math.max(1, integerValue(outputsPerJob && outputsPerJob.value, 4)),
      prompt: defaultPrompt ? defaultPrompt.value : "",
      negative_prompt: defaultNegative ? defaultNegative.value : "",
      detailer_prompt: null,
      detailer_negative_prompt: null,
      ...emptyControlledBatchOverrides(),
      seed: null,
      width: null,
      height: null,
    });

    const syncExperimentTopPromptsFromFirstBatch = () => {
      if (!experimentLabMode) return;
      const first = batchRows()[0];
      if (!first) return;
      if (defaultPrompt instanceof HTMLTextAreaElement) {
        defaultPrompt.value = field(first, "prompt").value;
        previousDefaultPrompt = defaultPrompt.value;
      }
      if (defaultNegative instanceof HTMLTextAreaElement) {
        defaultNegative.value = field(first, "negative_prompt").value;
        previousDefaultNegative = defaultNegative.value;
      }
    };

    const addBatch = (batch, before = null, deferUpdate = false) => {
      const fragment = template.content.cloneNode(true);
      const row = fragment.querySelector("[data-batch-row]");
      field(row, "name").value = batch.name || nextUniqueName("Batch");
      field(row, "image_count").value = Math.max(1, integerValue(batch.image_count, 1));
      field(row, "prompt").value = batch.prompt || "";
      field(row, "negative_prompt").value = batch.negative_prompt
        ?? (defaultNegative ? defaultNegative.value : "");
      field(row, "detailer_prompt").value = batch.detailer_prompt ?? "";
      field(row, "detailer_negative_prompt").value = batch.detailer_negative_prompt ?? "";
      CONTROLLED_BATCH_OVERRIDE_FIELDS.forEach((name) => {
        field(row, name).value = batch[name] ?? "";
        const toggle = overrideToggle(row, name);
        if (toggle instanceof HTMLInputElement) {
          toggle.checked = batch[name] !== null && typeof batch[name] !== "undefined";
        }
      });
      field(row, "seed").value = batch.seed ?? "";
      const orientation = field(row, "orientation");
      orientation.value = batch.width !== null && batch.height !== null
        ? (batch.width < batch.height ? "portrait" : batch.width > batch.height ? "landscape" : "inherit")
        : "inherit";
      list.insertBefore(fragment, before);
      renderBatchOverrideControls(row);
      if (!deferUpdate) updateBuilder();
      return row;
    };

    const replaceBatchPlan = (requested) => {
      const batches = normalizeAutomationPresetBatchPlan(requested);
      if (!batches) return false;
      removedBatch = null;
      list.replaceChildren();
      lastPrompt = null;
      batches.forEach((batch, index) => {
        const row = addBatch(batch, null, true);
        const collapsed = index > 0;
        row.classList.toggle("is-collapsed", collapsed);
        const collapseButton = row.querySelector('[data-batch-action="collapse"]');
        if (collapseButton) {
          collapseButton.setAttribute("aria-expanded", String(!collapsed));
          collapseButton.textContent = collapsed ? "Expand" : "Collapse";
        }
      });
      if (collapseAllButton instanceof HTMLButtonElement) {
        collapseAllButton.textContent = "Collapse all";
      }
      syncExperimentTopPromptsFromFirstBatch();
      updateBuilder();
      return true;
    };

    const unknownWildcardNames = (value) => Array.from(
      new Set(
        Array.from(String(value).matchAll(wildcardPattern), (match) => match[1])
          .filter((name) => !knownWildcards.has(name)),
      ),
    );

    const applyWildcardValidity = (control) => {
      if (!(control instanceof HTMLInputElement)
          && !(control instanceof HTMLTextAreaElement)) return false;
      const unknownWildcards = unknownWildcardNames(control.value);
      control.setCustomValidity(
        unknownWildcards.length > 0
          ? `Unknown wildcard: ${unknownWildcards.map((name) => `__${name}__`).join(", ")}.`
          : "",
      );
      return unknownWildcards.length > 0;
    };

    const rowWarnings = new WeakMap();
    const setBatchValidity = (rows = batchRows(), changed = null) => {
      const names = new Map();
      const activeFields = activeControlledOverrideFields();
      let hasUnknownWildcard = false;
      [defaultPrompt, defaultNegative, defaultDetailer, defaultDetailerNegative].forEach((control) => {
        hasUnknownWildcard = applyWildcardValidity(control) || hasUnknownWildcard;
      });
      form.querySelectorAll("[data-wildcard-aware]").forEach((control) => {
        const active = !control.disabled && (
          !CONTROLLED_BATCH_OVERRIDE_FIELDS.includes(control.name)
          || activeFields.has(control.name)
        );
        if (!active) {
          control.setCustomValidity("");
          return;
        }
        hasUnknownWildcard = applyWildcardValidity(control) || hasUnknownWildcard;
      });
      rows.forEach((row) => {
        const nameInput = field(row, "name");
        const key = nameInput.value.trim().toLowerCase();
        const duplicate = key && names.has(key);
        nameInput.setCustomValidity(duplicate ? "Batch labels must be unique." : "");
        if (key && !duplicate) names.set(key, row);
        if (changed && changed !== row && rowWarnings.has(row)) {
          hasUnknownWildcard = rowWarnings.get(row) || hasUnknownWildcard;
          return;
        }
        let invalid = false;
        const wildcardFields = [
          "prompt",
          "negative_prompt",
          "detailer_prompt",
          "detailer_negative_prompt",
          ...Array.from(activeFields).filter((name) => {
            const toggle = overrideToggle(row, name);
            return toggle instanceof HTMLInputElement && toggle.checked;
          }),
        ];
        wildcardFields
          .forEach((name) => {
            invalid = applyWildcardValidity(field(row, name)) || invalid;
          });
        rowWarnings.set(row, invalid);
        hasUnknownWildcard = invalid || hasUnknownWildcard;
        CONTROLLED_BATCH_OVERRIDE_FIELDS
          .filter((name) => !wildcardFields.includes(name))
          .forEach((name) => field(row, name).setCustomValidity(""));
      });
      let invalidDetailerSize = false;
      if (detailerGuideSize instanceof HTMLInputElement
          && detailerMaxSize instanceof HTMLInputElement) {
        const guideSize = integerValue(detailerGuideSize.value);
        const maxSize = integerValue(detailerMaxSize.value);
        invalidDetailerSize = guideSize > 0 && maxSize > 0 && maxSize < guideSize;
        detailerMaxSize.setCustomValidity(
          invalidDetailerSize
            ? "Face maximum size must be at least the face guide size."
            : "",
        );
      }
      return { hasUnknownWildcard, invalidDetailerSize };
    };

    // Narrow the hot path to a single row while typing. Structural, inherited
    // and preset changes refresh everything. Submission always reads the DOM.
    const rowPlans = new WeakMap();
    const updateBuilder = (event) => {
      if (form.dataset.applyingAutomationProfile === "true") return;
      const changed = event?.type === "input" && event.currentTarget === list
        ? event.target.closest("[data-batch-row]") : null;
      const rows = batchRows();
      const plan = [];
      const requestedPerJob = Math.max(
        1,
        integerValue(outputsPerJob && outputsPerJob.value, 1),
      );
      const perJob = Math.min(requestedPerJob, signedOutputsPerJobCap);
      let totalImages = 0;
      let totalJobs = 0;
      rows.forEach((row, index) => {
        const reuse = changed && changed !== row && rowPlans.has(row);
        if (!reuse) {
          renderBatchOverrideControls(row);
          rowPlans.set(row, readRow(row));
        }
        const dimensions = rowPlans.get(row);
        plan.push(dimensions);
        const imageCount = Math.max(0, dimensions.image_count);
        const name = dimensions.name || `Batch ${index + 1}`;
        totalImages += imageCount;
        totalJobs += Math.ceil(imageCount / perJob);
        if (reuse) return;
        row.querySelector("[data-batch-number]").textContent = `Batch ${index + 1}`;
        row.querySelector("[data-batch-heading]").textContent = name;
        const wildcardNames = [
          "prompt",
          "negative_prompt",
          ...Array.from(activeControlledOverrideFields()).filter((name) => {
            const toggle = overrideToggle(row, name);
            return toggle instanceof HTMLInputElement && toggle.checked;
          }),
        ].flatMap((promptField) =>
          Array.from(
            field(row, promptField).value.matchAll(wildcardPattern),
            (match) => match[1],
          ));
        const uniqueWildcards = Array.from(new Set(wildcardNames));
        const meta = row.querySelector("[data-batch-meta]");
        const wildcardSummary = row.querySelector("[data-batch-wildcard-summary]");
        const jobs = Math.ceil(imageCount / perJob);
        const effectiveWidth = dimensions.width ?? integerValue(widthInput?.value, 0);
        const effectiveHeight = dimensions.height ?? integerValue(heightInput?.value, 0);
        if (meta) {
          meta.textContent = `${imageCount.toLocaleString()} images · ${jobs.toLocaleString()} GPU job${jobs === 1 ? "" : "s"} · ${effectiveWidth}×${effectiveHeight} · ${uniqueWildcards.length} wildcard${uniqueWildcards.length === 1 ? "" : "s"}`;
        }
        if (wildcardSummary) {
          wildcardSummary.replaceChildren(
            ...uniqueWildcards.map((wildcard) => {
              const chip = document.createElement("span");
              const known = knownWildcards.has(wildcard);
              chip.className = `batch-wildcard-chip${known ? "" : " invalid"}`;
              chip.textContent = `__${wildcard}__`;
              if (!known) chip.title = "This wildcard library does not exist.";
              return chip;
            }),
          );
          wildcardSummary.hidden = uniqueWildcards.length === 0;
        }
        row.querySelector('[data-batch-action="up"]').disabled = index === 0;
        row.querySelector('[data-batch-action="down"]').disabled = index === rows.length - 1;
        row.querySelector('[data-batch-action="remove"]').disabled = rows.length === 1;
      });
      const finalSetSize = Math.min(totalImages, maximumFinalSetSize);
      if (plannedJobCount) plannedJobCount.value = Math.max(1, totalJobs);
      addButtons.forEach((button) => { button.disabled = rows.length >= 50; });
      if (undoRemove) {
        undoRemove.hidden = !removedBatch;
        undoRemove.disabled = rows.length >= 50;
      }
      planData.value = JSON.stringify(plan);

      const batchesSummary = document.querySelector("#summary-batches");
      const imagesSummary = document.querySelector("#summary-images");
      const jobsSummary = document.querySelector("#summary-jobs");
      const targetSummary = document.querySelector("#summary-target");
      const queueSummaries = document.querySelectorAll("[data-queue-summary]");
      const mobileImageSummaries = document.querySelectorAll("[data-mobile-summary-images]");
      const mobileJobSummaries = document.querySelectorAll("[data-mobile-summary-jobs]");
      const mobileTargetSummaries = document.querySelectorAll("[data-mobile-summary-target]");
      const note = document.querySelector("#summary-note");
      if (batchesSummary) batchesSummary.textContent = String(rows.length);
      if (imagesSummary) imagesSummary.textContent = totalImages.toLocaleString();
      if (jobsSummary) jobsSummary.textContent = totalJobs.toLocaleString();
      if (targetSummary) targetSummary.textContent = finalSetSize.toLocaleString();
      queueSummaries.forEach((item) => {
        item.textContent = `${rows.length.toLocaleString()} batch${rows.length === 1 ? "" : "es"} · ${totalImages.toLocaleString()} images`;
      });
      mobileImageSummaries.forEach((item) => { item.textContent = totalImages.toLocaleString(); });
      mobileJobSummaries.forEach((item) => { item.textContent = totalJobs.toLocaleString(); });
      mobileTargetSummaries.forEach((item) => {
        item.textContent = finalSetSize.toLocaleString();
      });

      const validity = setBatchValidity(rows, changed);
      const unknownWildcard = validity.hasUnknownWildcard;
      const missingPrompt = plan.some((batch) => !batch.prompt.trim());
      const tooManyJobs = totalJobs > maximumProviderJobs;
      if (note) {
        if (missingPrompt) {
          note.textContent = "Every batch needs a prompt structure before this run can start.";
          note.className = "summary-note warning";
        } else if (unknownWildcard) {
          note.textContent = "Fix the unknown wildcard highlighted in a prompt field.";
          note.className = "summary-note warning";
        } else if (tooManyJobs) {
          note.textContent = `Reduce the queue to ${maximumProviderJobs.toLocaleString()} GPU jobs or fewer.`;
          note.className = "summary-note warning";
        } else if (validity.invalidDetailerSize) {
          note.textContent = "Face maximum size must be at least the guide size.";
          note.className = "summary-note warning";
        } else {
          const chunkingNote = requestedPerJob > perJob
            ? ` Provider jobs are safely split at ${perJob} images each; your batch sizes are unchanged.`
            : "";
          note.textContent = `${totalImages.toLocaleString()} images will run as ${totalJobs.toLocaleString()} efficient GPU jobs.${chunkingNote}`;
          note.className = "summary-note ready";
        }
      }
      submitButtons.forEach((button) => {
        button.disabled = serverDisabled
          || missingPrompt
          || unknownWildcard
          || tooManyJobs
          || validity.invalidDetailerSize
          || totalImages < 1;
      });
      form.dispatchEvent(new CustomEvent("gen-automation:builder-updated", {
        detail: {editingBatch: Boolean(changed), plan: plan.map(({name, image_count}) => ({name, image_count}))},
      }));
    };

    let initialBatches = [];
    if (planData.value.trim()) {
      try {
        const parsed = JSON.parse(planData.value);
        if (Array.isArray(parsed)) initialBatches = parsed.slice(0, 50);
      } catch (_error) {
        initialBatches = [];
      }
    }
    if (initialBatches.length === 0) {
      const perJob = Math.max(1, integerValue(outputsPerJob && outputsPerJob.value, 1));
      const jobs = Math.max(1, integerValue(plannedJobCount && plannedJobCount.value, 1));
      initialBatches = [{
        name: "Batch 1",
        image_count: perJob * jobs,
        prompt: defaultPrompt ? defaultPrompt.value : "",
        negative_prompt: defaultNegative ? defaultNegative.value : "",
        detailer_prompt: null,
        detailer_negative_prompt: null,
        ...emptyControlledBatchOverrides(),
        seed: null,
        width: null,
        height: null,
      }];
    }
    initialBatches.forEach((batch, index) => {
      const row = addBatch(batch, null, true);
      if (initialBatches.length > 1 && index > 0) {
        row.classList.add("is-collapsed");
        const collapseButton = row.querySelector('[data-batch-action="collapse"]');
        if (collapseButton) {
          collapseButton.setAttribute("aria-expanded", "false");
          collapseButton.textContent = "Expand";
        }
      }
    });
    // Experiment remixes used to persist the selected image's materialized seed in both
    // the shared field and the batch override. A visible -1 must mean random per image,
    // including when an older browser draft still contains that hidden fixed override.
    if (experimentLabMode
        && defaultSeed instanceof HTMLInputElement
        && defaultSeed.value.trim() === "-1") clearBatchSeedOverrides();
    syncExperimentTopPromptsFromFirstBatch();

    form.addEventListener("gen-automation:replace-batch-plan", (event) => {
      if (!(event instanceof CustomEvent)
          || !event.detail || typeof event.detail !== "object") return;
      event.detail.replaced = replaceBatchPlan(event.detail.batch_plan);
    });
    form.addEventListener("gen-automation:refresh-batch-plan", updateBuilder);
    form.addEventListener("gen-automation:profile-changed", updateBuilder);
    form.addEventListener("input", (event) => {
      if (event.target === defaultSeed
          && defaultSeed instanceof HTMLInputElement
          && defaultSeed.value.trim() === "-1") {
        clearBatchSeedOverrides();
        updateBuilder();
        return;
      }
      if (event.target instanceof HTMLTextAreaElement
          && event.target.matches("[data-wildcard-aware]")) updateBuilder();
      if (event.target === widthInput || event.target === heightInput) updateBuilder();
    });

    if (batchSequenceApply instanceof HTMLButtonElement
        && batchSequenceInput instanceof HTMLTextAreaElement) {
      const buildSequence = (append) => {
        try {
          const batches = parseBatchSequence();
          if (append && batchRows().length + batches.length > 50) {
            throw new Error("This would exceed 50 batches. Your current plan is unchanged.");
          }
          if (!append) {
            list.replaceChildren();
            removedBatch = null;
            lastPrompt = null;
          }
          batches.forEach((batch) => {
            if (append) batch.name = nextUniqueName(batch.name);
            const row = addBatch(batch, null, true);
            row.classList.add("is-collapsed");
            const collapseButton = row.querySelector('[data-batch-action="collapse"]');
            if (collapseButton) {
              collapseButton.setAttribute("aria-expanded", "false");
              collapseButton.textContent = "Expand";
            }
          });
          if (collapseAllButton instanceof HTMLButtonElement) {
            collapseAllButton.textContent = batchRows().every(row => row.classList.contains("is-collapsed"))
              ? "Expand all" : "Collapse all";
          }
          updateBuilder();
          if (batchSequenceStatus instanceof HTMLOutputElement) {
            const total = batches.reduce((sum, batch) => sum + batch.image_count, 0);
            batchSequenceStatus.classList.remove("error");
            batchSequenceStatus.textContent = `${append ? "Appended" : "Built"} ${batches.length} batches · ${total.toLocaleString()} images in this draft.`;
          }
        } catch (error) {
          if (batchSequenceStatus instanceof HTMLOutputElement) {
            batchSequenceStatus.classList.add("error");
            batchSequenceStatus.textContent = error instanceof Error
              ? error.message
              : "The wildcard batch list is invalid.";
          }
          batchSequenceInput.focus();
        }
      };
      batchSequenceApply.addEventListener("click", () => buildSequence(false));
      batchSequenceAppend?.addEventListener("click", () => buildSequence(true));
    }

    undoRemove?.addEventListener("click", () => {
      if (!removedBatch || batchRows().length >= 50) return;
      const {row, next} = removedBatch;
      list.insertBefore(row, next?.parentElement === list ? next : null);
      removedBatch = null;
      syncExperimentTopPromptsFromFirstBatch();
      updateBuilder();
      row.scrollIntoView({block: "nearest"});
    });

    addButtons.forEach((button) => button.addEventListener("click", () => {
      const row = addBatch(newBatchDefaults());
      field(row, "name").focus();
      row.scrollIntoView({ behavior: "smooth", block: "center" });
    }));

    if (collapseAllButton instanceof HTMLButtonElement) {
      collapseAllButton.addEventListener("click", () => {
        const rows = batchRows();
        const collapse = rows.some((row) => !row.classList.contains("is-collapsed"));
        rows.forEach((row) => {
          row.classList.toggle("is-collapsed", collapse);
          const button = row.querySelector('[data-batch-action="collapse"]');
          if (button) {
            button.setAttribute("aria-expanded", String(!collapse));
            button.textContent = collapse ? "Expand" : "Collapse";
          }
        });
        collapseAllButton.textContent = collapse ? "Expand all" : "Collapse all";
      });
    }

    list.addEventListener("change", (event) => {
      const row = event.target.closest("[data-batch-row]");
      if (!row) return;
      if (event.target.matches("[data-batch-override-toggle]")) {
        renderBatchOverrideControls(row);
        updateBuilder();
        return;
      }
      if (event.target.matches("[data-batch-wildcard]")) {
        const token = event.target.value;
        if (!token) return;
        const targetName = event.target.dataset.batchWildcardTarget || "prompt";
        const toggle = overrideToggle(row, targetName);
        if (toggle instanceof HTMLInputElement && !toggle.disabled) toggle.checked = true;
        renderBatchOverrideControls(row);
        insertPromptToken(field(row, targetName), token);
        event.target.value = "";
        return;
      }
      if (event.target.matches('[data-batch-field="orientation"]')) updateBuilder();
    });

    list.addEventListener("focusin", (event) => {
      if (event.target.matches(
        '[data-batch-field="prompt"], [data-batch-field="negative_prompt"]',
      )) lastPrompt = event.target;
    });

    list.addEventListener("input", (event) => {
      if (!experimentLabMode || event.target.closest("[data-batch-row]") !== batchRows()[0]) {
        return;
      }
      if (event.target.matches('[data-batch-field="prompt"], [data-batch-field="negative_prompt"]')) {
        syncExperimentTopPromptsFromFirstBatch();
      }
    });
    list.addEventListener("input", updateBuilder);
    list.addEventListener("click", (event) => {
      const button = event.target.closest("[data-batch-action]");
      if (!button) return;
      const row = button.closest("[data-batch-row]");
      const action = button.dataset.batchAction;
      if (action === "up" && row.previousElementSibling) {
        list.insertBefore(row, row.previousElementSibling);
      } else if (action === "down" && row.nextElementSibling) {
        list.insertBefore(row.nextElementSibling, row);
      } else if (action === "remove" && batchRows().length > 1) {
        const replacement = row.nextElementSibling || row.previousElementSibling;
        const removedLastPrompt = Boolean(lastPrompt && row.contains(lastPrompt));
        removedBatch = {row, next: row.nextElementSibling};
        row.remove();
        if (removedLastPrompt) lastPrompt = replacement ? field(replacement, "prompt") : null;
      } else if (action === "duplicate") {
        const copy = readRow(row);
        copy.name = nextUniqueName(`${copy.name || "Batch"} copy`);
        const duplicate = addBatch(copy, row.nextElementSibling, true);
        field(duplicate, "name").focus();
      } else if (action === "collapse") {
        const collapsed = row.classList.toggle("is-collapsed");
        button.setAttribute("aria-expanded", String(!collapsed));
        button.textContent = collapsed ? "Expand" : "Collapse";
      }
      syncExperimentTopPromptsFromFirstBatch();
      updateBuilder();
    });

    form.querySelectorAll("[data-wildcard-token]").forEach((button) => {
      button.addEventListener("click", () => {
        const target = lastPrompt || field(batchRows()[0], "prompt");
        insertPromptToken(target, button.dataset.wildcardToken);
      });
    });

    outputsPerJob && outputsPerJob.addEventListener("input", updateBuilder);
    [defaultDetailer, defaultDetailerNegative].forEach((control) => {
      if (control instanceof HTMLTextAreaElement) control.addEventListener("input", updateBuilder);
    });
    [detailerGuideSize, detailerMaxSize].forEach((control) => {
      if (control instanceof HTMLInputElement) control.addEventListener("input", updateBuilder);
    });
    if (randomSeedButton instanceof HTMLButtonElement && defaultSeed instanceof HTMLInputElement) {
      randomSeedButton.addEventListener("click", () => {
        const values = new Uint32Array(2);
        window.crypto.getRandomValues(values);
        const seed = ((BigInt(values[0] & 0x7fffffff) << 32n) | BigInt(values[1])).toString();
        defaultSeed.value = seed;
        defaultSeed.dispatchEvent(new Event("input", { bubbles: true }));
        defaultSeed.focus();
      });
    }
    if (randomEachSeedButton instanceof HTMLButtonElement
        && defaultSeed instanceof HTMLInputElement) {
      randomEachSeedButton.addEventListener("click", () => {
        defaultSeed.value = "-1";
        defaultSeed.dispatchEvent(new Event("input", { bubbles: true }));
        defaultSeed.focus();
      });
    }
    defaultPrompt && defaultPrompt.addEventListener("input", () => {
      if (form.dataset.applyingAutomationProfile === "true") {
        previousDefaultPrompt = defaultPrompt.value;
        return;
      }
      const rows = batchRows();
      (experimentLabMode ? rows.slice(0, 1) : rows).forEach((row) => {
        const prompt = field(row, "prompt");
        if (experimentLabMode) {
          prompt.value = defaultPrompt.value;
          return;
        }
        if (prompt.value === previousDefaultPrompt) prompt.value = defaultPrompt.value;
      });
      previousDefaultPrompt = defaultPrompt.value;
      updateBuilder();
    });
    defaultNegative && defaultNegative.addEventListener("input", () => {
      if (form.dataset.applyingAutomationProfile === "true") {
        previousDefaultNegative = defaultNegative.value;
        return;
      }
      const rows = batchRows();
      (experimentLabMode ? rows.slice(0, 1) : rows).forEach((row) => {
        const negativePrompt = field(row, "negative_prompt");
        if (experimentLabMode) {
          negativePrompt.value = defaultNegative.value;
          return;
        }
        if (negativePrompt.value === previousDefaultNegative) {
          negativePrompt.value = defaultNegative.value;
        }
      });
      previousDefaultNegative = defaultNegative.value;
      updateBuilder();
    });
    if (automaticSlug && titleInput && slugInput) {
      slugInput.value = automaticExperimentSlug(titleInput.value, submissionId);
    }
    titleInput && titleInput.addEventListener("input", () => {
      if (slugInput && (automaticSlug || !slugWasEdited)) {
        slugInput.value = automaticSlug
          ? automaticExperimentSlug(titleInput.value, submissionId)
          : slugify(titleInput.value);
      }
    });
    slugInput && slugInput.addEventListener("input", () => {
      if (!automaticSlug) slugWasEdited = Boolean(slugInput.value.trim());
    });
    form.addEventListener("submit", () => {
      if (automaticSlug && titleInput && slugInput) {
        slugInput.value = automaticExperimentSlug(titleInput.value, submissionId);
      }
    });

    form.addEventListener("invalid", (event) => {
      let disclosure = event.target.closest("details");
      while (disclosure) {
        disclosure.open = true;
        disclosure = disclosure.parentElement?.closest("details") || null;
      }
      const row = event.target.closest("[data-batch-row]");
      if (row && row.classList.contains("is-collapsed")) {
        row.classList.remove("is-collapsed");
        const collapseButton = row.querySelector('[data-batch-action="collapse"]');
        if (collapseButton) {
          collapseButton.setAttribute("aria-expanded", "true");
          collapseButton.textContent = "Collapse";
        }
      }
      window.requestAnimationFrame(() => event.target.scrollIntoView({ block: "center" }));
    }, true);

    form.addEventListener("submit", (event) => {
      setBatchValidity();
      const plan = batchRows().map(readRow);
      if (defaultPrompt && !defaultPrompt.value.trim() && plan[0]) {
        defaultPrompt.value = plan[0].prompt;
      }
      if (!form.checkValidity()) {
        event.preventDefault();
        form.reportValidity();
        return;
      }
      try {
        const submissionId = namedControl(form, "submission_id");
        if (submissionId instanceof HTMLInputElement && submissionId.value) {
          window.sessionStorage.setItem(
            scopedAutomationDraftKey(AUTOMATION_DRAFT_SUBMISSION_KEY),
            submissionId.value,
          );
        }
      } catch (_error) {
        // Draft cleanup is optional; queueing must continue when storage is blocked.
      }
      planData.value = JSON.stringify(plan);
      if (plannedJobCount) {
        const perJob = Math.min(signedOutputsPerJobCap,
          Math.max(1, integerValue(outputsPerJob && outputsPerJob.value, 1)));
        plannedJobCount.value = plan.reduce(
          (total, batch) => total + Math.ceil(batch.image_count / perJob),
          0,
        );
      }
      submitButtons.forEach((button) => {
        button.disabled = true;
        button.textContent = "Freezing and queuing...";
      });
    });

    updateBuilder();
  }

  function initializeAutomationDraft() {
    const form = document.querySelector("[data-automation-form]");
    const planData = document.querySelector("#batch-plan-data");
    const status = document.querySelector("[data-automation-draft-status]");
    const clearButton = document.querySelector("[data-automation-draft-clear]");
    if (!form || !(planData instanceof HTMLTextAreaElement)) return;
    let timer = null;

    const setStatus = (message, tone = "") => {
      if (!(status instanceof HTMLElement)) return;
      status.textContent = message;
      status.className = `automation-draft-status${tone ? ` ${tone}` : ""}`;
    };

    const save = () => {
      timer = null;
      try {
        const batchPlan = JSON.parse(planData.value || "[]");
        if (!Array.isArray(batchPlan)) throw new Error("invalid batch plan");
        const title = namedControl(form, "title");
        const slug = namedControl(form, "slug");
        const seed = namedControl(form, "seed");
        const submissionId = namedControl(form, "submission_id");
        window.localStorage.setItem(scopedAutomationDraftKey(AUTOMATION_DRAFT_STORAGE_KEY), JSON.stringify({
          schema_version: 1,
          saved_at: new Date().toISOString(),
          title: title instanceof HTMLInputElement ? title.value : "",
          slug: slug instanceof HTMLInputElement ? slug.value : "",
          seed: seed instanceof HTMLInputElement ? seed.value : "",
          submission_id: submissionId instanceof HTMLInputElement ? submissionId.value : "",
          profile: collectAutomationProfile(form),
          batch_plan: batchPlan.slice(0, 50),
        }));
        setStatus("Draft saved on this device.", "success");
      } catch (_error) {
        setStatus("Draft could not be saved in this browser.", "warning");
      }
    };

    const schedule = () => {
      if (timer !== null) window.clearTimeout(timer);
      setStatus("Saving draft...");
      timer = window.setTimeout(save, 500);
    };

    const flush = () => {
      if (timer !== null) window.clearTimeout(timer);
      timer = null;
      save();
    };

    form.addEventListener("input", schedule);
    form.addEventListener("change", schedule);
    form.addEventListener("gen-automation:builder-updated", schedule);
    form.addEventListener("gen-automation:profile-changed", schedule);
    // The status page preserves the submitted Experiment profile. Persist the
    // final form state synchronously so an immediate Queue click cannot retain
    // an older debounced draft after navigation.
    form.addEventListener("submit", flush);
    // A quick page switch can happen before the debounce timer fires.
    // Never resurrect a cleared or already submitted draft.
    window.addEventListener("pagehide", () => {
      if (timer !== null) flush();
    });
    if (form.dataset.automationDraftRestored === "true") {
      setStatus("Draft restored from this device.", "success");
    }

    if (clearButton instanceof HTMLButtonElement) {
      clearButton.addEventListener("click", () => {
        if (timer !== null) window.clearTimeout(timer);
        timer = null;
        try {
          window.localStorage.removeItem(scopedAutomationDraftKey(AUTOMATION_DRAFT_STORAGE_KEY));
          setStatus("Saved draft cleared; the current form is unchanged.", "success");
        } catch (_error) {
          setStatus("Draft storage is unavailable in this browser.", "warning");
        }
      });
    }
  }

  const clearAutomationDraftAfterQueue = () => {
    const progress = document.querySelector("[data-generation-progress]");
    if (!(progress instanceof HTMLElement)) return;
    const draftScope = progress.dataset.automationDraftScope || "automation";
    const submittedDraftId = progress.dataset.submittedDraftId || "";
    if (!submittedDraftId) return;
    try {
      const submissionKey = scopedAutomationDraftKey(AUTOMATION_DRAFT_SUBMISSION_KEY);
      if (window.sessionStorage.getItem(submissionKey) !== submittedDraftId) return;
      const draft = readStoredAutomationDraft();
      window.sessionStorage.removeItem(submissionKey);
      if (!draft || draft.submission_id !== submittedDraftId) return;
      if (draftScope === "experiment") {
        // Interactive tests deliberately reuse the expensive-to-rebuild profile and
        // batch plan. Clear only release identity so the next submission cannot
        // collide with the queued run or replay its idempotency key.
        window.localStorage.setItem(
          scopedAutomationDraftKey(AUTOMATION_DRAFT_STORAGE_KEY),
          JSON.stringify(experimentDraftForNextRun(draft)),
        );
      } else {
        window.localStorage.removeItem(scopedAutomationDraftKey(AUTOMATION_DRAFT_STORAGE_KEY));
      }
    } catch (_error) {
      // A private-browser storage failure does not affect the queued run.
    }
  };

  function initializeDeliveryProgress() {
    const panel = document.querySelector("[data-delivery-progress]");
    if (!(panel instanceof HTMLElement)) return;
    const progressUrl = panel.dataset.deliveryProgressUrl || "";
    if (!progressUrl.startsWith("/dashboard/")) return;

    const jobsComplete = panel.querySelector("[data-delivery-jobs-complete]");
    const fullOutputs = panel.querySelector("[data-delivery-full-outputs]");
    const xOutputs = panel.querySelector("[data-delivery-x-outputs]");
    const failures = panel.querySelector("[data-delivery-failures]");
    const activeJobs = panel.querySelector("[data-delivery-active-jobs]");
    const progress = panel.querySelector("[data-delivery-output-progress]");
    const progressLabel = panel.querySelector("[data-delivery-output-progress-label]");
    const outputStatus = panel.querySelector("[data-delivery-output-status]");
    const liveStatus = panel.querySelector("[data-delivery-live-status]");
    const archiveStatus = document.querySelector("[data-delivery-archive-status]");
    const archiveDetail = document.querySelector("[data-delivery-archive-detail]");
    const archiveCardStatus = document.querySelector("[data-delivery-archive-card-status]");
    const patreonCard = document.querySelector('[data-destination="patreon"]');
    const patreonStatus = patreonCard?.querySelector("[data-destination-status]");
    const patreonDetail = patreonCard?.querySelector("[data-destination-detail]");
    const xCard = document.querySelector('[data-destination="x"]');
    const xStatus = xCard?.querySelector("[data-destination-status]");
    const xDetail = xCard?.querySelector("[data-destination-detail]");
    const megaCard = document.querySelector('[data-destination="mega"]');
    const megaStatus = megaCard?.querySelector("[data-destination-status]");
    const megaDetail = megaCard?.querySelector("[data-destination-detail]");
    const megaProgressRegion = megaCard?.querySelector("[data-mega-progress-region]");
    const megaProgressLabel = megaCard?.querySelector("[data-mega-progress-label]");
    const megaProgress = megaCard?.querySelector("[data-mega-progress]");
    const megaRemoteRow = megaCard?.querySelector("[data-mega-remote-row]");
    const megaRemotePath = megaCard?.querySelector("[data-mega-remote-path]");
    const megaNextRetryRow = megaCard?.querySelector("[data-mega-next-retry-row]");
    const megaNextRetry = megaCard?.querySelector("[data-mega-next-retry]");
    const initialOutputState = panel.dataset.deliveryOutputState || "not_started";
    const initialXOutputsReady = panel.dataset.deliveryXOutputsReady === "true";
    const initialArchiveState = panel.dataset.deliveryArchiveState || "not_started";
    const initialPatreonState = patreonCard?.dataset.destinationState || "not_prepared";
    const initialXState = xCard?.dataset.destinationState || "not_prepared";
    const initialMegaState = megaCard?.dataset.destinationState || "not_prepared";
    let timer = null;
    let requestInFlight = false;
    let stopped = false;
    let reloadRequested = false;
    let consecutiveFailures = 0;
    const maxConsecutiveFailures = 6;

    const count = (value) => Math.max(0, integerValue(value, 0));
    const setText = (node, value) => {
      if (node instanceof HTMLElement) node.textContent = value;
    };
    const delayFor = (value, fallback = 3000) => Math.min(
      60000,
      Math.max(1000, integerValue(value, fallback)),
    );
    const schedule = (delay) => {
      if (timer !== null) window.clearTimeout(timer);
      timer = null;
      if (stopped || document.visibilityState === "hidden") return;
      timer = window.setTimeout(poll, delayFor(delay));
    };
    const reloadForNewControls = () => {
      if (reloadRequested) return;
      reloadRequested = true;
      stopped = true;
      if (timer !== null) window.clearTimeout(timer);
      window.requestAnimationFrame(() => {
        persistSamePageScroll();
        window.location.reload();
      });
    };
    const stopPolling = (message) => {
      stopped = true;
      if (timer !== null) window.clearTimeout(timer);
      timer = null;
      setText(liveStatus || megaDetail || archiveStatus || outputStatus, message);
    };
    const renderOutput = (output) => {
      const knownStates = ["not_started", "rendering", "ready", "failed", "stalled"];
      const state = knownStates.includes(output.state) ? output.state : "stalled";
      const succeeded = count(output.full_succeeded);
      const totalJobs = count(output.full_total_jobs);
      const failed = count(output.full_failed);
      const active = count(output.full_active_jobs);
      const readyFull = count(output.ready_full_outputs);
      const expectedFull = count(output.expected_full_outputs);
      const readyTeasers = count(output.ready_x_teasers);
      const expectedTeasers = count(output.expected_x_teasers);
      const fullOutputsReady = output.full_outputs_ready === true;

      setText(jobsComplete, `${succeeded} / ${totalJobs}`);
      setText(fullOutputs, `${readyFull} / ${expectedFull}`);
      setText(xOutputs, `${readyTeasers} / ${expectedTeasers}`);
      setText(failures, String(failed));
      setText(activeJobs, String(active));
      setText(progressLabel, `${succeeded} / ${totalJobs} jobs complete`);
      if (progress instanceof HTMLProgressElement) {
        progress.max = Math.max(1, totalJobs);
        progress.value = Math.min(succeeded, Math.max(1, totalJobs));
        progress.textContent = `${succeeded} / ${totalJobs}`;
      }

      if (state === "not_started") {
        setText(outputStatus, "Ready to prepare clean full-set copies.");
        setText(liveStatus, "Nothing is running until you choose Prepare clean full set.");
      } else if (state === "ready") {
        setText(outputStatus, "All clean publishing copies are ready.");
        setText(liveStatus, "Copy preparation finished. Loading the next controls once.");
      } else if (state === "failed") {
        setText(
          outputStatus,
          `Copy preparation stopped with ${failed} failed job${failed === 1 ? "" : "s"}.`,
        );
        setText(
          liveStatus,
          fullOutputsReady
            ? "The clean full set is ready; ZIP preparation continues independently."
            : "No jobs are active. Retry the clean full-set copies before ZIP completion.",
        );
      } else if (state === "stalled") {
        setText(outputStatus, "Copy preparation is stalled with no active jobs.");
        setText(
          liveStatus,
          fullOutputsReady
            ? "The clean full set is ready; ZIP preparation continues independently."
            : "Operator repair or a retry is required before ZIP completion.",
        );
      } else {
        setText(
          outputStatus,
          `Creating clean publishing copies in the background (${active} active).`,
        );
        setText(liveStatus, "Progress updates here without reloading the page.");
      }
      return state;
    };
    const renderArchive = (archive) => {
      const knownStates = ["not_started", "preparing", "ready", "failed"];
      const state = knownStates.includes(archive.state) ? archive.state : "failed";
      const partCount = count(archive.part_count);
      const serverDetail = typeof archive.detail === "string" ? archive.detail.trim() : "";
      if (archiveCardStatus instanceof HTMLElement) {
        archiveCardStatus.className = `status ${state}`;
        archiveCardStatus.textContent = state === "not_started"
          ? "not started"
          : state === "failed" ? "needs attention" : state;
      }
      if (state === "ready") {
        setText(
          archiveStatus,
          `${partCount} finished-set ZIP part${partCount === 1 ? " is" : "s are"} ready.`,
        );
        setText(archiveDetail, "Loading the download controls once.");
      } else if (state === "preparing") {
        setText(archiveStatus, "Creating ZIP parts in the background.");
        setText(
          archiveDetail,
          "The page remains usable while the clean archive is assembled.",
        );
      } else if (state === "failed") {
        setText(archiveStatus, "ZIP creation failed and no archive job is active.");
        setText(
          archiveDetail,
          serverDetail || "Use Retry ZIP preparation without changing any destination.",
        );
      } else {
        setText(archiveStatus, "ZIP creation has not started.");
        setText(
          archiveDetail,
          serverDetail || "Use Prepare ZIP download when you want a downloadable archive.",
        );
      }
      return state;
    };
    const renderMega = (mega) => {
      const knownStates = [
        "not_prepared", "queued", "running", "published", "failed", "retired",
      ];
      const state = knownStates.includes(mega.state) ? mega.state : "failed";
      const completed = count(mega.completed_items);
      const total = count(mega.total_items);
      const detail = typeof mega.detail === "string" ? mega.detail.trim() : "";
      const remotePath = typeof mega.remote_path === "string" ? mega.remote_path.trim() : "";

      if (megaStatus instanceof HTMLElement) {
        megaStatus.className = `status ${state}`;
        megaStatus.textContent = state === "not_prepared"
          ? "not started"
          : state === "published" ? "complete"
            : state === "failed" ? "needs attention"
              : state === "retired" ? "retired" : state.replaceAll("_", " ");
      }
      setText(megaDetail, detail || "MEGA delivery status is unavailable.");
      setText(megaProgressLabel, `${completed} / ${total} images uploaded`);
      if (megaProgress instanceof HTMLProgressElement) {
        megaProgress.max = Math.max(1, total);
        megaProgress.value = Math.min(completed, Math.max(1, total));
        megaProgress.textContent = `${completed} / ${total}`;
      }
      if (megaProgressRegion instanceof HTMLElement) megaProgressRegion.hidden = total < 1;
      setText(megaRemotePath, remotePath);
      if (megaRemoteRow instanceof HTMLElement) megaRemoteRow.hidden = !remotePath;
      const nextRetryValue = typeof mega.next_retry_at === "string"
        ? mega.next_retry_at.trim()
        : "";
      const nextRetryDate = new Date(nextRetryValue);
      const validNextRetry = nextRetryValue !== "" && !Number.isNaN(nextRetryDate.valueOf());
      if (megaNextRetry instanceof HTMLTimeElement) {
        megaNextRetry.dateTime = validNextRetry ? nextRetryValue : "";
        megaNextRetry.textContent = validNextRetry
          ? nextRetryDate.toLocaleString([], { dateStyle: "medium", timeStyle: "short" })
          : "";
      }
      if (megaNextRetryRow instanceof HTMLElement) megaNextRetryRow.hidden = !validNextRetry;
      return state;
    };
    const renderPublicationDestination = (destination, statusNode, detailNode) => {
      if (!isRecord(destination)) return null;
      const knownStates = [
        "not_prepared", "queued", "running", "ready", "published", "unknown", "failed",
      ];
      const state = knownStates.includes(destination.state) ? destination.state : "failed";
      const detail = typeof destination.detail === "string" ? destination.detail.trim() : "";
      if (statusNode instanceof HTMLElement) {
        statusNode.className = `status ${state}`;
        statusNode.textContent = state === "not_prepared"
          ? "not started"
          : state === "published" ? "complete"
            : state === "failed" ? "needs attention" : state.replaceAll("_", " ");
      }
      setText(detailNode, detail || "Destination status is unavailable.");
      return state;
    };
    const render = (payload) => {
      if (
        !isRecord(payload)
        || payload.schema !== "delivery-progress/v1"
        || !isRecord(payload.outputs)
        || !isRecord(payload.archive)
        || !isRecord(payload.mega)
      ) return null;
      const fullOutputsReady = payload.outputs.full_outputs_ready === true;
      const xOutputsReady = payload.outputs.x_outputs_ready === true;
      const outputState = renderOutput(payload.outputs);
      const archiveState = renderArchive(payload.archive);
      const megaState = renderMega(payload.mega);
      const states = {outputs: outputState, zip: archiveState, mega: megaState};
      document.querySelectorAll("[data-export-state]").forEach((label) => {
        const state = states[label.dataset.exportState];
        if (typeof state === "string") label.textContent = state.replaceAll("_", " ");
      });
      const patreonState = renderPublicationDestination(
        payload.patreon,
        patreonStatus,
        patreonDetail,
      );
      const xState = renderPublicationDestination(payload.x, xStatus, xDetail);
      const providerControlsChanged = (
        megaState !== initialMegaState
        && !["not_prepared", "queued", "running"].includes(megaState)
      ) || (
        patreonState !== null
        && patreonState !== initialPatreonState
        && !["not_prepared", "queued", "running"].includes(patreonState)
      ) || (
        xState !== null
        && xState !== initialXState
        && !["not_prepared", "queued", "running"].includes(xState)
      );
      if (
        (initialOutputState !== "ready" && outputState === "ready")
        || (initialOutputState !== "failed" && outputState === "failed")
        || (!initialXOutputsReady && xOutputsReady)
        || (initialArchiveState !== "ready" && archiveState === "ready")
        || (initialArchiveState !== "failed" && archiveState === "failed")
        || providerControlsChanged
      ) {
        reloadForNewControls();
        return { polling: false, delay: null };
      }
      return {
        polling: outputState === "rendering"
          || count(payload.outputs.active_jobs) > 0
          || archiveState === "preparing"
          || payload.mega.active === true
          || payload.patreon?.active === true
          || payload.x?.active === true,
        delay: payload.poll_after_ms,
      };
    };
    async function poll() {
      if (stopped || requestInFlight || document.visibilityState === "hidden") return;
      requestInFlight = true;
      try {
        const response = await fetch(progressUrl, {
          method: "GET",
          credentials: "same-origin",
          cache: "no-store",
          headers: { Accept: "application/json" },
        });
        if (response.redirected || response.status === 401 || response.status === 403) {
          stopPolling("Session expired; sign in again or reload this page.");
          return;
        }
        if (response.status === 404) {
          stopPolling("Live updates paused; reload this page to retry.");
          return;
        }
        if (!response.ok) throw new Error("delivery progress unavailable");
        const next = render(await response.json());
        if (!next) throw new Error("invalid delivery progress response");
        consecutiveFailures = 0;
        if (!reloadRequested && next.polling) schedule(next.delay);
        else if (!reloadRequested) stopped = true;
      } catch (_error) {
        consecutiveFailures += 1;
        if (consecutiveFailures >= maxConsecutiveFailures) {
          stopPolling("Live updates paused; reload this page to retry.");
          return;
        }
        setText(
          liveStatus || megaDetail || archiveStatus || outputStatus,
          "Network interrupted live progress; retrying without reloading the page.",
        );
        const backoff = Math.min(60000, 3000 * (2 ** Math.min(4, consecutiveFailures)));
        schedule(backoff);
      } finally {
        requestInFlight = false;
      }
    }

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && !stopped && !requestInFlight) schedule(250);
      else if (document.visibilityState === "hidden" && timer !== null) {
        window.clearTimeout(timer);
        timer = null;
      }
    });
    schedule(250);
  }

  function initializeDeliveryReauthentication() {
    const dialog = document.querySelector("[data-delivery-reauth-dialog]");
    const reauthenticationForm = document.querySelector("[data-delivery-reauth-form]");
    if (!(dialog instanceof HTMLDialogElement)
        || !(reauthenticationForm instanceof HTMLFormElement)
        || typeof dialog.showModal !== "function") return;

    const protectedForms = Array.from(
      document.querySelectorAll("form[data-requires-recent-auth]"),
    ).filter((form) => form instanceof HTMLFormElement);
    if (!protectedForms.length) return;

    const password = reauthenticationForm.querySelector("[data-delivery-reauth-password]");
    const totp = reauthenticationForm.querySelector("[data-delivery-reauth-totp]");
    const error = reauthenticationForm.querySelector("[data-delivery-reauth-error]");
    const cancel = reauthenticationForm.querySelector("[data-delivery-reauth-cancel]");
    const confirm = reauthenticationForm.querySelector("[data-delivery-reauth-submit]");
    if (!(password instanceof HTMLInputElement)
        || !(totp instanceof HTMLInputElement)
        || !(error instanceof HTMLElement)
        || !(cancel instanceof HTMLButtonElement)
        || !(confirm instanceof HTMLButtonElement)) return;

    let pendingForm = null;
    let pendingSubmitter = null;

    const clearCredentials = () => {
      password.value = "";
      totp.value = "";
    };
    const clearError = () => {
      error.hidden = true;
      error.textContent = "";
    };
    const resetPendingAction = () => {
      pendingForm = null;
      pendingSubmitter = null;
      clearCredentials();
      clearError();
    };
    const csrfTokenFor = (form) => {
      const control = form.querySelector('input[name="csrf_token"]');
      return control instanceof HTMLInputElement ? control.value : "";
    };
    const nativeSubmit = (form) => {
      HTMLFormElement.prototype.submit.call(form);
    };

    const sendAction = async (form, submitter = null) => {
      const body = new URLSearchParams();
      const formData = new FormData(form);
      for (const [name, value] of formData.entries()) {
        if (typeof value !== "string") {
          nativeSubmit(form);
          return;
        }
        body.append(name, value);
      }
      if (submitter instanceof HTMLButtonElement && submitter.name) {
        body.append(submitter.name, submitter.value);
      }

      form.setAttribute("aria-busy", "true");
      if (submitter instanceof HTMLButtonElement) submitter.disabled = true;
      try {
        const response = await fetch(form.action, {
          method: "POST",
          credentials: "same-origin",
          redirect: "follow",
          headers: {
            Accept: "text/html",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
          },
          body,
        });
        if (response.status === 401) {
          pendingForm = form;
          pendingSubmitter = submitter;
          clearCredentials();
          clearError();
          dialog.showModal();
          window.setTimeout(() => password.focus(), 0);
          return;
        }
        if (response.ok && response.redirected) {
          window.location.assign(response.url);
          return;
        }
        nativeSubmit(form);
      } catch (_error) {
        nativeSubmit(form);
      } finally {
        form.removeAttribute("aria-busy");
        if (submitter instanceof HTMLButtonElement) submitter.disabled = false;
      }
    };

    protectedForms.forEach((form) => {
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        const submitter = event.submitter instanceof HTMLButtonElement
          ? event.submitter
          : null;
        void sendAction(form, submitter);
      });
    });

    const cancelReauthentication = () => {
      resetPendingAction();
      if (dialog.open) dialog.close();
    };
    cancel.addEventListener("click", cancelReauthentication);
    dialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      cancelReauthentication();
    });

    reauthenticationForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!(pendingForm instanceof HTMLFormElement)) {
        cancelReauthentication();
        return;
      }
      const actionForm = pendingForm;
      const actionSubmitter = pendingSubmitter;
      const csrfToken = csrfTokenFor(actionForm);
      if (!csrfToken) {
        error.textContent = "This page is out of date. Reload it and try again.";
        error.hidden = false;
        return;
      }

      clearError();
      confirm.disabled = true;
      reauthenticationForm.setAttribute("aria-busy", "true");
      try {
        const response = await fetch("/api/v1/auth/reauthenticate", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            Accept: "application/json",
            "Content-Type": "application/json",
            "X-CSRF-Token": csrfToken,
          },
          body: JSON.stringify({
            password: password.value,
            totp_code: optionalText(totp.value),
          }),
        });
        clearCredentials();
        if (!response.ok) {
          error.textContent = response.status === 401
            ? "Those details were not accepted, or your session expired. Try again or sign in anew."
            : "Confirmation is temporarily unavailable. Please try again.";
          error.hidden = false;
          password.focus();
          return;
        }
        pendingForm = null;
        pendingSubmitter = null;
        dialog.close();
        await sendAction(actionForm, actionSubmitter);
      } catch (_error) {
        clearCredentials();
        error.textContent = "The connection was interrupted. Please try again.";
        error.hidden = false;
        password.focus();
      } finally {
        confirm.disabled = false;
        reauthenticationForm.removeAttribute("aria-busy");
      }
    });
  }

  // Import is additive: never discard existing presets or change their IDs.
  const appendImportedPresets = (current, incoming) => {
    const ids = new Set(current.map((item) => item.id));
    const names = new Set(current.map((item) => item.name.toLowerCase()));
    const copies = incoming.map((item) => {
      let id = item.id;
      let name = item.name.trim();
      let suffix = 2;
      while (ids.has(id)) id = `${item.id}-${suffix++}`;
      suffix = 2;
      while (names.has(name.toLowerCase())) {
        const tag = ` (${suffix++})`;
        name = item.name.trim().slice(0, 80 - tag.length) + tag;
      }
      ids.add(id);
      names.add(name.toLowerCase());
      return {...item, id, name};
    });
    return [...copies, ...current];
  };

  function initializeAutomationPresets() {
    const form = document.querySelector("[data-automation-form]");
    const manager = document.querySelector("[data-automation-presets]");
    if (!form || !manager) return;
    const select = manager.querySelector("[data-automation-preset-select]");
    const nameInput = manager.querySelector("[data-automation-preset-name]");
    const saveButton = manager.querySelector("[data-automation-preset-save]");
    const loadButton = manager.querySelector("[data-automation-preset-load]");
    const deleteButton = manager.querySelector("[data-automation-preset-delete]");
    const exportButton = manager.querySelector("[data-automation-preset-export]");
    const importButton = manager.querySelector("[data-automation-preset-import]");
    const importFile = manager.querySelector("[data-automation-preset-import-file]");
    const status = manager.querySelector("[data-automation-preset-status]");
    if (!(select instanceof HTMLSelectElement)
        || !(nameInput instanceof HTMLInputElement)
        || !(saveButton instanceof HTMLButtonElement)
        || !(loadButton instanceof HTMLButtonElement)
        || !(deleteButton instanceof HTMLButtonElement)) return;

    form.addEventListener("studio:read", ({detail}) => {
      detail.profile = collectAutomationProfile(form);
      detail.batches = collectAutomationPresetBatchPlan(form);
    });
    form.addEventListener("studio:apply", ({detail}) => {
      const p = detail.profile;
      const batches = normalizeAutomationPresetBatchPlan(detail.batches);
      if (!batches || !p?.fields || !Array.isArray(p.loras)) return;
      const exact = (name, attr, sha, id) => !id ||
        Array.from(namedControl(form, name)?.options || []).some(opt =>
          opt.value === id && (!sha || opt.dataset[attr] === sha));
      if (!exact("checkpoint_id","checkpointSha256",p.matches?.checkpoint_sha256,p.fields.checkpoint_id) ||
          !exact("workflow_id","workflowSha256",p.matches?.workflow_sha256,p.fields.workflow_id) ||
          p.loras.some(l => !Array.from(form.querySelectorAll("[data-lora-option]")).some(opt =>
            opt.dataset.loraId === l.approval_id && (!l.sha256 || opt.dataset.loraSha256 === l.sha256)))) {
        detail.warning = "Exact model or LoRA not available. No changes applied.";
        return;
      }
      const result = applyAutomationProfile(form, p);
      if (!result.applied) return;
      const replacement = {batch_plan:batches,replaced:false};
      form.dispatchEvent(new CustomEvent("gen-automation:replace-batch-plan", {detail:replacement}));
      detail.ok = replacement.replaced;
      detail.warning = result.missing.join(" ");
    });
    let presets = readStoredAutomationPresets();
    const setStatus = (message, tone = "") => {
      if (!(status instanceof HTMLElement)) return;
      status.textContent = message;
      status.className = `settings-preset-status${tone ? ` ${tone}` : ""}`;
    };
    const firstInvalidPresetControl = () => {
      const controls = AUTOMATION_PRESET_FIELDS
        .map((name) => namedControl(form, name))
        .filter((control) => (
          control instanceof HTMLInputElement
          || control instanceof HTMLTextAreaElement
          || control instanceof HTMLSelectElement
        ));
      const visibleLoraWeights = Array.from(
        form.querySelectorAll("[data-lora-visible-weight]"),
      );
      const loraWeights = visibleLoraWeights.length > 0
        ? visibleLoraWeights
        : Array.from(form.querySelectorAll("[data-lora-native-weight]"));
      const batchControls = Array.from(form.querySelectorAll("[data-batch-field]"));
      const variableControls = Array.from(form.querySelectorAll(
        "[data-prompt-variable-name], [data-prompt-variable-value]",
      ));
      return [...variableControls, ...controls, ...loraWeights, ...batchControls]
        .find((control) => !control.checkValidity());
    };
    const revealInvalidPresetControl = (control) => {
      let disclosure = control.closest("details");
      while (disclosure) {
        disclosure.open = true;
        disclosure = disclosure.parentElement?.closest("details") || null;
      }
      const row = control.closest("[data-batch-row]");
      if (row) {
        row.classList.remove("is-collapsed");
        const collapseButton = row.querySelector('[data-batch-action="collapse"]');
        if (collapseButton) {
          collapseButton.setAttribute("aria-expanded", "true");
          collapseButton.textContent = "Collapse";
        }
      }
      control.focus();
      control.reportValidity();
    };
    const render = (selectedId = select.value) => {
      select.replaceChildren();
      const placeholder = document.createElement("option");
      placeholder.value = "";
      placeholder.textContent = presets.length === 0 ? "No saved presets" : "Choose a preset";
      select.append(placeholder);
      presets.forEach((preset) => {
        const option = document.createElement("option");
        option.value = preset.id;
        const batchPlan = normalizeAutomationPresetBatchPlan(preset.batch_plan);
        option.textContent = batchPlan
          ? `${preset.name} · ${batchPlan.length} batch${batchPlan.length === 1 ? "" : "es"}`
          : `${preset.name} · settings only`;
        select.append(option);
      });
      select.value = presets.some((preset) => preset.id === selectedId) ? selectedId : "";
      loadButton.disabled = !select.value;
      deleteButton.disabled = !select.value;
    };

    select.addEventListener("change", () => {
      loadButton.disabled = !select.value;
      deleteButton.disabled = !select.value;
      const selected = presets.find((preset) => preset.id === select.value);
      if (selected) nameInput.value = selected.name;
    });
    saveButton.addEventListener("click", () => {
      const name = nameInput.value.trim();
      if (!name) {
        nameInput.focus();
        setStatus("Enter a preset name first.", "warning");
        return;
      }
      if (form.querySelector('[data-prompt-variables-invalid="true"]')) {
        setStatus("Fix prompt variables before saving this preset.", "warning");
        const invalidVariable = firstInvalidPresetControl();
        if (invalidVariable) revealInvalidPresetControl(invalidVariable);
        return;
      }
      const invalidControl = firstInvalidPresetControl();
      if (invalidControl) {
        revealInvalidPresetControl(invalidControl);
        setStatus("Fix the highlighted setting or batch before saving.", "warning");
        return;
      }
      const existing = presets.find((preset) => preset.name.toLowerCase() === name.toLowerCase());
      const hasBatchBuilder = form.querySelector("#batch-plan-data") instanceof HTMLTextAreaElement;
      const currentBatchPlan = collectAutomationPresetBatchPlan(form);
      if (hasBatchBuilder && !currentBatchPlan) {
        setStatus("Fix the batch queue before saving this preset.", "warning");
        return;
      }
      const preservedBatchPlan = normalizeAutomationPresetBatchPlan(existing?.batch_plan);
      const batchPlan = currentBatchPlan || preservedBatchPlan;
      const batchSummary = batchPlan ? summarizeAutomationBatchPlan(batchPlan) : null;
      const id = existing?.id || `${slugify(name) || "preset"}-${Date.now().toString(36)}`;
      const saved = {
        schema_version: batchPlan ? 2 : 1,
        id,
        name,
        profile: collectAutomationProfile(form),
        ...(batchPlan ? {
          batch_plan: batchPlan,
          batch_count: batchSummary.batchCount,
          image_count: batchSummary.imageCount,
        } : {}),
        updated_at: new Date().toISOString(),
      };
      const nextPresets = [saved, ...presets.filter((preset) => preset.id !== id)];
      try {
        writeStoredAutomationPresets(nextPresets);
        presets = nextPresets;
        render(id);
        const action = existing ? "updated" : "saved";
        setStatus(
          batchSummary
            ? `“${name}” ${action} · ${batchSummary.batchCount} batch${batchSummary.batchCount === 1 ? "" : "es"} · ${batchSummary.imageCount.toLocaleString()} images.`
            : `“${name}” ${action} as settings only.`,
          "success",
        );
      } catch (_error) {
        setStatus("This browser could not save the preset.", "warning");
      }
    });
    loadButton.addEventListener("click", () => {
      const preset = presets.find((item) => item.id === select.value);
      if (!preset) {
        setStatus("That preset is no longer available.", "warning");
        return;
      }
      const hasSavedBatchPlan = Object.prototype.hasOwnProperty.call(preset, "batch_plan");
      const savedBatchPlan = hasSavedBatchPlan
        ? normalizeAutomationPresetBatchPlan(preset.batch_plan)
        : null;
      if (hasSavedBatchPlan && !savedBatchPlan) {
        setStatus("That preset has an invalid saved batch queue and was not loaded.", "warning");
        return;
      }
      const hasBatchBuilder = Boolean(form.querySelector("#batch-builder"));
      const result = applyAutomationProfile(form, preset.profile);
      if (!result.applied) {
        setStatus("That preset contains invalid saved data.", "warning");
        return;
      }
      let queueReplaced = false;
      if (savedBatchPlan) {
        const replacement = { batch_plan: savedBatchPlan, replaced: false };
        form.dispatchEvent(new CustomEvent("gen-automation:replace-batch-plan", {
          detail: replacement,
        }));
        queueReplaced = replacement.replaced;
        if (!queueReplaced && hasBatchBuilder) {
          setStatus("The saved settings loaded, but the batch queue could not be restored.", "warning");
          return;
        }
      } else {
        form.dispatchEvent(new CustomEvent("gen-automation:refresh-batch-plan"));
      }
      const invalidControl = firstInvalidPresetControl();
      if (invalidControl) {
        revealInvalidPresetControl(invalidControl);
        setStatus(`${preset.name} loaded, but one or more saved values need correction.`, "warning");
        return;
      }
      if (result.missing.length > 0) {
        setStatus(
          `${preset.name} loaded with changes needed: ${result.missing.join(" ")}`,
          "warning",
        );
        return;
      }
      if (!savedBatchPlan) {
        setStatus(
          hasBatchBuilder
            ? "Older settings-only preset loaded; the current queue was left unchanged. Save it again to include every batch."
            : `${preset.name} settings loaded. This older preset has no saved batch queue.`,
          "warning",
        );
        return;
      }
      const batchSummary = summarizeAutomationBatchPlan(savedBatchPlan);
      setStatus(
        queueReplaced
          ? `“${preset.name}” loaded · ${batchSummary.batchCount} batch${batchSummary.batchCount === 1 ? "" : "es"} · ${batchSummary.imageCount.toLocaleString()} images. Queue replaced.`
          : `“${preset.name}” settings loaded. Its ${batchSummary.batchCount} saved batches will load on New set.`,
        "success",
      );
    });
    deleteButton.addEventListener("click", () => {
      const preset = presets.find((item) => item.id === select.value);
      if (!preset) return;
      const nextPresets = presets.filter((item) => item.id !== preset.id);
      try {
        writeStoredAutomationPresets(nextPresets);
        presets = nextPresets;
        nameInput.value = "";
        render();
        setStatus(`${preset.name} deleted.`);
      } catch (_error) {
        setStatus("This browser could not delete the preset.", "warning");
      }
    });
    if (exportButton instanceof HTMLButtonElement) {
      exportButton.addEventListener("click", () => {
        if (presets.length === 0) {
          setStatus("Save a preset before exporting.", "warning");
          return;
        }
        const blob = new Blob([JSON.stringify({
          schema_version: 2,
          exported_at: new Date().toISOString(),
          presets,
        }, null, 2)], { type: "application/json" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = "automation-presets.json";
        link.hidden = true;
        document.body.append(link);
        link.click();
        link.remove();
        window.setTimeout(() => URL.revokeObjectURL(url), 0);
        setStatus(`${presets.length} preset${presets.length === 1 ? "" : "s"} exported.`, "success");
      });
    }
    if (importButton instanceof HTMLButtonElement && importFile instanceof HTMLInputElement) {
      importButton.addEventListener("click", () => importFile.click());
      importFile.addEventListener("change", async () => {
        const file = importFile.files?.item(0);
        importFile.value = "";
        if (!file) return;
        try {
          const payload = JSON.parse(await file.text());
          const requested = Array.isArray(payload) ? payload : payload?.presets;
          if (!Array.isArray(requested)) throw new Error("invalid preset export");
          const imported = requested.flatMap((item) => {
            if (!(item && typeof item === "object")
                || typeof item.id !== "string"
                || typeof item.name !== "string"
                || !item.profile || typeof item.profile !== "object") return [];
            if (!Object.prototype.hasOwnProperty.call(item, "batch_plan")) return [item];
            const batchPlan = normalizeAutomationPresetBatchPlan(item.batch_plan);
            if (!batchPlan) return [];
            const batchSummary = summarizeAutomationBatchPlan(batchPlan);
            return [{
              ...item,
              schema_version: 2,
              batch_plan: batchPlan,
              batch_count: batchSummary.batchCount,
              image_count: batchSummary.imageCount,
            }];
          });
          if (imported.length === 0) throw new Error("empty preset export");
          const dialog = manager.querySelector("[data-preset-import-dialog]");
          const choices = dialog.querySelector("[data-import-choices]");
          const all = dialog.querySelector("[data-import-all]");
          const apply = dialog.querySelector("[data-import-apply]");
          const boxes = imported.map((item) => {
            const row = document.createElement("label");
            const box = document.createElement("input");
            box.type = "checkbox";
            box.checked = imported.length === 1;
            const size = item.batch_plan ? `${item.image_count} images` : "settings only";
            row.append(box, document.createTextNode(`${item.name} · ${size}`));
            choices.append(row);
            return box;
          });
          const update = () => {
            const count = boxes.filter((box) => box.checked).length;
            all.checked = count === boxes.length;
            all.indeterminate = count > 0 && !all.checked;
            apply.disabled = count === 0;
            apply.textContent = count ? `Import ${count}` : "Import selected";
          };
          choices.onchange = update;
          all.onchange = () => {
            boxes.forEach((box) => { box.checked = all.checked; });
            update();
          };
          dialog.querySelector("[data-import-cancel]").onclick = () => dialog.close();
          dialog.onclose = () => {
            choices.replaceChildren();
            choices.onchange = all.onchange = apply.onclick = null;
          };
          apply.onclick = () => {
            const selected = imported.filter((_, i) => boxes[i].checked);
            if (!selected.length) return;
            try {
              const next = appendImportedPresets(readStoredAutomationPresets(), selected);
              writeStoredAutomationPresets(next);
              presets = next;
              render(next[0].id);
              setStatus(`Imported ${selected.length}. Select Load to use a preset.`, "success");
            } catch (_error) {
              setStatus("Browser storage unavailable or full. Nothing imported.", "warning");
            }
            dialog.close();
          };
          update();
          dialog.showModal();
        } catch (_error) {
          setStatus("Choose a valid generation preset export.", "warning");
        }
      });
    }

    render();
    if (form.dataset.importedImageSettings === "true") {
      const warning = form.dataset.profileImportWarning || "";
      setStatus(
        warning
          ? `Image settings loaded with changes needed: ${warning}`
          : "Image settings loaded. Name and save them if you want a reusable preset.",
        warning ? "warning" : "success",
      );
    }
  }

  function initializeReleaseLibrary() {
    const toolbar = document.querySelector("[data-release-library]");
    const cards = Array.from(document.querySelectorAll("[data-release-card]"));
    if (!toolbar || cards.length === 0) return;
    const search = toolbar.querySelector("[data-release-search]");
    const filters = Array.from(toolbar.querySelectorAll("[data-release-filter]"));
    const status = toolbar.querySelector("[data-release-filter-status]");
    const empty = document.querySelector("[data-release-filter-empty]");
    let activeFilter = "all";
    toolbar.hidden = false;

    const render = () => {
      const query = search instanceof HTMLInputElement ? search.value.trim().toLowerCase() : "";
      let visible = 0;
      cards.forEach((card) => {
        const filterMatches = activeFilter === "all" || card.dataset.releaseStatus === activeFilter;
        const searchText = (card.dataset.releaseSearchText || "").toLowerCase();
        const matches = filterMatches && (!query || searchText.includes(query));
        card.hidden = !matches;
        if (matches) visible += 1;
      });
      if (status instanceof HTMLOutputElement) {
        status.textContent = `${visible} set${visible === 1 ? "" : "s"} shown`;
      }
      if (empty instanceof HTMLElement) empty.hidden = visible !== 0;
    };

    filters.forEach((button) => {
      button.addEventListener("click", () => {
        activeFilter = button.dataset.releaseFilter || "all";
        filters.forEach((candidate) => {
          const selected = candidate === button;
          candidate.classList.toggle("active", selected);
          candidate.setAttribute("aria-pressed", String(selected));
        });
        render();
      });
    });
    if (search instanceof HTMLInputElement) {
      search.addEventListener("input", render);
      document.querySelector("[data-clear-search]")?.addEventListener("click", () => {
        search.value = "";
        filters[0]?.click();
        search.focus();
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "/" && !event.ctrlKey && !event.metaKey && !event.altKey
          && !event.target.closest("input, textarea, select, [contenteditable]")) {
          event.preventDefault();
          search.focus();
        }
      });
    }
    render();
  }

  function initializeAssetSorting(initialOrder = "generation") {
    document.querySelectorAll("[data-asset-sort-controls]").forEach((controls) => {
      const targetId = controls.dataset.assetSortTarget || "";
      const grid = document.getElementById(targetId);
      if (!(grid instanceof HTMLOListElement)) return;
      const cards = Array.from(grid.querySelectorAll(".asset-card"));
      const buttons = Array.from(controls.querySelectorAll("[data-asset-sort]"));
      const status = controls.querySelector("[data-asset-sort-status]");
      if (cards.length === 0 || buttons.length === 0) return;

      const numberFrom = (card, name) => {
        const value = Number.parseInt(card.dataset[name] || "0", 10);
        return Number.isFinite(value) ? value : 0;
      };
      const compareGeneration = (left, right) => (
        numberFrom(left, "batchIndex") - numberFrom(right, "batchIndex")
        || numberFrom(left, "batchImageNumber") - numberFrom(right, "batchImageNumber")
        || numberFrom(left, "rank") - numberFrom(right, "rank")
      );

      const render = (order) => {
        const compare = order === "reverse" ? (a, b) => compareGeneration(b, a) : compareGeneration;
        const regular = cards.filter((card) => card.dataset.aiExcluded !== "true").sort(compare);
        const excluded = cards.filter((card) => card.dataset.aiExcluded === "true").sort(compare);
        const excludedHeadings = Array.from(grid.querySelectorAll(".ai-excluded-heading"));
        let cursor = grid.firstElementChild;
        for (const card of [...regular, ...excludedHeadings, ...excluded]) {
          if (card !== cursor) grid.insertBefore(card, cursor);
          else cursor = cursor.nextElementSibling;
        }
        buttons.forEach((button) => {
          const selected = button.dataset.assetSort === order;
          button.classList.toggle("active", selected);
          button.setAttribute("aria-pressed", String(selected));
        });
        if (status instanceof HTMLOutputElement) {
          status.textContent = order === "reverse" ? "Last batch first" : "First batch first";
        }
      };

      buttons.forEach((button) => {
        button.addEventListener("click", () => render(button.dataset.assetSort || "generation"));
      });
      controls.hidden = false;
      render(initialOrder === "reverse" ? "reverse" : "generation");
    });
  }

  function initializeWildcardLibraryTools() {
    const toolbar = document.querySelector("[data-wildcard-library-tools]");
    const cards = Array.from(document.querySelectorAll("[data-wildcard-card]"));
    const search = document.querySelector("[data-wildcard-search]");
    const status = document.querySelector("[data-wildcard-filter-status]");
    const empty = document.querySelector("[data-wildcard-filter-empty]");
    const editors = Array.from(document.querySelectorAll("[data-wildcard-editor]"));

    const render = () => {
      if (!(search instanceof HTMLInputElement)) return;
      const query = search.value.trim().toLowerCase();
      let visible = 0;
      cards.forEach((card) => {
        const matches = !query || (card.dataset.wildcardSearchText || "").toLowerCase().includes(query);
        card.hidden = !matches;
        if (matches) visible += 1;
      });
      if (status instanceof HTMLOutputElement) {
        status.textContent = `${visible} librar${visible === 1 ? "y" : "ies"} shown`;
      }
      if (empty instanceof HTMLElement) empty.hidden = visible !== 0;
    };
    if (search instanceof HTMLInputElement) {
      if (toolbar instanceof HTMLElement) toolbar.hidden = false;
      search.addEventListener("input", render);
      render();
    }

    const normalizedEditorValue = (value) => value.replace(/\r\n?/g, "\n");
    const editorRowCount = (value) => normalizedEditorValue(value)
      .split("\n")
      .filter((line) => line.trim()).length;

    editors.forEach((editor) => {
      if (!(editor instanceof HTMLTextAreaElement)) return;
      const initialValue = normalizedEditorValue(editor.defaultValue);
      const editorStatus = document.getElementById(editor.dataset.wildcardEditorStatus || "");
      const row = editor.closest("[data-wildcard-file-row]");
      const form = editor.form;

      const renderEditorStatus = () => {
        const dirty = normalizedEditorValue(editor.value) !== initialValue;
        const rows = editorRowCount(editor.value);
        editor.dataset.wildcardDirty = String(dirty);
        if (row instanceof HTMLElement) row.classList.toggle("is-dirty", dirty);
        if (editorStatus instanceof HTMLOutputElement) {
          const savedVersion = editor.dataset.wildcardSavedVersion || "";
          editorStatus.textContent = dirty
            ? `${rows} row${rows === 1 ? "" : "s"} · unsaved changes`
            : `${rows} row${rows === 1 ? "" : "s"} · saved version ${savedVersion}`;
        }
      };

      editor.addEventListener("input", renderEditorStatus);
      if (form instanceof HTMLFormElement) {
        form.addEventListener("submit", () => {
          editor.dataset.wildcardSubmitting = "true";
          if (row instanceof HTMLElement) row.classList.remove("is-dirty");
          if (editorStatus instanceof HTMLOutputElement) editorStatus.textContent = "Saving…";
          const submitButton = form.querySelector('button[type="submit"]');
          if (submitButton instanceof HTMLButtonElement) {
            submitButton.disabled = true;
            submitButton.textContent = "Saving…";
          }
        });
      }
      renderEditorStatus();
    });

    if (editors.length > 0) {
      window.addEventListener("beforeunload", (event) => {
        const hasUnsavedChanges = editors.some((editor) => (
          editor instanceof HTMLTextAreaElement
          && editor.dataset.wildcardDirty === "true"
          && editor.dataset.wildcardSubmitting !== "true"
        ));
        if (!hasUnsavedChanges) return;
        event.preventDefault();
        event.returnValue = "";
      });
    }

    document.querySelectorAll("[data-copy-text]").forEach((button) => {
      button.hidden = false;
      button.addEventListener("click", async () => {
        const value = button.dataset.copyText || "";
        const label = button.textContent;
        try {
          await navigator.clipboard.writeText(value);
          button.textContent = "Copied";
        } catch (_error) {
          const fallback = document.createElement("textarea");
          fallback.value = value;
          fallback.setAttribute("readonly", "");
          fallback.style.position = "fixed";
          fallback.style.opacity = "0";
          document.body.append(fallback);
          fallback.select();
          document.execCommand("copy");
          fallback.remove();
          button.textContent = "Copied";
        }
        window.setTimeout(() => { button.textContent = label; }, 1200);
      });
    });

    document.querySelectorAll("[data-wildcard-file-button]").forEach((button) => {
      button.hidden = false;
      button.addEventListener("click", () => {
        const input = document.getElementById(button.dataset.wildcardFileInputId || "");
        if (input instanceof HTMLInputElement && input.type === "file") input.click();
      });
    });

    document.querySelectorAll("[data-wildcard-file-input]").forEach((input) => {
      input.addEventListener("change", async () => {
        const file = input.files?.item(0);
        const target = document.getElementById(input.dataset.wildcardFileTarget || "");
        input.value = "";
        if (!file || !(target instanceof HTMLTextAreaElement)) return;
        target.value = (await file.text()).replace(/\r\n/g, "\n");
        target.dispatchEvent(new Event("input", { bubbles: true }));
        target.focus();
      });
    });

    document.querySelectorAll("[data-wildcard-download]").forEach((button) => {
      button.hidden = false;
      button.addEventListener("click", () => {
        const target = document.getElementById(button.dataset.wildcardDownloadTarget || "");
        if (!(target instanceof HTMLTextAreaElement)) return;
        const blob = new Blob([target.value], { type: "text/plain;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = button.dataset.wildcardDownloadName || "wildcard.txt";
        link.hidden = true;
        document.body.append(link);
        link.click();
        link.remove();
        window.setTimeout(() => URL.revokeObjectURL(url), 0);
      });
    });
  }

  // Keep the entire selection/order index, but build expensive forms only near the viewport.
  let reviewObserver = null;
  const hydrateReviewCard = (card) => {
    if (!card?.hasAttribute("data-review-deferred")) return;
    const data = card.dataset;
    const template = card.closest("[data-review-workspace]")?.querySelector(
      `template[data-review-prototype="${data.reviewPattern}"]`,
    );
    if (!template) return;
    const image = card.querySelector(".asset-preview");
    const values = {
      ASSET: data.assetId, RANK: data.rank, NUMBER: data.batchImageNumber,
      BATCH: data.batchName, WIDTH: image.getAttribute("width"), HEIGHT: image.getAttribute("height"),
      DOWNLOAD: data.masterDownload, DECISION_KEY: data.decisionKey, X_KEY: data.xKey,
    };
    const bind = (value) => value.replace(/__([A-Z_]+)__/g, (original, key) => values[key] ?? original);
    const fragment = template.content.cloneNode(true);
    // Only populate DOM values. Batch names, in particular, are never parsed as HTML.
    const walker = document.createTreeWalker(fragment, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode;
      if (node.nodeType === Node.TEXT_NODE) {
        if (node.data.includes("__")) node.data = bind(node.data);
      } else {
        for (const attr of node.attributes) {
          if (attr.value.includes("__")) attr.value = bind(attr.value);
        }
      }
    }
    const chip = fragment.querySelector("[data-inspected-chip]");
    if (chip && data.inspected === "true") chip.hidden = false;
    card.append(fragment);
    card.removeAttribute("data-review-deferred");
    reviewObserver?.unobserve(card);
    bindGenerationDetails(card);
  };

  function observeReviewCards(root) {
    reviewObserver?.disconnect();
    const deferred = root.querySelectorAll("[data-review-deferred]");
    if (!deferred.length) return;
    if (typeof IntersectionObserver !== "function") {
      deferred.forEach(hydrateReviewCard);
      return;
    }
    reviewObserver = new IntersectionObserver((entries) => {
      entries.forEach(({ target, isIntersecting }) => {
        if (isIntersecting && target.isConnected) hydrateReviewCard(target);
      });
    }, { rootMargin: "900px 0px" });
    deferred.forEach((card) => reviewObserver.observe(card));
  }

  const reviewMatches = (card, filter, batch) =>
    (!batch || card.dataset.batchIndex === batch) && (
      filter === "all" || card.dataset.decision === filter
      || (filter === "x" && card.dataset.selectedForX === "true")
      || (filter === "semantic" && card.dataset.semanticFlagged === "true")
    );

  let bulkBindings;
  function initializeBulkReview() {
    bulkBindings?.abort();
    bulkBindings = new AbortController();
    const form = document.querySelector("#bulk-action-form, [data-bulk-action-form]");
    if (!form) return;
    const selectionRoot = form.closest("[data-review-workspace]") || document;
    const checkboxes = Array.from(
      selectionRoot.querySelectorAll('input[type="checkbox"][name="asset_id"]'),
    );
    if (checkboxes.length === 0) return;
    const actionButtons = Array.from(form.querySelectorAll('button[name="action"]'));
    const acceptButton = form.querySelector('button[name="action"][value="accept"]');
    const xAddButton = form.querySelector('button[name="action"][value="x_add"]');
    const xRemoveButton = form.querySelector('button[name="action"][value="x_remove"]');
    const selectToTargetButtons = Array.from(document.querySelectorAll("[data-select-to-target]"));
    const countLabels = document.querySelectorAll("[data-selected-count]");
    const selectionStatus = form.querySelector("[data-bulk-selection-status]");
    const acceptUndecidedButton = document.querySelector("[data-accept-undecided]");
    const batchPicker = selectionRoot.querySelector("[data-review-batch]");
    const cards = Array.from(selectionRoot.querySelectorAll("[data-review-asset]"));
    if (batchPicker) {
      const groups = new Map();
      for (const {dataset} of cards) {
        const key = dataset.batchIndex;
        if (!key) continue;
        if (!groups.has(key)) groups.set(key, {name: dataset.batchName, count: 0});
        groups.get(key).count += 1;
      }
      batchPicker.length = 1;
      for (const [key, group] of [...groups].sort(([a],[b]) => Number(a) - Number(b))) {
        batchPicker.add(new Option(`${group.name || "Batch"} · ${group.count}`, key));
      }
      batchPicker.hidden = groups.size < 2;
    }
    const bulkReasonInput = form.querySelector('input[name="reason_code"]');
    const currentXCount = Math.max(0, integerValue(form.dataset.xSelectedCount, 0));
    const xCapacity = Math.max(1, integerValue(form.dataset.xCapacity, 4));
    const reviewTarget = Math.max(1, integerValue(form.dataset.reviewTarget, 1));
    let acceptedCount = Math.max(0, integerValue(form.dataset.acceptedCount, 0));
    let remainingReviewSlots = Math.max(0, reviewTarget - acceptedCount);
    let lastClickedCheckbox = null;
    document.querySelectorAll("[data-review-selection-controls], [data-review-tools]").forEach((item) => {
      item.hidden = false;
    });

    const updateTargetSelectionButtons = () => {
      acceptedCount = Math.max(0, integerValue(form.dataset.acceptedCount, 0));
      remainingReviewSlots = Math.max(0, reviewTarget - acceptedCount);
      selectToTargetButtons.forEach((button) => {
        if (acceptedCount > reviewTarget) {
          const excess = acceptedCount - reviewTarget;
          button.textContent = `Goal exceeded by ${excess}`;
          button.disabled = true;
        } else if (remainingReviewSlots === 0) {
          button.textContent = "Goal reached";
          button.disabled = true;
        } else {
          button.textContent = `Select ${remainingReviewSlots} undecided to reach goal`;
          button.disabled = false;
        }
      });
    };

    const updateExcludedHeadings = () => {
      document.querySelectorAll(".ai-excluded-heading").forEach((heading) => {
        const grid = heading.closest("[data-review-grid], [data-asset-grid]");
        const hasVisibleExcluded = Boolean(grid && Array.from(
          grid.querySelectorAll('.asset-card[data-ai-excluded="true"]'),
        ).some((card) => !card.hidden));
        heading.hidden = !hasVisibleExcluded;
      });
    };

    const updateSelection = () => {
      updateTargetSelectionButtons();
      const selectedCheckboxes = checkboxes.filter((checkbox) => checkbox.checked);
      const selected = selectedCheckboxes.length;
      const hiddenSelected = selectedCheckboxes.filter((checkbox) => {
        const card = checkbox.closest(".asset-card");
        return card && card.hidden;
      }).length;
      checkboxes.forEach((checkbox) => {
        const card = checkbox.closest(".asset-card");
        if (card) card.classList.toggle("is-selected", checkbox.checked);
      });
      countLabels.forEach((label) => {
        label.textContent = selected === 0
          ? "Select one or more image cards below."
          : `${selected} image${selected === 1 ? "" : "s"} selected${hiddenSelected ? ` · ${hiddenSelected} hidden by filter` : ""}.`;
      });
      form.classList.toggle("has-selection", selected > 0);
      actionButtons.forEach((button) => { button.disabled = selected === 0; });

      const selectedCards = selectedCheckboxes
        .map((checkbox) => checkbox.closest(".asset-card"))
        .filter(Boolean);
      const hasSevereSelection = selectedCards.some((card) => card.dataset.aiExcluded === "true");
      const hasUnacceptedSelection = selectedCards.some((card) => card.dataset.decision !== "accept");
      const netNewAccepts = selectedCards.filter((card) => card.dataset.decision !== "accept").length;
      const acceptedAlreadyOverGoal = acceptedCount > reviewTarget;
      const exceedsReviewGoal = acceptedAlreadyOverGoal || netNewAccepts > remainingReviewSlots;
      const selectedForX = selectedCards.filter((card) => card.dataset.selectedForX === "true").length;
      const netNewForX = selected - selectedForX;
      const remainingXSlots = Math.max(0, xCapacity - currentXCount);
      const exceedsXCapacity = netNewForX > remainingXSlots;

      if (acceptButton) {
        acceptButton.disabled = selected === 0 || hasSevereSelection || exceedsReviewGoal;
      }
      if (xAddButton) {
        xAddButton.disabled = selected === 0
          || netNewForX === 0
          || exceedsXCapacity
          || hasUnacceptedSelection;
      }
      if (xRemoveButton) xRemoveButton.disabled = selectedForX === 0;

      if (selectionStatus) {
        const messages = [];
        if (hasSevereSelection) {
          messages.push("AI-excluded images need individual owner review before acceptance.");
        }
        if (acceptedAlreadyOverGoal) {
          const excess = acceptedCount - reviewTarget;
          messages.push(
            `The final set is ${excess} image${excess === 1 ? "" : "s"} over its maximum; remove kept images before restoring more.`,
          );
        } else if (exceedsReviewGoal) {
          messages.push(
            `Only ${remainingReviewSlots} final-set slot${remainingReviewSlots === 1 ? " remains" : "s remain"}; deselect ${netNewAccepts - remainingReviewSlots}.`,
          );
        }
        if (exceedsXCapacity) {
          messages.push(
            `Only ${remainingXSlots} X slot${remainingXSlots === 1 ? " remains" : "s remain"}; deselect ${netNewForX - remainingXSlots}.`,
          );
        }
        if (hasUnacceptedSelection) {
          messages.push("Keep every selected image before adding it to X.");
        }
        selectionStatus.hidden = messages.length === 0;
        selectionStatus.textContent = messages.join(" ");
      }
      document.dispatchEvent(new CustomEvent("gen-automation:bulk-selection-changed", {
        detail: {
          hiddenSelected,
          selected,
        },
      }));
    };

    const visibleCheckboxesInDomOrder = () => Array.from(
      selectionRoot.querySelectorAll('input[type="checkbox"][name="asset_id"]'),
    ).filter((item) => {
      const card = item.closest(".asset-card");
      return !card || !card.hidden;
    });

    checkboxes.forEach((checkbox) => {
      checkbox.addEventListener("click", (event) => {
        if (event.shiftKey && lastClickedCheckbox && lastClickedCheckbox !== checkbox) {
          const visible = visibleCheckboxesInDomOrder();
          const start = visible.indexOf(lastClickedCheckbox);
          const end = visible.indexOf(checkbox);
          if (start >= 0 && end >= 0) {
            visible.slice(Math.min(start, end), Math.max(start, end) + 1)
              .forEach((item) => { item.checked = checkbox.checked; });
          }
        }
        lastClickedCheckbox = checkbox;
      }, { signal: bulkBindings.signal });
      checkbox.addEventListener("change", updateSelection, { signal: bulkBindings.signal });
    });
    document.querySelectorAll("[data-select-all]").forEach((button) => {
      button.addEventListener("click", () => {
        checkboxes.forEach((checkbox) => {
          const card = checkbox.closest(".asset-card");
          if (!card || !card.hidden) checkbox.checked = true;
        });
        updateSelection();
      });
    });
    selectToTargetButtons.forEach((button) => {
      button.addEventListener("click", () => {
        checkboxes.forEach((checkbox) => { checkbox.checked = false; });
        let remaining = remainingReviewSlots;
        checkboxes.forEach((checkbox) => {
          if (remaining === 0) return;
          const card = checkbox.closest(".asset-card");
          if (
            card
            && !card.hidden
            && card.dataset.decision === "undecided"
            && card.dataset.aiExcluded !== "true"
          ) {
            checkbox.checked = true;
            remaining -= 1;
          }
        });
        updateSelection();
      });
    });
    document.querySelectorAll("[data-clear-selection]").forEach((button) => {
      button.addEventListener("click", () => {
        checkboxes.forEach((checkbox) => { checkbox.checked = false; });
        updateSelection();
      });
    });
    document.querySelectorAll("[data-clear-hidden-selection]").forEach((button) => {
      button.addEventListener("click", () => {
        checkboxes.forEach((checkbox) => {
          const card = checkbox.closest(".asset-card");
          if (card && card.hidden) checkbox.checked = false;
        });
        updateSelection();
      });
    });
    if (acceptUndecidedButton instanceof HTMLButtonElement && acceptButton) {
      acceptUndecidedButton.addEventListener("click", () => {
        checkboxes.forEach((checkbox) => {
          const card = checkbox.closest(".asset-card");
          checkbox.checked = Boolean(
            card
            && reviewMatches(card, "all", batchPicker?.value)
            && card.dataset.decision === "undecided"
            && card.dataset.aiExcluded !== "true",
          );
        });
        const selected = checkboxes.filter((checkbox) => checkbox.checked).length;
        if (selected === 0) {
          if (selectionStatus) {
            selectionStatus.textContent = "There are no undecided images available to keep.";
            selectionStatus.hidden = false;
          }
          return;
        }
        if (bulkReasonInput instanceof HTMLInputElement) {
          bulkReasonInput.value = "sorting_default_accept";
        }
        updateSelection();
        // Legacy reviews can contain more masters than the final-set maximum. Cull mode keeps
        // them first and asks the owner to reject down to the configured maximum.
        acceptButton.disabled = false;
        form.requestSubmit(acceptButton);
      });
    }
    const filterCards = (filter) => {
      const batch = batchPicker?.value || "";
      for (const card of cards) card.hidden = !reviewMatches(card, filter, batch);
      if (acceptUndecidedButton) {
        acceptUndecidedButton.textContent = batch ? "Keep undecided in this batch"
          : "Keep all undecided";
      }
      lastClickedCheckbox = null;
      updateExcludedHeadings();
      updateSelection();
    };
    batchPicker?.addEventListener("change", () => {
      const active = selectionRoot.querySelector("[data-review-filter].active");
      filterCards(active?.dataset.reviewFilter || "all");
    }, {signal: bulkBindings.signal});
    document.querySelectorAll("[data-review-filter]").forEach((button) => {
      button.addEventListener("click", () => {
        const filter = button.dataset.reviewFilter;
        document.querySelectorAll("[data-review-filter]").forEach((item) => {
          item.classList.toggle("active", item === button);
          item.setAttribute("aria-pressed", String(item === button));
        });
        filterCards(filter);
      }, {signal: bulkBindings.signal});
    });
    updateExcludedHeadings();
    updateSelection();
  }

  let reviewActionRequestActive = false;
  let reviewCompletionRequestActive = false;

  const reviewActionLabel = (form, submitter, selectedCount) => {
    const decision = submitter instanceof HTMLButtonElement
      ? submitter.dataset.decision || ""
      : "";
    if (decision === "accept") return "Image restored to the final set. Your position was preserved.";
    if (decision === "reject") {
      const anatomyToggle = form.querySelector("[data-anatomy-training-toggle]");
      return anatomyToggle instanceof HTMLInputElement && anatomyToggle.checked
        ? "Image removed with a provisional anatomy label. Learning waits until the set is finished."
        : "Image removed from the final set. The raw master was retained.";
    }
    if (decision === "hold") return "Image held for another pass.";

    if (form.matches("[data-bulk-action-form]")) {
      const action = submitter instanceof HTMLButtonElement ? submitter.value : "";
      const count = Math.max(1, selectedCount);
      const images = `${count} image${count === 1 ? "" : "s"}`;
      if (action === "accept") return `${images} restored to the final set. Your position was preserved.`;
      if (action === "reject") return `${images} removed from the final set. Raw masters were retained.`;
      if (action === "hold") return `${images} held for another pass.`;
      if (action === "x_add") return `${images} added to the X teaser selection.`;
      if (action === "x_remove") return `${images} removed from the X teaser selection.`;
    }

    if (form.matches("[data-x-selection-form]")) {
      const selected = form.querySelector('input[name="selected"]');
      return selected instanceof HTMLInputElement && selected.value === "true"
        ? "Image added to the X teaser selection."
        : "Image removed from the X teaser selection.";
    }
    if (form.matches("[data-anatomy-feedback-form]")) {
      return "Anatomy feedback saved and learning metrics refreshed.";
    }
    return "Review updated. Your position was preserved.";
  };

  const reviewScrollAnchor = (form) => {
    const directCard = form.closest("[data-review-asset]");
    const cards = Array.from(document.querySelectorAll("[data-review-asset]"));
    const card = directCard || cards.find((candidate) => {
      if (candidate.hidden) return false;
      const bounds = candidate.getBoundingClientRect();
      return bounds.bottom > 96 && bounds.top < window.innerHeight;
    });
    return {
      assetId: card instanceof HTMLElement ? card.dataset.assetId || "" : "",
      top: card instanceof HTMLElement ? card.getBoundingClientRect().top : 0,
      x: window.scrollX,
      y: window.scrollY,
    };
  };

  const captureReviewViewState = (form, submitter) => {
    const activeFilter = document.querySelector("[data-review-filter].active");
    const activeSort = document.querySelector("[data-asset-sort].active");
    const formCard = form.closest("[data-review-asset]");
    return {
      activeBatch: document.querySelector("[data-review-batch]")?.value || "",
      activeFilter: activeFilter instanceof HTMLElement
        ? activeFilter.dataset.reviewFilter || "all"
        : "all",
      activeSort: activeSort instanceof HTMLElement
        ? activeSort.dataset.assetSort || "quality"
        : "quality",
      anchor: reviewScrollAnchor(form),
      selectedAssetIds: Array.from(
        document.querySelectorAll('input[type="checkbox"][name="asset_id"]:checked'),
      ).map((input) => input.value),
      clearSelection: form.matches("[data-bulk-action-form]"),
      focusAssetId: formCard instanceof HTMLElement ? formCard.dataset.assetId || "" : "",
      focusDecision: submitter instanceof HTMLButtonElement
        ? submitter.dataset.decision || ""
        : "",
      focusAction: submitter instanceof HTMLButtonElement && submitter.name === "action"
        ? submitter.value
        : "",
    };
  };

  // Update the workspace chrome and changed cards without detaching the grid.
  // Never reuse controls across task, asset or server-rendered policy changes.
  const patchReviewGrid = (workspace, nextWorkspace) => {
    const grid = workspace.querySelector("[data-review-grid]");
    const next = nextWorkspace.querySelector("[data-review-grid]");
    if (!grid || !next || !grid.dataset.reviewTaskId || grid.dataset.reviewTaskId !== next.dataset.reviewTaskId
      || grid.parentElement !== workspace || next.parentElement !== nextWorkspace
      || grid.querySelector(".ai-excluded-heading") || next.querySelector(".ai-excluded-heading")) return false;
    const cards = new Map(Array.from(grid.querySelectorAll("[data-review-asset]"), (card) => [card.id, card]));
    const incoming = Array.from(next.querySelectorAll("[data-review-asset]"));
    if (!cards.size || incoming.length !== cards.size || !incoming.every((item) => {
      const current = cards.get(item.id);
      return current && current.dataset.assetViewUrl === item.dataset.assetViewUrl
        && current.dataset.assetPreviewUrl === item.dataset.assetPreviewUrl;
    })) return false;

    const lock = nextWorkspace.dataset.reviewLockVersion;
    const csrf = nextWorkspace.querySelector('input[name="csrf_token"]')?.value;
    const hydrate = [];
    for (const item of incoming) {
      const card = cards.get(item.id);
      const old = card.dataset;
      const fresh = item.dataset;
      if (fresh.reviewPattern && fresh.reviewPattern === old.reviewPattern
        && old.decision === fresh.decision && old.selectedForX === fresh.selectedForX
        && old.masterDownload === fresh.masterDownload && old.rank === fresh.rank
        && old.assetLabel === fresh.assetLabel && old.inspected === fresh.inspected) {
        old.decisionKey = fresh.decisionKey;
        old.xKey = fresh.xKey;
        if (!card.hasAttribute("data-review-deferred")) {
          for (const form of card.querySelectorAll("form")) {
            const fields = form.elements;
            if (fields.csrf_token && csrf) fields.csrf_token.value = csrf;
            if (fields.expected_lock_version) fields.expected_lock_version.value = lock;
            if (fields.idempotency_key) fields.idempotency_key.value = form.matches("[data-x-selection-form]")
              ? fresh.xKey : fresh.decisionKey;
          }
        }
        const checkbox = card.querySelector("[data-asset-select]");
        if (checkbox) checkbox.checked = false;
        continue;
      }

      const image = card.querySelector(".asset-preview");
      if (image) item.querySelector(".asset-preview")?.replaceWith(image);
      if (!card.hasAttribute("data-review-deferred")) hydrate.push(item);
      card.replaceWith(item);
    }
    const density = workspace.querySelector("[data-asset-density-controls]");
    for (const node of Array.from(workspace.childNodes)) {
      if (node !== grid && node !== density) node.remove();
    }
    while (next.previousSibling) workspace.prepend(next.previousSibling);
    while (next.nextSibling) workspace.append(next.nextSibling);
    Object.assign(workspace.dataset, nextWorkspace.dataset);
    hydrate.forEach(hydrateReviewCard);
    return true;
  };

  const preserveReviewMedia = (workspace, nextWorkspace) => {
    const currentImages = new Map();
    workspace.querySelectorAll("[data-review-asset]").forEach((card) => {
      const assetId = card.dataset.assetId || "";
      const image = card.querySelector(".asset-preview");
      if (assetId && image instanceof HTMLImageElement) currentImages.set(assetId, image);
    });

    nextWorkspace.querySelectorAll("[data-review-asset]").forEach((card) => {
      const assetId = card.dataset.assetId || "";
      const currentImage = currentImages.get(assetId);
      const nextImage = card.querySelector(".asset-preview");
      if (!(currentImage instanceof HTMLImageElement)
          || !(nextImage instanceof HTMLImageElement)) return;

      // Moving the existing node retains its decoded bitmap and browser cache state.
      // The surrounding card still comes from the authoritative server response.
      nextImage.replaceWith(currentImage);
    });

    const currentGrid = workspace.querySelector("[data-review-grid]");
    const nextGrid = nextWorkspace.querySelector("[data-review-grid]");
    if (currentGrid instanceof HTMLElement && nextGrid instanceof HTMLElement) {
      const density = currentGrid.dataset.assetDensity;
      if (density) nextGrid.dataset.assetDensity = density;
    }

    const densityControls = workspace.querySelector("[data-asset-density-controls]");
    if (densityControls instanceof HTMLElement && nextGrid?.parentNode) {
      nextGrid.parentNode.insertBefore(densityControls, nextGrid);
    }
  };

  const restoreReviewViewState = (workspace, state) => {
    initializeAssetSorting(state.activeSort);
    initializeBulkReview();

    if (!state.clearSelection) {
      state.selectedAssetIds.forEach((assetId) => {
        const card = document.getElementById(`asset-${assetId}`);
        const checkbox = card?.querySelector('input[type="checkbox"][name="asset_id"]');
        if (checkbox instanceof HTMLInputElement) checkbox.checked = true;
      });
      const restored = workspace.querySelector('input[type="checkbox"][name="asset_id"]:checked');
      if (restored instanceof HTMLInputElement) {
        restored.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }

    const batchPicker = workspace.querySelector("[data-review-batch]");
    if (batchPicker && state.activeBatch) {
      batchPicker.value = state.activeBatch;
      if (!batchPicker.value) batchPicker.value = "";
    }
    const filterButton = Array.from(workspace.querySelectorAll("[data-review-filter]")).find(
      (button) => button.dataset.reviewFilter === state.activeFilter,
    );
    (filterButton || workspace.querySelector('[data-review-filter="all"]'))?.click();

    document.dispatchEvent(new CustomEvent("gen-automation:assets-updated", {
      detail: { root: workspace },
    }));
    document.dispatchEvent(new CustomEvent("gen-automation:review-updated", {
      detail: { root: workspace },
    }));

    const restoreScroll = () => {
      const anchor = state.anchor.assetId
        ? document.getElementById(`asset-${state.anchor.assetId}`)
        : null;
      if (anchor instanceof HTMLElement && !anchor.hidden) {
        const delta = anchor.getBoundingClientRect().top - state.anchor.top;
        window.scrollBy(0, delta);
      } else {
        window.scrollTo(state.anchor.x, state.anchor.y);
      }
    };
    // All updates above happen in the same task. Restore before the browser paints,
    // then make one post-layout correction for controls added by update listeners.
    restoreScroll();
    window.requestAnimationFrame(restoreScroll);

    let focusTarget = null;
    if (state.focusAssetId) {
      const card = document.getElementById(`asset-${state.focusAssetId}`);
      if (state.focusDecision) {
        focusTarget = Array.from(card?.querySelectorAll("[data-decision]") || []).find(
          (button) => button.dataset.decision === state.focusDecision,
        );
      } else {
        focusTarget = card?.querySelector("button[type=submit]") || null;
      }
    } else if (state.focusAction) {
      focusTarget = Array.from(workspace.querySelectorAll('button[name="action"]')).find(
        (button) => button.value === state.focusAction,
      );
    }
    if (
      focusTarget instanceof HTMLElement
      && !focusTarget.closest("[hidden]")
      && !reviewViewerIsOpen()
    ) {
      window.requestAnimationFrame(() => focusTarget.focus({ preventScroll: true }));
    }
  };

  const reviewActionStatusTimers = new WeakMap();

  const showReviewActionStatus = (workspace, message, isError = false, autoHideMs = null) => {
    const status = workspace.querySelector("[data-review-action-status]");
    if (!(status instanceof HTMLElement)) return;
    const existingTimer = reviewActionStatusTimers.get(status);
    if (existingTimer !== undefined) window.clearTimeout(existingTimer);
    reviewActionStatusTimers.delete(status);
    status.textContent = message;
    status.classList.toggle("error", isError);
    status.hidden = false;
    const hideAfter = autoHideMs === null ? (isError ? 6000 : 2600) : autoHideMs;
    if (hideAfter > 0) {
      reviewActionStatusTimers.set(status, window.setTimeout(() => {
        reviewActionStatusTimers.delete(status);
        if (status.isConnected) status.hidden = true;
      }, hideAfter));
    }
  };

  const reviewDecisionPersistence = {
    active: null,
    dirty: false,
    drainPromise: null,
    generation: 0,
    idleWaiters: [],
    lockVersion: 0,
    needsRebase: false,
    paused: false,
    queue: [],
    reconcilePromise: null,
    reconcileTimer: null,
    refreshPromise: null,
    taskId: "",
    workspace: null,
  };

  const reviewViewerIsOpen = () => Boolean(
    document.body.classList.contains("asset-viewer-open")
    || document.querySelector("[data-asset-viewer][open]"),
  );

  const currentReviewWorkspace = () => document.querySelector("[data-review-workspace]");

  const bindReviewDecisionWorkspace = (workspace) => {
    if (!(workspace instanceof HTMLElement)) return null;
    const taskId = workspace.dataset.reviewTaskId || "";
    if (!taskId) return null;
    const state = reviewDecisionPersistence;
    if (state.taskId && state.taskId !== taskId && (state.active || state.queue.length > 0)) {
      return null;
    }
    if (state.taskId !== taskId) {
      state.taskId = taskId;
      state.queue = [];
      state.active = null;
      state.dirty = false;
      state.generation = 0;
      state.needsRebase = false;
      state.paused = false;
    }
    state.workspace = workspace;
    if (!state.dirty && !state.active && state.queue.length === 0) {
      state.lockVersion = integerValue(workspace.dataset.reviewLockVersion, 0);
    }
    return state;
  };

  const reviewDecisionIdempotencyKey = () => {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return `review-ui-${window.crypto.randomUUID()}`;
    }
    const random = Math.random().toString(16).slice(2);
    return `review-ui-${Date.now().toString(16)}-${random}`;
  };

  const decisionCountKey = (decision) => ({
    accept: "reviewAcceptedCount",
    hold: "reviewHeldCount",
    reject: "reviewRejectedCount",
    undecided: "reviewUndecidedCount",
  }[decision] || "reviewUndecidedCount");

  const updateReviewCount = (workspace, decision, delta) => {
    const key = decisionCountKey(decision);
    workspace.dataset[key] = String(Math.max(0, integerValue(workspace.dataset[key], 0) + delta));
  };

  const refreshOptimisticReviewCounts = (workspace) => {
    if (!(workspace instanceof HTMLElement)) return;
    const accepted = integerValue(workspace.dataset.reviewAcceptedCount, 0);
    const rejected = integerValue(workspace.dataset.reviewRejectedCount, 0);
    const target = Math.max(1, integerValue(workspace.dataset.reviewTarget, accepted || 1));
    const acceptedNode = workspace.querySelector('[data-review-count="accept"]');
    const rejectedNode = workspace.querySelector('[data-review-count="reject"]');
    if (acceptedNode) acceptedNode.textContent = String(accepted);
    if (rejectedNode) rejectedNode.textContent = String(rejected);
    const acceptedFilter = workspace.querySelector('[data-review-filter="accept"] span');
    const rejectedFilter = workspace.querySelector('[data-review-filter="reject"] span');
    if (acceptedFilter) acceptedFilter.textContent = String(accepted);
    if (rejectedFilter) rejectedFilter.textContent = String(rejected);
    const keptSummary = workspace.querySelector("[data-review-kept-summary]");
    if (keptSummary) keptSummary.textContent = `${accepted} / ${target} kept`;
    const progress = workspace.querySelector(".review-target-progress progress");
    if (progress instanceof HTMLProgressElement) {
      progress.value = Math.min(accepted, target);
      progress.textContent = `${accepted} / ${target}`;
    }
    const bulkForm = workspace.querySelector("[data-bulk-action-form]");
    if (bulkForm instanceof HTMLFormElement) bulkForm.dataset.acceptedCount = String(accepted);
    const finishButton = workspace.querySelector('[data-review-complete-form] button[type="submit"]');
    if (finishButton instanceof HTMLButtonElement) {
      finishButton.textContent = `Finish set with ${accepted} image${accepted === 1 ? "" : "s"}`;
      finishButton.disabled = accepted < 1
        || accepted > target
        || finishButton.dataset.reviewNonCountReady !== "true";
    }
  };

  const anatomyReasonFor = (form, decision) => {
    const anatomyToggle = form.querySelector("[data-anatomy-training-toggle]");
    const anatomyIssue = form.querySelector("[data-anatomy-training-issue]");
    const reasonInput = form.querySelector('input[name="reason_code"]');
    const anatomyRequested = decision === "reject"
      && anatomyToggle instanceof HTMLInputElement
      && anatomyToggle.checked;
    const anatomyReasons = new Set([
      "anatomy",
      ...Array.from(
        anatomyIssue instanceof HTMLSelectElement ? anatomyIssue.options : [],
      ).map((option) => option.value),
    ]);
    let reason = reasonInput instanceof HTMLInputElement ? reasonInput.value : "";
    if (anatomyRequested) {
      reason = anatomyIssue instanceof HTMLSelectElement
        ? anatomyIssue.value || "anatomy"
        : "anatomy";
    } else if (
      anatomyReasons.has(reason)
      || reason === "sorting_default_accept"
      || (decision !== "accept" && reason === "semantic_severe_override")
    ) {
      reason = "";
    }
    if (reasonInput instanceof HTMLInputElement) reasonInput.value = reason;
    return { anatomyRequested, reason, anatomyReasons };
  };

  const reviewCardSnapshot = (card) => {
    const form = card.querySelector("form[data-review-decision-form]");
    const reason = form?.querySelector('input[name="reason_code"]');
    const anatomyToggle = form?.querySelector("[data-anatomy-training-toggle]");
    const anatomyIssue = form?.querySelector("[data-anatomy-training-issue]");
    const previousAnatomyChecked = form instanceof HTMLFormElement
      ? form.dataset.reviewPreviousAnatomyChecked
      : undefined;
    return {
      anatomyChecked: previousAnatomyChecked === "true"
        ? true
        : previousAnatomyChecked === "false"
          ? false
          : anatomyToggle instanceof HTMLInputElement ? anatomyToggle.checked : false,
      anatomyIssue: anatomyIssue instanceof HTMLSelectElement ? anatomyIssue.value : "",
      anatomySavedIssue: anatomyIssue instanceof HTMLSelectElement
        ? anatomyIssue.dataset.savedAnatomyIssue || ""
        : "",
      decision: card.dataset.decision || "undecided",
      reason: reason instanceof HTMLInputElement ? reason.value : "",
    };
  };

  const applyActiveReviewFilterToCard = (workspace, card) => {
    if (!(workspace instanceof HTMLElement) || !(card instanceof HTMLElement)) return;
    const activeFilter = workspace.querySelector("[data-review-filter].active");
    if (!(activeFilter instanceof HTMLElement)) return;
    const filter = activeFilter.dataset.reviewFilter || "all";
    const batch = workspace.querySelector("[data-review-batch]")?.value;
    card.hidden = !reviewMatches(card, filter, batch);
  };

  const applyReviewCardDecision = (card, decision, reason = "") => {
    if (!(card instanceof HTMLElement)) return;
    const previousDecision = card.dataset.decision || "undecided";
    if (card.hasAttribute("data-review-deferred")) {
      if (previousDecision === decision && !reason) return;
      hydrateReviewCard(card);
    }
    const workspace = card.closest("[data-review-workspace]");
    if (workspace instanceof HTMLElement && previousDecision !== decision) {
      updateReviewCount(workspace, previousDecision, -1);
      updateReviewCount(workspace, decision, 1);
    }
    card.dataset.decision = decision;
    ["accept", "reject", "hold", "undecided"].forEach((value) => {
      card.classList.toggle(`decision-${value}`, value === decision);
    });
    const chip = card.querySelector("[data-review-decision-chip]");
    if (chip instanceof HTMLElement) {
      ["accept", "reject", "hold", "undecided"].forEach((value) => {
        chip.classList.toggle(value, value === decision);
      });
      chip.textContent = decision === "accept"
        ? "kept"
        : decision === "reject" ? "rejected" : decision;
    }
    card.querySelectorAll("button[data-decision]").forEach((button) => {
      if (button instanceof HTMLButtonElement) button.hidden = button.dataset.decision === decision;
    });
    const form = card.querySelector("form[data-review-decision-form]");
    const reasonInput = form?.querySelector('input[name="reason_code"]');
    if (reasonInput instanceof HTMLInputElement) reasonInput.value = reason;
    const anatomyToggle = form?.querySelector("[data-anatomy-training-toggle]");
    const anatomyIssue = form?.querySelector("[data-anatomy-training-issue]");
    const allowedAnatomyReasons = new Set(Array.from(
      anatomyIssue instanceof HTMLSelectElement ? anatomyIssue.options : [],
    ).map((option) => option.value));
    const anatomyReason = decision === "reject" && allowedAnatomyReasons.has(reason)
      ? reason
      : "";
    if (anatomyToggle instanceof HTMLInputElement) anatomyToggle.checked = Boolean(anatomyReason);
    if (anatomyIssue instanceof HTMLSelectElement) {
      anatomyIssue.value = anatomyReason || "anatomy";
      anatomyIssue.dataset.savedAnatomyIssue = anatomyReason;
    }
    const anatomyChip = card.querySelector("[data-anatomy-provisional-chip]");
    if (anatomyChip instanceof HTMLElement) {
      anatomyChip.hidden = !anatomyReason;
      anatomyChip.textContent = anatomyReason
        ? `Anatomy: ${anatomyReason.replaceAll("_", " ")} · provisional`
        : "";
    }
    if (workspace instanceof HTMLElement) {
      applyActiveReviewFilterToCard(workspace, card);
      refreshOptimisticReviewCounts(workspace);
      const selectedCheckbox = workspace.querySelector(
        'input[type="checkbox"][name="asset_id"]:checked',
      );
      if (selectedCheckbox instanceof HTMLInputElement) {
        selectedCheckbox.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }
  };

  const restoreReviewCardSnapshot = (card, snapshot) => {
    applyReviewCardDecision(card, snapshot.decision, snapshot.reason);
    const form = card.querySelector("form[data-review-decision-form]");
    const anatomyToggle = form?.querySelector("[data-anatomy-training-toggle]");
    const anatomyIssue = form?.querySelector("[data-anatomy-training-issue]");
    if (anatomyToggle instanceof HTMLInputElement) anatomyToggle.checked = snapshot.anatomyChecked;
    if (anatomyIssue instanceof HTMLSelectElement) {
      anatomyIssue.value = snapshot.anatomyIssue;
      anatomyIssue.dataset.savedAnatomyIssue = snapshot.anatomySavedIssue;
    }
  };

  const updateReviewSaveStatus = (message = "", stateName = "") => {
    const state = reviewDecisionPersistence;
    const workspace = state.workspace?.isConnected ? state.workspace : currentReviewWorkspace();
    if (!(workspace instanceof HTMLElement)) return;
    const status = workspace.querySelector("[data-review-save-status]");
    if (!(status instanceof HTMLElement)) return;
    const pending = state.queue.length;
    status.hidden = !message && pending === 0;
    status.textContent = message || (pending
      ? `Saving ${pending} change${pending === 1 ? "" : "s"}…`
      : "");
    status.classList.toggle("is-retrying", stateName === "retrying");
    status.classList.toggle("is-error", stateName === "error");
  };

  const setReviewCardPending = (assetId, pending, stateName = "pending") => {
    const card = document.getElementById(`asset-${assetId}`);
    if (!(card instanceof HTMLElement)) return;
    const count = Math.max(0, integerValue(card.dataset.reviewPendingCount, 0) + pending);
    card.dataset.reviewPendingCount = String(count);
    if (count > 0) {
      card.dataset.reviewSaveState = stateName;
    } else {
      delete card.dataset.reviewSaveState;
      delete card.dataset.reviewPendingCount;
    }
    const chip = card.querySelector("[data-review-save-chip]");
    if (chip instanceof HTMLElement) {
      chip.hidden = count === 0;
      chip.textContent = stateName === "retrying" ? "Waiting to save" : "Saving";
      chip.classList.toggle("is-retrying", stateName === "retrying");
    }
  };

  const resolveReviewDecisionIdle = () => {
    const state = reviewDecisionPersistence;
    if (state.active || state.queue.length > 0) return;
    const waiters = state.idleWaiters.splice(0);
    waiters.forEach((resolve) => resolve());
  };

  const waitForReviewDecisionIdle = () => {
    const state = reviewDecisionPersistence;
    if (!state.active && state.queue.length === 0) return Promise.resolve();
    return new Promise((resolve) => state.idleWaiters.push(resolve));
  };

  const retryDelay = (retryCount) => REVIEW_DECISION_RETRY_DELAYS_MS[
    Math.min(retryCount, REVIEW_DECISION_RETRY_DELAYS_MS.length - 1)
  ];

  const delay = (milliseconds) => new Promise((resolve) => {
    window.setTimeout(resolve, milliseconds);
  });

  const compactReviewSummary = async (state) => {
    try {
      const response = await fetch(`/api/v1/review-tasks/${encodeURIComponent(state.taskId)}`, {
        credentials: "same-origin",
        cache: "no-store",
        headers: { Accept: "application/json" },
      });
      if (!response.ok) return false;
      const payload = await response.json();
      if (!isRecord(payload) || !Array.isArray(payload.assets)) return false;
      state.lockVersion = integerValue(payload.lock_version, state.lockVersion);
      const workspace = state.workspace?.isConnected ? state.workspace : currentReviewWorkspace();
      if (!(workspace instanceof HTMLElement)) return false;
      payload.assets.forEach((asset) => {
        if (!isRecord(asset) || !asset.asset_id) return;
        const card = document.getElementById(`asset-${asset.asset_id}`);
        if (card instanceof HTMLElement) {
          applyReviewCardDecision(card, asset.decision || "undecided", asset.reason_code || "");
        }
      });
      workspace.dataset.reviewLockVersion = String(state.lockVersion);
      workspace.dataset.reviewAcceptedCount = String(integerValue(payload.accepted_count, 0));
      workspace.dataset.reviewRejectedCount = String(integerValue(payload.rejected_count, 0));
      workspace.dataset.reviewHeldCount = String(integerValue(payload.held_count, 0));
      workspace.dataset.reviewUndecidedCount = String(integerValue(payload.undecided_count, 0));
      refreshOptimisticReviewCounts(workspace);
      return true;
    } catch (_error) {
      return false;
    }
  };

  const rejectQueuedReviewDecisions = async (reason) => {
    const state = reviewDecisionPersistence;
    const rejected = state.queue.splice(0);
    state.active = null;
    [...rejected].reverse().forEach((command) => {
      const card = document.getElementById(`asset-${command.assetId}`);
      if (card instanceof HTMLElement) restoreReviewCardSnapshot(card, command.snapshot);
    });
    rejected.forEach((command) => {
      setReviewCardPending(command.assetId, -1);
      document.dispatchEvent(new CustomEvent("gen-automation:review-action-settled", {
        detail: {
          assetId: command.assetId,
          anatomyRequested: command.anatomyRequested,
          commandId: command.id,
          decision: command.decision,
          reason,
          success: false,
        },
      }));
    });
    state.paused = true;
    state.needsRebase = false;
    updateReviewSaveStatus("Review changed elsewhere; reconciling before saving more…", "error");
    const reconciled = await compactReviewSummary(state);
    state.paused = !reconciled;
    state.dirty = true;
    if (reconciled) {
      if (state.queue.length > 0) applyRebasedReviewDecisions(state);
      updateReviewSaveStatus("Review reconciled. New changes can continue.");
      if (state.queue.length > 0) void drainReviewDecisionQueue();
    } else {
      state.needsRebase = state.queue.length > 0;
      updateReviewSaveStatus("Could not reconcile yet. Keep reviewing; saving will retry.", "error");
      scheduleReviewDecisionReconciliation();
    }
    resolveReviewDecisionIdle();
  };

  const applyRebasedReviewDecisions = (state) => {
    state.queue.forEach((command) => {
      const card = document.getElementById(`asset-${command.assetId}`);
      if (card instanceof HTMLElement) {
        command.snapshot = reviewCardSnapshot(card);
        applyReviewCardDecision(card, command.decision, command.reason);
      }
      command.expectedLockVersion = null;
      command.idempotencyKey = reviewDecisionIdempotencyKey();
      command.requestBody = null;
      command.retryCount = 0;
    });
    state.needsRebase = false;
  };

  const rebaseQueuedReviewDecisions = async () => {
    const state = reviewDecisionPersistence;
    state.active = null;
    state.paused = true;
    state.needsRebase = true;
    updateReviewSaveStatus(
      "Review state changed while saving; reconciling queued choices\u2026",
      "retrying",
    );
    const reconciled = await compactReviewSummary(state);
    if (!reconciled) {
      updateReviewSaveStatus(
        "Queued choices are safe and waiting for the review state to reconnect.",
        "retrying",
      );
      scheduleReviewDecisionReconciliation();
      return;
    }
    applyRebasedReviewDecisions(state);
    state.paused = false;
    updateReviewSaveStatus();
    void drainReviewDecisionQueue();
  };

  function scheduleReviewDecisionReconciliation(delayMs = 2500) {
    const state = reviewDecisionPersistence;
    if (!state.paused || state.reconcilePromise || state.reconcileTimer !== null) return;
    state.reconcileTimer = window.setTimeout(() => {
      state.reconcileTimer = null;
      let reconciled = false;
      state.reconcilePromise = compactReviewSummary(state).then((result) => {
        if (result) {
          reconciled = true;
          if (state.needsRebase) applyRebasedReviewDecisions(state);
          state.paused = false;
          updateReviewSaveStatus();
          void drainReviewDecisionQueue();
        }
      }).finally(() => {
        state.reconcilePromise = null;
        if (!reconciled) scheduleReviewDecisionReconciliation(5000);
      });
    }, delayMs);
  }

  const sendReviewDecision = async (command, state) => {
    if (!command.requestBody) {
      command.expectedLockVersion = state.lockVersion;
      command.requestBody = JSON.stringify({
        asset_id: command.assetId,
        decision: command.decision,
        expected_lock_version: command.expectedLockVersion,
        reason_code: command.reason || null,
        note: command.note || null,
      });
    }
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    const timeoutId = controller ? window.setTimeout(
      () => controller.abort(),
      REVIEW_DECISION_REQUEST_TIMEOUT_MS,
    ) : null;
    const options = {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      redirect: "follow",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "Idempotency-Key": command.idempotencyKey,
        "X-CSRF-Token": command.csrfToken,
      },
      body: command.requestBody,
    };
    if (controller) options.signal = controller.signal;
    try {
      const response = await fetch(
        `/api/v1/review-tasks/${encodeURIComponent(state.taskId)}/decisions`,
        options,
      );
      if (response.status === 401) return { kind: "authentication", response };
      if (response.status >= 500 || [408, 425, 429].includes(response.status)) {
        return { kind: "retry" };
      }
      if (!response.ok) return { kind: "definitive", response };
      const payload = await response.json();
      if (
        !isRecord(payload)
        || String(payload.asset_id || "") !== command.assetId
        || payload.decision !== command.decision
        || integerValue(payload.task_lock_version, 0) <= command.expectedLockVersion
      ) {
        return { kind: "retry" };
      }
      return { kind: "success", payload };
    } catch (_error) {
      return { kind: "retry" };
    } finally {
      if (timeoutId !== null) window.clearTimeout(timeoutId);
    }
  };

  const drainReviewDecisionQueue = () => {
    const state = reviewDecisionPersistence;
    if (
      state.drainPromise
      || state.paused
      || reviewActionRequestActive
      || reviewCompletionRequestActive
    ) return state.drainPromise || Promise.resolve();
    state.drainPromise = (async () => {
      while (!state.paused && state.queue.length > 0) {
        const command = state.queue[0];
        state.active = command;
        const result = await sendReviewDecision(command, state);
        if (result.kind === "retry") {
          command.retryCount += 1;
          setReviewCardPending(command.assetId, 0, "retrying");
          updateReviewSaveStatus(
            `Connection interrupted. ${state.queue.length} change${state.queue.length === 1 ? "" : "s"} waiting; retrying…`,
            "retrying",
          );
          await delay(retryDelay(command.retryCount));
          continue;
        }
        if (result.kind === "authentication") {
          persistSamePageScroll();
          window.location.assign("/login");
          return;
        }
        if (result.kind === "definitive") {
          if (result.response?.status === 409) {
            await rebaseQueuedReviewDecisions();
          } else {
            await rejectQueuedReviewDecisions("request");
          }
          return;
        }

        state.lockVersion = integerValue(result.payload.task_lock_version, state.lockVersion + 1);
        state.queue.shift();
        state.active = null;
        command.retryCount = 0;
        setReviewCardPending(command.assetId, -1);
        document.dispatchEvent(new CustomEvent("gen-automation:review-action-settled", {
          detail: {
            assetId: command.assetId,
            anatomyRequested: command.anatomyRequested,
            commandId: command.id,
            decision: command.decision,
            success: true,
          },
        }));
        updateReviewSaveStatus();
      }
    })().finally(() => {
      state.active = null;
      state.drainPromise = null;
      resolveReviewDecisionIdle();
      if (!state.paused && state.queue.length > 0) void drainReviewDecisionQueue();
    });
    return state.drainPromise;
  };

  const enqueueReviewDecision = (form, submitter, workspace) => {
    const state = bindReviewDecisionWorkspace(workspace);
    const card = form.closest("[data-review-asset]");
    const assetIdField = form.querySelector('input[name="asset_id"]');
    const csrfField = form.querySelector('input[name="csrf_token"]');
    const assetId = form.dataset.assetId
      || (assetIdField instanceof HTMLInputElement ? assetIdField.value : "");
    const decision = submitter instanceof HTMLButtonElement
      ? submitter.dataset.decision || submitter.value
      : "";
    if (!state
        || !(card instanceof HTMLElement)
        || !(csrfField instanceof HTMLInputElement)
        || !csrfField.value
        || !assetId
        || !["accept", "reject", "hold"].includes(decision)) return false;

    const snapshot = reviewCardSnapshot(card);
    const { anatomyRequested, reason } = anatomyReasonFor(form, decision);
    const noteField = form.querySelector('[name="note"]');
    const commandId = reviewDecisionIdempotencyKey();
    const command = {
      anatomyRequested,
      assetId,
      csrfToken: csrfField.value,
      decision,
      expectedLockVersion: null,
      id: commandId,
      idempotencyKey: commandId,
      note: noteField instanceof HTMLInputElement || noteField instanceof HTMLTextAreaElement
        ? noteField.value
        : "",
      reason,
      requestBody: null,
      retryCount: 0,
      snapshot,
    };
    document.dispatchEvent(new CustomEvent("studio:decide", {detail:{assetId, previous:snapshot.decision, decision, annotated: Boolean(snapshot.reason || snapshot.note || anatomyRequested || reason || command.note)}}));
    applyReviewCardDecision(card, decision, reason);
    setReviewCardPending(assetId, 1);
    state.queue.push(command);
    state.dirty = true;
    state.generation += 1;
    updateReviewSaveStatus();
    document.dispatchEvent(new CustomEvent("gen-automation:review-action-optimistic", {
      detail: {
        anatomyRequested,
        assetId,
        commandId: command.id,
        decision,
        reason,
      },
    }));
    void drainReviewDecisionQueue();
    return true;
  };

  async function ensureReviewAuthoritativeRefresh({ force = false } = {}) {
    const state = reviewDecisionPersistence;
    if (!state.dirty) return true;
    if (state.active || state.queue.length > 0) await waitForReviewDecisionIdle();
    if (!state.dirty) return true;
    if (reviewViewerIsOpen() && !force) return false;
    if (state.refreshPromise) return state.refreshPromise;

    const generation = state.generation;
    const workspace = state.workspace?.isConnected ? state.workspace : currentReviewWorkspace();
    if (!(workspace instanceof HTMLElement)) return false;
    const stateAnchorForm = workspace.querySelector(
      "[data-review-complete-form], [data-bulk-action-form], [data-review-decision-form]",
    );
    let viewState = stateAnchorForm instanceof HTMLFormElement
      ? captureReviewViewState(stateAnchorForm, null)
      : null;
    if (viewState) viewState.clearSelection = false;
    updateReviewSaveStatus("Syncing the reviewed set…");
    state.refreshPromise = (async () => {
      try {
        const response = await fetch(window.location.href, {
          credentials: "same-origin",
          cache: "no-store",
          headers: { Accept: "text/html", "X-Requested-With": "fetch", "X-Review-Patch": "1" },
        });
        if (!response.ok) return false;
        const parsed = new DOMParser().parseFromString(await response.text(), "text/html");
        let nextWorkspace = parsed.querySelector("[data-review-workspace]");
        if (!(nextWorkspace instanceof HTMLElement)) return false;
        if (
          state.generation !== generation
          || state.active
          || state.queue.length > 0
          || (reviewViewerIsOpen() && !force)
        ) {
          return false;
        }
        const latestAnchorForm = workspace.querySelector(
          "[data-review-complete-form], [data-bulk-action-form], [data-review-decision-form]",
        );
        if (latestAnchorForm instanceof HTMLFormElement) {
          viewState = captureReviewViewState(latestAnchorForm, null);
          viewState.clearSelection = false;
        }
        if (patchReviewGrid(workspace, nextWorkspace)) {
          nextWorkspace = workspace;
        } else {
          preserveReviewMedia(workspace, nextWorkspace);
          workspace.replaceWith(nextWorkspace);
        }
        if (viewState) restoreReviewViewState(nextWorkspace, viewState);
        bindReviewDecisionWorkspace(nextWorkspace);
        state.lockVersion = integerValue(nextWorkspace.dataset.reviewLockVersion, state.lockVersion);
        state.dirty = false;
        state.needsRebase = false;
        state.paused = false;
        if (state.reconcileTimer !== null) window.clearTimeout(state.reconcileTimer);
        state.reconcileTimer = null;
        updateReviewSaveStatus();
        return true;
      } catch (_error) {
        return false;
      }
    })().finally(() => {
      state.refreshPromise = null;
    });
    return state.refreshPromise;
  }

  const reviewFormIdentity = (form, submitter) => ({
    action: submitter instanceof HTMLButtonElement && submitter.name === "action"
      ? submitter.value
      : "",
    assetId: form.dataset.assetId || "",
    decision: submitter instanceof HTMLButtonElement ? submitter.dataset.decision || "" : "",
    kind: form.matches("[data-bulk-action-form]")
      ? "bulk"
      : form.matches("[data-x-selection-form]")
        ? "x"
        : form.matches("[data-review-complete-form]")
          ? "complete"
          : form.matches("[data-review-cancel-form]") ? "cancel" : "feedback",
  });

  const findReviewFormAfterRefresh = (identity) => {
    if (identity.kind === "bulk") return document.querySelector("[data-bulk-action-form]");
    if (identity.kind === "complete") return document.querySelector("[data-review-complete-form]");
    if (identity.kind === "cancel") return document.querySelector("[data-review-cancel-form]");
    if (identity.kind === "x") {
      hydrateReviewCard(document.getElementById(`asset-${identity.assetId}`));
      return Array.from(document.querySelectorAll("[data-x-selection-form]")).find(
        (form) => form.dataset.assetId === identity.assetId,
      ) || null;
    }
    return null;
  };

  const findReviewSubmitterAfterRefresh = (form, identity) => {
    if (!(form instanceof HTMLFormElement)) return null;
    if (identity.action) {
      return Array.from(form.querySelectorAll('button[name="action"]')).find(
        (button) => button.value === identity.action,
      ) || null;
    }
    if (identity.decision) {
      return form.querySelector(`button[data-decision="${identity.decision}"]`);
    }
    return form.querySelector('button[type="submit"]');
  };

  const prepareReviewMutationForm = async (form, submitter) => {
    if (form.dataset.reviewQueuePrepared === "true") {
      delete form.dataset.reviewQueuePrepared;
      return true;
    }
    const state = bindReviewDecisionWorkspace(form.closest("[data-review-workspace]"));
    if (!state || (!state.dirty && !state.active && state.queue.length === 0)) return true;
    const identity = reviewFormIdentity(form, submitter);
    await waitForReviewDecisionIdle();
    let refreshed = await ensureReviewAuthoritativeRefresh({ force: true });
    if (!refreshed && state.dirty) refreshed = await ensureReviewAuthoritativeRefresh({ force: true });
    if (!refreshed) {
      updateReviewSaveStatus("Review changes are saved, but controls could not refresh. Try again.", "error");
      return false;
    }
    const freshForm = findReviewFormAfterRefresh(identity);
    const freshSubmitter = findReviewSubmitterAfterRefresh(freshForm, identity);
    if (!(freshForm instanceof HTMLFormElement)) return false;
    freshForm.dataset.reviewQueuePrepared = "true";
    freshForm.requestSubmit(freshSubmitter instanceof HTMLElement ? freshSubmitter : undefined);
    return false;
  };

  window.addEventListener("online", () => {
    const state = reviewDecisionPersistence;
    if (state.paused) scheduleReviewDecisionReconciliation(0);
  });
  window.addEventListener("beforeunload", (event) => {
    const state = reviewDecisionPersistence;
    if (!state.active && state.queue.length === 0) return;
    event.preventDefault();
    event.returnValue = "";
  });

  const attachCompletionInspectionIds = (form, assetIds) => {
    form.querySelectorAll("[data-completion-inspection-id]").forEach((field) => field.remove());
    [...new Set(Array.from(assetIds || [], String).filter(Boolean))].forEach((assetId) => {
      const field = document.createElement("input");
      field.type = "hidden";
      field.name = "inspected_asset_id";
      field.value = assetId;
      field.dataset.completionInspectionId = "";
      form.append(field);
    });
  };

  const captureCompletionInspectionIds = (form) => {
    document.dispatchEvent(new CustomEvent("gen-automation:inspection-completion-handoff", {
      detail: {
        includeAssetIds(assetIds) {
          attachCompletionInspectionIds(form, assetIds);
        },
      },
    }));
  };

  function initializeReviewCompletionInspectionFlush() {
    document.addEventListener("submit", async (event) => {
      const form = event.target;
      if (!(form instanceof HTMLFormElement) || !form.matches("[data-review-complete-form]")) {
        return;
      }
      event.preventDefault();
      const submitter = event.submitter instanceof HTMLButtonElement ? event.submitter : null;
      if (!(await prepareReviewMutationForm(form, submitter))) return;
      if (form.dataset.completionSubmitting === "true") return;

      const workspace = form.closest("[data-review-workspace]");
      const originalLabel = submitter?.textContent || "Finish set";
      form.dataset.completionSubmitting = "true";
      reviewCompletionRequestActive = true;
      if (submitter) {
        submitter.textContent = "Finishing set...";
        submitter.disabled = true;
      }
      if (workspace instanceof HTMLElement) {
        workspace.setAttribute("aria-busy", "true");
        showReviewActionStatus(
          workspace,
          "Finishing set...",
          false,
          0,
        );
      }
      captureCompletionInspectionIds(form);

      const body = new URLSearchParams();
      new FormData(form).forEach((value, name) => {
        if (typeof value === "string") body.append(name, value);
      });
      const configuredAction = new URL(
        form.getAttribute("action") || window.location.href,
        document.baseURI,
      );
      const action = new URL(
        `${configuredAction.pathname}${configuredAction.search}`,
        window.location.origin,
      ).href;
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      const timeoutId = controller ? window.setTimeout(
        () => controller.abort(),
        REVIEW_COMPLETION_TIMEOUT_MS,
      ) : null;
      let navigationStarted = false;

      try {
        const options = {
          method: "POST",
          credentials: "same-origin",
          redirect: "follow",
          headers: {
            Accept: "text/html",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "X-Requested-With": "fetch",
          },
          body,
        };
        if (controller) options.signal = controller.signal;
        const response = await fetch(action, options);
        const destination = new URL(response.url || action, window.location.href);
        if (response.status === 401 || destination.pathname === "/login") {
          persistSamePageScroll();
          navigationStarted = true;
          window.location.assign(destination.href);
          return;
        }
        if (!response.ok) {
          if (workspace instanceof HTMLElement) {
            showReviewActionStatus(
              workspace,
              response.status === 409 || response.status === 503
                ? "Finishing briefly conflicted with another save. Nothing was lost; click Finish again."
                : "The set could not be finished. Nothing was lost; click Finish again.",
              true,
              0,
            );
          }
          return;
        }
        persistSamePageScroll();
        navigationStarted = true;
        window.location.assign(destination.href);
      } catch (error) {
        const timedOut = error && typeof error === "object" && error.name === "AbortError";
        if (workspace instanceof HTMLElement) {
          showReviewActionStatus(
            workspace,
            timedOut
              ? "Finishing took too long and was stopped safely. Nothing was lost; click Finish again."
              : "The connection was interrupted while finishing. Nothing was lost; click Finish again.",
            true,
            0,
          );
        }
      } finally {
        if (timeoutId !== null) window.clearTimeout(timeoutId);
        if (!navigationStarted && form.isConnected) {
          reviewCompletionRequestActive = false;
          delete form.dataset.completionSubmitting;
          if (workspace instanceof HTMLElement) workspace.removeAttribute("aria-busy");
          if (submitter?.isConnected) {
            submitter.textContent = originalLabel;
            submitter.disabled = false;
          }
          if (reviewDecisionPersistence.queue.length > 0) {
            void drainReviewDecisionQueue();
          }
        }
      }
    });
  }

  function initializeReviewActions() {
    if (!document.querySelector("[data-review-workspace]")) return;

    document.addEventListener("submit", async (event) => {
      const form = event.target;
      if (!(form instanceof HTMLFormElement) || !form.matches(REVIEW_ACTION_FORM_SELECTOR)) {
        return;
      }
      event.preventDefault();

      const workspace = form.closest("[data-review-workspace]");
      if (!(workspace instanceof HTMLElement)) return;
      const submitter = event.submitter instanceof HTMLButtonElement
        ? event.submitter
        : null;
      if (form.matches("[data-review-decision-form]")) {
        enqueueReviewDecision(form, submitter, workspace);
        return;
      }
      if (!(await prepareReviewMutationForm(form, submitter))) return;

      const assetIdField = form.querySelector('input[name="asset_id"]');
      const assetId = form.dataset.assetId
        || (assetIdField instanceof HTMLInputElement ? assetIdField.value : "");
      const decision = submitter?.dataset.decision || "";
      const anatomyRequested = false;

      if (reviewActionRequestActive) {
        showReviewActionStatus(workspace, "The previous review action is still saving.", true);
        document.dispatchEvent(new CustomEvent("gen-automation:review-action-settled", {
          detail: { assetId, anatomyRequested, decision, success: false, reason: "busy" },
        }));
        return;
      }

      const selectedCount = form.matches("[data-bulk-action-form]")
        ? Array.from(
          document.querySelectorAll('input[type="checkbox"][name="asset_id"]:checked'),
        ).filter((input) => input.form === form).length
        : 1;
      const viewState = captureReviewViewState(form, submitter);
      const body = new URLSearchParams();
      new FormData(form).forEach((value, name) => {
        if (typeof value === "string") body.append(name, value);
      });
      if (submitter?.name) body.append(submitter.name, submitter.value);

      reviewActionRequestActive = true;
      let actionSucceeded = false;
      let actionFailure = "request";
      workspace.setAttribute("aria-busy", "true");
      if (submitter) submitter.disabled = true;
      try {
        const response = await fetch(form.action, {
          method: "POST",
          credentials: "same-origin",
          redirect: "follow",
          headers: {
            Accept: "text/html",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "X-Review-Patch": "1",
            "X-Requested-With": "fetch",
          },
          body,
        });
        const destination = new URL(response.url, window.location.href);
        if (response.status === 401 || destination.pathname === "/login") {
          actionFailure = "authentication";
          persistSamePageScroll();
          window.location.assign(destination.href);
          return;
        }
        if (!response.ok) {
          actionFailure = response.status === 409 ? "conflict" : "server";
          showReviewActionStatus(
            workspace,
            response.status === 409
              ? "This review changed in another tab. Refresh once, then continue."
              : "The review action could not be saved. Nothing was changed in this view.",
            true,
          );
          return;
        }

        const parsed = new DOMParser().parseFromString(await response.text(), "text/html");
        let nextWorkspace = parsed.querySelector("[data-review-workspace]");
        if (!(nextWorkspace instanceof HTMLElement)) {
          actionFailure = "navigation";
          persistSamePageScroll();
          window.location.assign(destination.href);
          return;
        }

        if (patchReviewGrid(workspace, nextWorkspace)) {
          nextWorkspace = workspace;
        } else {
          preserveReviewMedia(workspace, nextWorkspace);
          workspace.replaceWith(nextWorkspace);
        }
        restoreReviewViewState(nextWorkspace, viewState);
        const state = bindReviewDecisionWorkspace(nextWorkspace);
        if (state) {
          state.lockVersion = integerValue(
            nextWorkspace.dataset.reviewLockVersion,
            state.lockVersion,
          );
          if (state.queue.length > 0) {
            applyRebasedReviewDecisions(state);
            state.queue.forEach((command) => setReviewCardPending(command.assetId, 1));
            state.dirty = true;
          } else {
            state.dirty = false;
          }
        }
        showReviewActionStatus(
          nextWorkspace,
          reviewActionLabel(form, submitter, selectedCount),
        );
        actionSucceeded = true;
      } catch (_error) {
        actionFailure = "network";
        showReviewActionStatus(
          workspace,
          "The connection was interrupted. Your position is unchanged; try the action again.",
          true,
        );
      } finally {
        reviewActionRequestActive = false;
        if (workspace.isConnected) workspace.removeAttribute("aria-busy");
        if (submitter?.isConnected) submitter.disabled = false;
        document.dispatchEvent(new CustomEvent("gen-automation:review-action-settled", {
          detail: {
            assetId,
            anatomyRequested,
            decision,
            success: actionSucceeded,
            reason: actionSucceeded ? "" : actionFailure,
          },
        }));
        if (reviewDecisionPersistence.queue.length > 0) {
          void drainReviewDecisionQueue();
        }
      }
    });
  }

  const isRecord = (value) => (
    value !== null && typeof value === "object" && !Array.isArray(value)
  );

  const hasOwn = (value, key) => Object.prototype.hasOwnProperty.call(value, key);

  const safeScalar = (value) => (
    typeof value === "string" || typeof value === "number" || typeof value === "boolean"
      ? value
      : undefined
  );

  const safeFields = (value, names) => {
    if (!isRecord(value)) return {};
    const result = {};
    names.forEach((name) => {
      if (!hasOwn(value, name)) return;
      const selected = safeScalar(value[name]);
      if (selected !== undefined) result[name] = selected;
    });
    return result;
  };

  const safeArray = (value, projector) => {
    if (!Array.isArray(value)) return [];
    return value.map(projector).filter((item) => item !== null);
  };

  const safePrompt = (value) => {
    if (!isRecord(value)) return null;
    const prompt = safeFields(value, [
      "source",
      "resolved",
      "source_sha256",
      "resolved_sha256",
      "inherited",
    ]);
    return Object.keys(prompt).length > 0 ? prompt : null;
  };

  function sanitizedGenerationDetails(value) {
    if (!isRecord(value) || value.available !== true) return { available: false };

    const compositionSource = isRecord(value.composition) ? value.composition : {};
    const compositionMode = ["duo", "trio"].includes(compositionSource.mode)
      ? compositionSource.mode
      : "single";
    const composition = {
      mode: compositionMode,
      ...safeFields(compositionSource, [
        "contract_version",
        "preset_id",
        "isolation_mode",
        "quality_mode",
      ]),
    };
    const promptSource = isRecord(value.prompts) ? value.prompts : {};
    const prompts = {};
    const controlledPromptNames = new Set([
      "character_a",
      "character_b",
      "character_c",
      "character_a_pose",
      "character_b_pose",
      "character_c_pose",
      "character_a_negative",
      "character_b_negative",
      "character_c_negative",
      "interaction",
      "camera",
    ]);
    const characterCPromptNames = new Set([
      "character_c",
      "character_c_pose",
      "character_c_negative",
    ]);
    [
      "positive",
      "character_a",
      "character_b",
      "character_c",
      "character_a_pose",
      "character_b_pose",
      "character_c_pose",
      "character_a_negative",
      "character_b_negative",
      "character_c_negative",
      "interaction",
      "camera",
      "negative",
      "detailer_positive",
      "detailer_negative",
    ].forEach((name) => {
      if (controlledPromptNames.has(name) && compositionMode === "single") return;
      if (characterCPromptNames.has(name) && compositionMode !== "trio") return;
      const prompt = safePrompt(promptSource[name]);
      if (prompt !== null) prompts[name] = prompt;
    });

    const checkpoint = safeFields(value.checkpoint, ["name", "sha256"]);
    const loras = safeArray(value.loras, (item) => {
      const selected = safeFields(item, ["name", "sha256", "weight"]);
      return Object.keys(selected).length > 0 ? selected : null;
    });
    const wildcardSource = isRecord(value.wildcards) ? value.wildcards : {};
    const wildcardVersions = safeArray(wildcardSource.versions, (item) => {
      const selected = safeFields(item, [
        "name",
        "library_id",
        "version_id",
        "version_no",
        "entries_sha256",
        "entry_count",
      ]);
      return Object.keys(selected).length > 0 ? selected : null;
    });
    const wildcardSelections = safeArray(wildcardSource.selections, (item) => {
      const selected = safeFields(item, [
        "field",
        "occurrence",
        "depth",
        "name",
        "version_id",
        "version_no",
        "entries_sha256",
        "entry_index",
        "entry_sha256",
      ]);
      return Object.keys(selected).length > 0 ? selected : null;
    });
    return {
      available: true,
      asset: safeFields(value.asset, ["id", "width", "height", "image_format", "sha256"]),
      job: safeFields(value.job, [
        "id",
        "release_version_id",
        "ordinal",
        "state",
        "expected_output_count",
      ]),
      provider: safeFields(value.provider, ["name"]),
      output: safeFields(value.output, ["index"]),
      batch: value.batch === null
        ? null
        : safeFields(value.batch, ["index", "name", "image_offset", "image_count"]),
      composition,
      prompts,
      sampling: safeFields(value.sampling, [
        "seed",
        "width",
        "height",
        "steps",
        "cfg",
        "sampler",
        "scheduler",
        "clip_skip",
      ]),
      hires: safeFields(value.hires, ["enabled", "scale", "denoise", "upscale_method"]),
      detailer: safeFields(value.detailer, [
        "enabled",
        "steps",
        "guide_size",
        "max_size",
        "denoise",
        "bbox_threshold",
        "bbox_dilation",
        "bbox_crop_factor",
        "feather",
      ]),
      checkpoint,
      loras,
      workflow: safeFields(value.workflow, ["name", "version", "sha256"]),
      wildcards: {
        ...safeFields(wildcardSource, ["schema_version"]),
        versions: wildcardVersions,
        selections: wildcardSelections,
      },
      integrity: safeFields(value.integrity, [
        "asset_sha256",
        "job_parameters_sha256",
        "release_specification_sha256",
        "approval_snapshot_sha256",
      ]),
    };
  }

  const createNode = (tagName, className, textValue) => {
    const node = document.createElement(tagName);
    if (className) node.className = className;
    if (textValue !== undefined) node.textContent = String(textValue);
    return node;
  };

  const hasDisplayValue = (value) => (
    value !== undefined && value !== null && value !== ""
  );

  const displayValue = (value) => {
    if (value === true) return "Yes";
    if (value === false) return "No";
    return hasDisplayValue(value) ? String(value) : "Not set";
  };

  const addSection = (parent, heading) => {
    const section = createNode("section", "generation-settings-section");
    section.append(createNode("h3", "", heading));
    parent.append(section);
    return section;
  };

  const addGrid = (parent, entries) => {
    const visible = entries.filter(
      (entry) => entry && entry.length === 2 && entry[1] !== undefined,
    );
    if (visible.length === 0) return null;
    const grid = createNode("dl", "generation-settings-grid");
    visible.forEach(([label, value]) => {
      const item = createNode("div", "generation-setting");
      item.append(createNode("dt", "", label));
      item.append(createNode("dd", "", displayValue(value)));
      grid.append(item);
    });
    parent.append(grid);
    return grid;
  };

  const fallbackCopyText = (value) => {
    const field = document.createElement("textarea");
    field.value = value;
    field.setAttribute("readonly", "");
    field.style.position = "fixed";
    field.style.opacity = "0";
    document.body.append(field);
    field.select();
    const copied = document.execCommand("copy");
    field.remove();
    return copied;
  };

  const copyText = async (button, value, restingLabel) => {
    try {
      let copied = false;
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        try {
          await navigator.clipboard.writeText(value);
          copied = true;
        } catch (_clipboardError) {
          copied = false;
        }
      }
      if (!copied) copied = fallbackCopyText(value);
      if (!copied) {
        throw new Error("clipboard unavailable");
      }
      button.textContent = "Copied";
    } catch (_error) {
      button.textContent = "Copy failed";
    }
    window.setTimeout(() => { button.textContent = restingLabel; }, 1600);
  };

  const copyButton = (label, value, accessibleLabel = label) => {
    const button = createNode(
      "button",
      "secondary-button generation-copy-button",
      label,
    );
    button.type = "button";
    button.setAttribute("aria-label", accessibleLabel);
    button.disabled = typeof value !== "string";
    button.addEventListener("click", () => copyText(button, value, label));
    return button;
  };

  const promptTextBlock = (label, value) => {
    const block = createNode("pre", "generation-prompt-text", value || "(empty)");
    block.tabIndex = 0;
    block.setAttribute("role", "region");
    block.setAttribute("aria-label", label);
    return block;
  };

  const appendFallbackLink = (body, url) => {
    const fallback = createNode(
      "a",
      "generation-details-fallback",
      "Open sanitized settings JSON",
    );
    fallback.href = url;
    fallback.dataset.generationDetailsFallback = "";
    fallback.target = "_blank";
    fallback.rel = "noopener noreferrer";
    body.append(fallback);
  };

  const promptLabels = {
    positive: "Positive prompt",
    character_a: "Character A identity / appearance",
    character_b: "Character B identity / appearance",
    character_c: "Character C identity / appearance",
    character_a_pose: "Character A pose / action",
    character_b_pose: "Character B pose / action",
    character_c_pose: "Character C pose / action",
    character_a_negative: "Character A negative / exclude",
    character_b_negative: "Character B negative / exclude",
    character_c_negative: "Character C negative / exclude",
    interaction: "Combined pose / interaction",
    camera: "Camera / framing",
    negative: "Negative prompt",
    detailer_positive: "Detailer prompt",
    detailer_negative: "Detailer negative prompt",
  };

  const appendPrompt = (section, name, prompt) => {
    const wrapper = createNode("div", "generation-prompt");
    const heading = createNode("div", "generation-prompt-heading");
    const label = promptLabels[name] || name;
    const resolved = typeof prompt.resolved === "string" ? prompt.resolved : "";
    const source = typeof prompt.source === "string" ? prompt.source : "";
    heading.append(createNode("strong", "", label));
    heading.append(copyButton("Copy", resolved, `Copy ${label.toLowerCase()}`));
    wrapper.append(heading);
    wrapper.append(promptTextBlock(`${label} text`, resolved));
    if (prompt.inherited === true) {
      wrapper.append(createNode("span", "generation-details-status", "Inherited from the batch default."));
    }
    if (source !== resolved) {
      const sourceHeading = createNode("div", "generation-prompt-heading");
      sourceHeading.append(createNode("strong", "", `${label} template`));
      sourceHeading.append(
        copyButton("Copy template", source, `Copy ${label.toLowerCase()} template`),
      );
      wrapper.append(sourceHeading);
      wrapper.append(promptTextBlock(`${label} template text`, source));
    }
    section.append(wrapper);
  };

  const addChipList = (parent, values, emptyLabel) => {
    const list = createNode("ul", "generation-chip-list");
    const labels = values.length > 0 ? values : [emptyLabel];
    labels.forEach((value) => list.append(createNode("li", "generation-chip", value)));
    parent.append(list);
  };

  const preferredPromptText = (prompt) => {
    if (!prompt || typeof prompt !== "object") return "";
    if (typeof prompt.source === "string") return prompt.source;
    return typeof prompt.resolved === "string" ? prompt.resolved : "";
  };

  const forgeStyleImageInfo = (details) => {
    // Export what the sampler received, but keep the editable preset's
    // style fields separate from the original wildcard template.
    const { style_prefix: prefix, scene_direction: direction } = details.sampling;
    const compose = (...parts) => parts.map((p) => (p || "").replace(/^[ ,\n\t]+|[ ,\n\t]+$/g, ""))
      .filter(Boolean).join(", ");
    const main = details.prompts.positive?.resolved || "";
    const positive = prefix || direction ? compose(prefix, main, direction) : main;
    const face = details.prompts.detailer_positive;
    const faceText = prefix || direction
      ? (face?.inherited ? positive : compose(prefix, face?.resolved))
      : (face?.resolved || "");
    const negative = details.prompts.negative?.resolved || "";
    const controlledPrompts = [];
    if (details.composition.mode !== "single") {
      controlledPrompts.push(
        details.composition.mode === "trio"
          ? "Composition: three characters (A / B / C)"
          : "Composition: two characters (A / B)",
      );
      [
        "character_a",
        "character_b",
        ...(details.composition.mode === "trio" ? ["character_c"] : []),
        "character_a_pose",
        "character_b_pose",
        ...(details.composition.mode === "trio" ? ["character_c_pose"] : []),
        "character_a_negative",
        "character_b_negative",
        ...(details.composition.mode === "trio" ? ["character_c_negative"] : []),
        "interaction",
        "camera",
      ].forEach((name) => {
        const resolved = details.prompts[name]?.resolved;
        if (typeof resolved === "string") controlledPrompts.push(`${promptLabels[name]}: ${resolved}`);
      });
    }
    const loraTags = details.loras.map((lora) => (
      `<lora:${displayValue(lora.name)}:${displayValue(lora.weight)}>`
    ));
    const positiveWithLoras = positive.includes("<lora:")
      ? positive
      : [positive, loraTags.join(" ")].filter(Boolean).join(" ");
    const sampling = [
      `Steps: ${displayValue(details.sampling.steps)}`,
      `Sampler: ${displayValue(details.sampling.sampler)}`,
      `Schedule type: ${displayValue(details.sampling.scheduler)}`,
      `CFG scale: ${displayValue(details.sampling.cfg)}`,
      `Seed: ${displayValue(details.sampling.seed)}`,
      `Size: ${displayValue(details.sampling.width)}x${displayValue(details.sampling.height)}`,
      `Model hash: ${displayValue(details.checkpoint.sha256).slice(0, 10)}`,
      `Model: ${displayValue(details.checkpoint.name)}`,
      `Clip skip: ${displayValue(details.sampling.clip_skip)}`,
    ];
    if (details.hires.enabled === true) {
      sampling.push(
        `Hires upscale: ${displayValue(details.hires.scale)}`,
        `Denoising strength: ${displayValue(details.hires.denoise)}`,
        `Hires upscaler: ${displayValue(details.hires.upscale_method)}`,
      );
    }
    if (details.detailer.enabled === true) {
      sampling.push(
        "ADetailer model: face_yolov8n.pt",
        `ADetailer prompt: ${faceText}`,
        `ADetailer negative prompt: ${details.prompts.detailer_negative?.resolved || ""}`,
        `ADetailer confidence: ${displayValue(details.detailer.bbox_threshold)}`,
        `ADetailer dilate erode: ${displayValue(details.detailer.bbox_dilation)}`,
        `ADetailer mask blur: ${displayValue(details.detailer.feather)}`,
        `ADetailer denoising strength: ${displayValue(details.detailer.denoise)}`,
        ...(details.detailer.steps != null ? [`ADetailer steps: ${details.detailer.steps}`] : []),
      );
    }
    const loras = details.loras.map((lora) => (
      `${displayValue(lora.name)}: ${displayValue(lora.sha256).slice(0, 12)}`
    ));
    if (loras.length > 0) sampling.push(`Lora hashes: "${loras.join(", ")}"`);
    return [
      positiveWithLoras,
      ...controlledPrompts,
      `Negative prompt: ${negative}`,
      sampling.join(", "),
    ].join("\n");
  };

  const automationProfileFromDetails = (details) => {
    const fields = {};
    const assign = (name, value) => {
      if (hasDisplayValue(value)) fields[name] = String(value);
    };
    assign("negative_prompt", preferredPromptText(details.prompts.negative));
    assign("composition_mode", details.composition.mode);
    assign(
      "duo_contract_version",
      details.composition.mode === "trio"
        ? "3"
        : details.composition.mode === "duo"
          && String(details.composition.contract_version) === "2" ? "2" : "1",
    );
    assign("composition_preset_id", details.composition.preset_id);
    assign("duo_isolation_mode", details.composition.isolation_mode);
    assign("duo_quality_mode", details.composition.quality_mode);
    assign("character_a_prompt", preferredPromptText(details.prompts.character_a));
    assign("character_b_prompt", preferredPromptText(details.prompts.character_b));
    assign("character_c_prompt", preferredPromptText(details.prompts.character_c));
    assign("character_a_pose_prompt", preferredPromptText(details.prompts.character_a_pose));
    assign("character_b_pose_prompt", preferredPromptText(details.prompts.character_b_pose));
    assign("character_c_pose_prompt", preferredPromptText(details.prompts.character_c_pose));
    assign(
      "character_a_negative_prompt",
      preferredPromptText(details.prompts.character_a_negative),
    );
    assign(
      "character_b_negative_prompt",
      preferredPromptText(details.prompts.character_b_negative),
    );
    assign(
      "character_c_negative_prompt",
      preferredPromptText(details.prompts.character_c_negative),
    );
    assign("interaction_prompt", preferredPromptText(details.prompts.interaction));
    assign("camera_prompt", preferredPromptText(details.prompts.camera));
    assign(
      "detailer_prompt",
      details.prompts.detailer_positive?.inherited === true
        ? ""
        : preferredPromptText(details.prompts.detailer_positive),
    );
    assign(
      "detailer_negative_prompt",
      details.prompts.detailer_negative?.inherited === true
        ? ""
        : preferredPromptText(details.prompts.detailer_negative),
    );
    ["width", "height", "cfg", "steps", "sampler", "scheduler", "clip_skip"].forEach((name) => {
      assign(name, details.sampling[name]);
    });
    assign("hires_scale", details.hires.scale);
    assign("hires_denoise", details.hires.denoise);
    assign("hires_upscale_method", details.hires.upscale_method);
    assign("detailer_guide_size", details.detailer.guide_size);
    assign("detailer_max_size", details.detailer.max_size);
    assign("detailer_denoise", details.detailer.denoise);
    fields.detailer_steps = String(details.detailer.steps ?? "");
    for (const name of ["style_prefix", "scene_direction", "style_asset_id", "style_strength"]) {
      if (details.sampling[name] != null) fields[name] = String(details.sampling[name]);
    }
    assign("detailer_bbox_threshold", details.detailer.bbox_threshold);
    assign("detailer_bbox_dilation", details.detailer.bbox_dilation);
    assign("detailer_bbox_crop_factor", details.detailer.bbox_crop_factor);
    assign("detailer_feather", details.detailer.feather);
    return {
      schema_version: 1,
      fields,
      seed: hasDisplayValue(details.sampling.seed) ? String(details.sampling.seed) : "",
      batch_prompt: preferredPromptText(details.prompts.positive),
      loras: details.loras.map((lora) => ({
        name: typeof lora.name === "string" ? lora.name : "",
        sha256: typeof lora.sha256 === "string" ? lora.sha256 : "",
        weight: hasDisplayValue(lora.weight) ? String(lora.weight) : "1",
      })),
      matches: {
        checkpoint_name: details.checkpoint.name || "",
        checkpoint_sha256: details.checkpoint.sha256 || "",
        workflow_name: details.workflow.name || "",
        workflow_version: hasDisplayValue(details.workflow.version)
          ? String(details.workflow.version)
          : "",
        workflow_sha256: details.workflow.sha256 || "",
      },
    };
  };

  const experimentBatchFromDetails = (details) => {
    const prompt = (name) => preferredPromptText(details.prompts[name]);
    const controlled = details.composition.mode === "single" ? {} : {
      character_a_prompt: prompt("character_a"),
      character_b_prompt: prompt("character_b"),
      character_c_prompt: details.composition.mode === "trio" ? prompt("character_c") : null,
      character_a_pose_prompt: prompt("character_a_pose"),
      character_b_pose_prompt: prompt("character_b_pose"),
      character_c_pose_prompt: details.composition.mode === "trio"
        ? prompt("character_c_pose") : null,
      character_a_negative_prompt: prompt("character_a_negative"),
      character_b_negative_prompt: prompt("character_b_negative"),
      character_c_negative_prompt: details.composition.mode === "trio"
        ? prompt("character_c_negative") : null,
      interaction_prompt: prompt("interaction"),
      camera_prompt: prompt("camera"),
    };
    return {
      name: `${details.batch?.name || "Reused image"} remix`.slice(0, 100),
      image_count: 1,
      prompt: prompt("positive"),
      negative_prompt: prompt("negative"),
      detailer_prompt: details.prompts.detailer_positive?.inherited === true
        ? null : prompt("detailer_positive"),
      detailer_negative_prompt: details.prompts.detailer_negative?.inherited === true
        ? null : prompt("detailer_negative"),
      ...Object.fromEntries(CONTROLLED_BATCH_OVERRIDE_FIELDS.map((name) => [name, null])),
      ...controlled,
      // The shared seed field already receives the materialized image seed. Leaving the
      // batch override empty preserves exact replay while allowing a later shared -1 to
      // actually switch the remix back to random-per-image behavior.
      seed: null,
    };
  };

  const applyGenerationDetailsToExperimentLab = (form, details) => {
    const result = applyAutomationProfile(form, automationProfileFromDetails(details));
    if (!result.applied) return { applied: false, missing: [] };
    const replacement = {
      batch_plan: [experimentBatchFromDetails(details)],
      replaced: false,
    };
    form.dispatchEvent(new CustomEvent("gen-automation:replace-batch-plan", {
      detail: replacement,
    }));
    [
      ["outputs_per_job", "1"],
      ["planned_job_count", "1"],
    ].forEach(([name, value]) => {
      const control = namedControl(form, name);
      if (!(control instanceof HTMLInputElement)) return;
      control.value = value;
      control.dispatchEvent(new Event("input", { bubbles: true }));
    });
    form.dispatchEvent(new CustomEvent("gen-automation:profile-changed"));
    return {
      applied: replacement.replaced,
      missing: result.missing,
    };
  };

  const reuseImageSettingsButton = (details) => {
    const label = "Use in new automation";
    const button = createNode("button", "secondary-button generation-copy-button", label);
    button.type = "button";
    button.dataset.openNewSet = "";
    button.addEventListener("click", () => {
      try {
        window.sessionStorage.setItem(
          scopedStorageKey(PENDING_IMAGE_PROFILE_KEY),
          JSON.stringify(automationProfileFromDetails(details)),
        );
        button.textContent = "Opening automation…";
        window.location.assign("/dashboard/new-set");
      } catch (_error) {
        button.textContent = "Could not reuse settings";
        window.setTimeout(() => { button.textContent = label; }, 1800);
      }
    });
    return button;
  };

  function renderGenerationDetails(panel, details) {
    const body = panel.querySelector("[data-generation-details-body]");
    if (!body) return;
    const url = panel.dataset.generationDetailsUrl;
    body.replaceChildren();
    body.removeAttribute("aria-busy");

    const actions = createNode("div", "generation-details-actions");
    const serialized = JSON.stringify(details, null, 2);
    actions.append(copyButton("Copy all settings JSON", serialized));
    if (details.asset?.id) actions.append(copyButton("Copy style ID", details.asset.id));
    actions.append(copyButton("Copy Forge-style info", forgeStyleImageInfo(details)));
    actions.append(reuseImageSettingsButton(details));
    body.append(actions);
    body.append(createNode(
      "p",
      "generation-details-status",
      "Automation masters are stored without embedded prompt or workflow metadata; exact settings remain available here.",
    ));

    const runSection = addSection(body, "Image run");
    const outputIndex = details.output.index;
    const batchOffset = details.batch && details.batch.image_offset;
    const batchImageNumber = (
      typeof outputIndex === "number" && typeof batchOffset === "number"
        ? batchOffset + outputIndex + 1
        : undefined
    );
    const batchPosition = (
      batchImageNumber !== undefined && details.batch && details.batch.image_count !== undefined
        ? `${batchImageNumber} of ${details.batch.image_count}`
        : batchImageNumber
    );
    const jobPosition = (
      typeof outputIndex === "number" && hasDisplayValue(details.job.expected_output_count)
        ? `${outputIndex + 1} of ${details.job.expected_output_count}`
        : undefined
    );
    addGrid(runSection, [
      ["Batch", details.batch ? details.batch.name : "Default batch"],
      ["Batch image", batchPosition],
      ["Job image", jobPosition],
      ["Composition", (
        details.composition.mode === "trio"
          ? "Three characters (A / B / C)"
          : details.composition.mode === "duo" ? "Two characters (A / B)" : "Single character"
      )],
      ["Identity-region guide", details.composition.preset_id],
      ["Isolation", details.composition.isolation_mode],
      ["Controlled quality", details.composition.quality_mode],
    ]);

    const promptsSection = addSection(body, "Prompts used");
    Object.entries(promptLabels).forEach(([name]) => {
      if (details.prompts[name]) appendPrompt(promptsSection, name, details.prompts[name]);
    });

    const samplingSection = addSection(body, "Sampling");
    addGrid(samplingSection, [
      ["Seed", details.sampling.seed],
      ["Size", (
        hasDisplayValue(details.sampling.width) && hasDisplayValue(details.sampling.height)
          ? `${details.sampling.width} × ${details.sampling.height}`
          : undefined
      )],
      ["Steps", details.sampling.steps],
      ["CFG", details.sampling.cfg],
      ["Sampler", details.sampling.sampler],
      ["Scheduler", details.sampling.scheduler],
      ["Clip skip", details.sampling.clip_skip],
    ]);

    const modelSection = addSection(body, "Model & style");
    addGrid(modelSection, [
      ["Checkpoint", details.checkpoint.name],
      ["Checkpoint SHA-256", details.checkpoint.sha256],
      ["Fixed style", details.sampling.style_prefix],
      ["Scene direction", details.sampling.scene_direction],
      ["SnapRef master ID", details.sampling.style_asset_id],
      ["Reference strength", details.sampling.style_strength],
    ]);
    addChipList(
      modelSection,
      details.loras.map((lora) => {
        const weight = hasDisplayValue(lora.weight) ? ` @ ${lora.weight}` : "";
        const digest = hasDisplayValue(lora.sha256) ? ` · ${lora.sha256}` : "";
        return `${displayValue(lora.name)}${weight}${digest}`;
      }),
      "No LoRAs",
    );

    const upscalerEnabled = details.hires.enabled === true;
    const upscalerKnown = typeof details.hires.enabled === "boolean";
    const detailerEnabled = details.detailer.enabled === true;
    const detailerKnown = typeof details.detailer.enabled === "boolean";
    const refinementSection = addSection(
      body,
      upscalerEnabled ? "Hires & face detailer" : "Face detailer",
    );
    const refinementRows = [[
      "Full-image upscaler",
      upscalerKnown
        ? (upscalerEnabled ? "On" : "Off - no upscale node in workflow")
        : "Workflow evidence unavailable",
    ]];
    if (upscalerEnabled) {
      refinementRows.push(
        ["Hires scale", details.hires.scale],
        ["Hires denoise", details.hires.denoise],
        ["Upscale method", details.hires.upscale_method],
      );
    }
    refinementRows.push([
      "Face detailer",
      detailerKnown ? (detailerEnabled ? "On" : "Off") : "Workflow evidence unavailable",
    ]);
    if (detailerEnabled) {
      refinementRows.push(
        ["Detailer guide size", details.detailer.guide_size],
        ["Detailer max size", details.detailer.max_size],
        ["Detailer denoise", details.detailer.denoise],
        ["Face detailer steps", details.detailer.steps ?? "Match main steps"],
        ["BBox threshold", details.detailer.bbox_threshold],
        ["BBox dilation", details.detailer.bbox_dilation],
        ["BBox crop factor", details.detailer.bbox_crop_factor],
        ["Feather", details.detailer.feather],
      );
    }
    addGrid(refinementSection, refinementRows);

    if (details.wildcards.versions.length > 0 || details.wildcards.selections.length > 0) {
      const wildcardSection = addSection(body, "Wildcard evidence");
      if (details.wildcards.selections.length > 0) {
        addChipList(
          wildcardSection,
          details.wildcards.selections.map((selection) => {
            const version = hasDisplayValue(selection.version_no)
              ? ` v${selection.version_no}`
              : "";
            const entry = hasDisplayValue(selection.entry_index)
              ? ` · entry index ${selection.entry_index}`
              : "";
            const field = hasDisplayValue(selection.field) ? `${selection.field}: ` : "";
            return `${field}${displayValue(selection.name)}${version}${entry}`;
          }),
          "No wildcard selections",
        );
      }
      if (details.wildcards.versions.length > 0) {
        addGrid(
          wildcardSection,
          details.wildcards.versions.map((version) => [
            `${displayValue(version.name)} version`,
            [
              hasDisplayValue(version.version_no) ? `v${version.version_no}` : null,
              hasDisplayValue(version.entry_count) ? `${version.entry_count} entries` : null,
              version.entries_sha256,
            ].filter(hasDisplayValue).join(" · "),
          ]),
        );
      }
    }

    const advanced = createNode("details", "generation-advanced");
    advanced.append(createNode("summary", "", "Workflow & integrity"));
    const advancedContent = createNode("div", "generation-advanced-content");
    addGrid(advancedContent, [
      ["Workflow", details.workflow.name],
      ["Workflow version", details.workflow.version],
      ["Workflow SHA-256", details.workflow.sha256],
      ["Job parameters SHA-256", details.integrity.job_parameters_sha256],
      ["Release specification SHA-256", details.integrity.release_specification_sha256],
      ["Approval snapshot SHA-256", details.integrity.approval_snapshot_sha256],
      ["Provider", details.provider.name],
      ["Output index", outputIndex],
      ["Job state", details.job.state],
      ["Job ordinal", details.job.ordinal],
      ["Job ID", details.job.id],
      ["Release version ID", details.job.release_version_id],
      ["Asset ID", details.asset.id],
      ["Asset size", (
        hasDisplayValue(details.asset.width) && hasDisplayValue(details.asset.height)
          ? `${details.asset.width} × ${details.asset.height}`
          : undefined
      )],
      ["Asset format", details.asset.image_format],
      ["Asset SHA-256", details.integrity.asset_sha256 || details.asset.sha256],
    ]);
    Object.entries(promptLabels).forEach(([name, label]) => {
      const prompt = details.prompts[name];
      if (!prompt) return;
      addGrid(advancedContent, [
        [`${label} source SHA-256`, prompt.source_sha256],
        [`${label} resolved SHA-256`, prompt.resolved_sha256],
      ]);
    });
    advanced.append(advancedContent);
    body.append(advanced);
    appendFallbackLink(body, url);
  }

  function generationDetailsError(panel, message, retry = true) {
    const body = panel.querySelector("[data-generation-details-body]");
    if (!body) return;
    const url = panel.dataset.generationDetailsUrl;
    body.replaceChildren();
    body.removeAttribute("aria-busy");
    const status = createNode("p", "generation-details-status error", message);
    status.setAttribute("role", "status");
    body.append(status);
    if (retry) {
      const retryButton = createNode(
        "button",
        "secondary-button generation-copy-button",
        "Retry",
      );
      retryButton.type = "button";
      retryButton.addEventListener("click", () => loadGenerationDetails(panel, true));
      body.append(retryButton);
    }
    appendFallbackLink(body, url);
  }

  async function loadGenerationDetails(panel, force = false) {
    if (!force && ["loading", "loaded"].includes(panel.dataset.generationDetailsState)) return;
    const body = panel.querySelector("[data-generation-details-body]");
    const status = panel.querySelector("[data-generation-details-status]");
    const url = panel.dataset.generationDetailsUrl;
    if (!body || !url) return;
    panel.dataset.generationDetailsState = "loading";
    body.setAttribute("aria-busy", "true");
    if (status) status.textContent = "Loading exact generation settings…";

    try {
      const response = await fetch(url, {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
        headers: { Accept: "application/json" },
      });
      if (response.redirected) {
        panel.dataset.generationDetailsState = "error";
        generationDetailsError(
          panel,
          "Your session has expired. Sign in again, then retry.",
        );
        return;
      }
      if (!response.ok) {
        panel.dataset.generationDetailsState = "error";
        if (response.status === 401 || response.status === 403) {
          generationDetailsError(panel, "Your session no longer permits access. Sign in again, then retry.");
        } else if (response.status === 404) {
          generationDetailsError(panel, "Generation settings are not available for this image.", false);
        } else if (response.status === 409) {
          generationDetailsError(panel, "The stored generation settings could not be verified.");
        } else if (response.status === 429) {
          generationDetailsError(panel, "Too many requests. Wait a moment, then retry.");
        } else {
          generationDetailsError(panel, "Generation settings could not be loaded. Try again.");
        }
        return;
      }
      const payload = sanitizedGenerationDetails(await response.json());
      if (!payload.available) {
        panel.dataset.generationDetailsState = "loaded";
        generationDetailsError(
          panel,
          "Exact generation settings are unavailable for this older or unverifiable image.",
          false,
        );
        return;
      }
      renderGenerationDetails(panel, payload);
      panel.dataset.generationDetailsState = "loaded";
    } catch (_error) {
      panel.dataset.generationDetailsState = "error";
      generationDetailsError(panel, "A network error interrupted loading. Check your connection and retry.");
    }
  }

  const initializedGenerationDetails = new WeakSet();

  function bindGenerationDetails(root = document) {
    if (!root || typeof root.querySelectorAll !== "function") return;
    root.querySelectorAll("[data-generation-details]").forEach((panel) => {
      if (initializedGenerationDetails.has(panel)) return;
      initializedGenerationDetails.add(panel);
      const shortcut = panel.closest("[data-review-asset], [data-asset-card]")?.querySelector("[data-reuse-in-new-set]");
      if (shortcut) {
        shortcut.hidden = false;
        shortcut.addEventListener("click", async () => {
          shortcut.disabled = true;
          shortcut.textContent = "Loading settings…";
          await loadGenerationDetails(panel);
          const reuse = panel.querySelector("[data-open-new-set]");
          if (reuse) reuse.click();
          else {
            const details = panel.closest(".review-card-details");
            if (details) details.open = true;
            panel.open = true;
          }
          shortcut.textContent = "Use in New set";
          shortcut.disabled = false;
        });
      }
      panel.dataset.generationDetailsState ||= "idle";
      panel.addEventListener("toggle", () => {
        if (panel.open) loadGenerationDetails(panel);
      });
    });
  }

  function initializeGenerationDetails() {
    bindGenerationDetails();
    observeReviewCards(document);
    document.addEventListener("gen-automation:review-card-needed", (event) => {
      hydrateReviewCard(event.detail?.card);
    });
    document.addEventListener("gen-automation:review-updated", (event) => {
      observeReviewCards(event.detail.root);
    });
    document.addEventListener("gen-automation:assets-updated", (event) => {
      const root = event.detail && event.detail.root;
      if (event.detail?.addedCards) event.detail.addedCards.forEach(bindGenerationDetails);
      else bindGenerationDetails(root || document);
    });
  }

  const GPU_BILLING_STATES = new Set([
    "not_started",
    "charging",
    "stopping",
    "paused",
    "ended",
    "stale",
  ]);
  const GPU_BILLING_MAX_FRESH_SECONDS = 90;

  const formatGpuBillingSeconds = (value) => {
    const elapsed = Math.max(0, integerValue(value, 0));
    const hours = Math.floor(elapsed / 3600);
    const minutes = Math.floor((elapsed % 3600) / 60);
    const seconds = elapsed % 60;
    return [hours, minutes, seconds]
      .map((part) => String(part).padStart(2, "0"))
      .join(":");
  };

  const createGpuBillingTimer = (scope) => {
    const container = scope?.querySelector?.("[data-gpu-billing]");
    if (!(container instanceof HTMLElement)) return null;
    const time = container.querySelector("[data-gpu-billing-time]");
    const stateNode = container.querySelector("[data-gpu-billing-state]");
    const estimate = container.querySelector("[data-gpu-billing-estimate]");
    if (!(time instanceof HTMLTimeElement) || !(stateNode instanceof HTMLElement)) return null;

    let billingState = "not_started";
    let elapsedAtObservation = 0;
    let runningInstances = 0;
    let observedAtMonotonic = performance.now();
    let staleAtMonotonic = observedAtMonotonic;
    let tickTimer = null;
    let freshnessTimer = null;

    const isPending = () => (
      billingState === "charging"
      || billingState === "stopping"
      || billingState === "paused"
      || billingState === "stale"
    );
    const isTicking = () => (
      (billingState === "charging" || billingState === "stopping") && runningInstances > 0
    );
    const needsFreshnessClock = () => (
      billingState === "charging" || billingState === "stopping" || billingState === "paused"
    );
    const elapsedNow = () => {
      if (!isTicking()) return elapsedAtObservation;
      const monotonicDelta = Math.max(0, performance.now() - observedAtMonotonic);
      return elapsedAtObservation + Math.floor(
        (monotonicDelta * runningInstances) / 1000,
      );
    };
    const renderTime = () => {
      if (needsFreshnessClock() && performance.now() >= staleAtMonotonic) {
        markStale(staleAtMonotonic);
      }
      const elapsed = elapsedNow();
      time.textContent = formatGpuBillingSeconds(elapsed);
      time.dateTime = `PT${elapsed}S`;
    };
    const stopTicking = () => {
      if (tickTimer === null) return;
      window.clearInterval(tickTimer);
      tickTimer = null;
    };
    const stopFreshnessTimer = () => {
      if (freshnessTimer === null) return;
      window.clearTimeout(freshnessTimer);
      freshnessTimer = null;
    };
    const syncTicker = () => {
      if (isTicking()) {
        if (tickTimer === null) tickTimer = window.setInterval(renderTime, 1000);
      } else {
        stopTicking();
      }
      stopFreshnessTimer();
      if (!needsFreshnessClock()) return;
      const freshForMilliseconds = Math.max(0, staleAtMonotonic - performance.now());
      freshnessTimer = window.setTimeout(() => {
        markStale(staleAtMonotonic);
        renderTime();
      }, freshForMilliseconds);
    };
    const stateLabel = () => {
      const instanceLabel = `${runningInstances} running GPU${runningInstances === 1 ? "" : "s"}`;
      if (billingState === "charging") return `Charging · ${instanceLabel}`;
      if (billingState === "stopping") {
        return runningInstances > 0
          ? `Stopping · ${instanceLabel} still charging`
          : "Stopping · waiting for provider confirmation";
      }
      if (billingState === "paused") return "Not charging · session paused";
      if (billingState === "ended") return "Session ended · timer frozen";
      if (billingState === "stale") return "Provider status delayed · timer frozen";
      return "Not charging";
    };
    const markStale = (freezeAt = performance.now()) => {
      if (!needsFreshnessClock()) return;
      const boundedFreezeAt = Math.min(
        staleAtMonotonic,
        Math.max(observedAtMonotonic, freezeAt),
      );
      if (isTicking()) {
        elapsedAtObservation += Math.floor(
          ((boundedFreezeAt - observedAtMonotonic) * runningInstances) / 1000,
        );
      }
      billingState = "stale";
      runningInstances = 0;
      observedAtMonotonic = boundedFreezeAt;
      staleAtMonotonic = boundedFreezeAt;
      container.dataset.gpuBillingState = billingState;
      const label = stateLabel();
      if (stateNode.textContent !== label) stateNode.textContent = label;
      if (estimate instanceof HTMLElement) estimate.hidden = false;
      stopTicking();
      stopFreshnessTimer();
    };
    const render = (payload) => {
      if (!isRecord(payload)
          || !GPU_BILLING_STATES.has(payload.state)
          || !Number.isInteger(payload.elapsed_seconds)
          || payload.elapsed_seconds < 0
          || !Number.isInteger(payload.running_instances)
          || payload.running_instances < 0
          || !Number.isInteger(payload.fresh_for_seconds)
          || payload.fresh_for_seconds < 0) {
        if (needsFreshnessClock()) {
          markStale(performance.now());
        } else {
          billingState = "stale";
          runningInstances = 0;
          observedAtMonotonic = performance.now();
          staleAtMonotonic = observedAtMonotonic;
          container.dataset.gpuBillingState = billingState;
          const label = stateLabel();
          if (stateNode.textContent !== label) stateNode.textContent = label;
          if (estimate instanceof HTMLElement) estimate.hidden = false;
          stopTicking();
          stopFreshnessTimer();
        }
        renderTime();
        return false;
      }

      const freshForSeconds = Math.min(
        payload.fresh_for_seconds,
        GPU_BILLING_MAX_FRESH_SECONDS,
      );
      billingState = payload.state;
      elapsedAtObservation = payload.elapsed_seconds;
      runningInstances = payload.running_instances;
      observedAtMonotonic = performance.now();
      staleAtMonotonic = observedAtMonotonic + freshForSeconds * 1000;
      container.dataset.gpuBillingState = billingState;
      if (typeof payload.observed_at === "string") {
        container.dataset.gpuBillingObservedAt = payload.observed_at;
      } else {
        delete container.dataset.gpuBillingObservedAt;
      }
      const label = stateLabel();
      if (stateNode.textContent !== label) stateNode.textContent = label;
      if (estimate instanceof HTMLElement) estimate.hidden = payload.estimated !== true;
      renderTime();
      syncTicker();
      return true;
    };
    const destroy = () => {
      stopTicking();
      stopFreshnessTimer();
    };

    const initialState = container.dataset.gpuBillingInitialState || "";
    const initialElapsed = integerValue(container.dataset.gpuBillingInitialElapsed, -1);
    const initialInstances = integerValue(container.dataset.gpuBillingInitialInstances, -1);
    const initialFreshFor = integerValue(container.dataset.gpuBillingInitialFreshFor, -1);
    if (GPU_BILLING_STATES.has(initialState)
        && initialElapsed >= 0
        && initialInstances >= 0
        && initialFreshFor >= 0) {
      render({
        state: initialState,
        elapsed_seconds: initialElapsed,
        running_instances: initialInstances,
        fresh_for_seconds: initialFreshFor,
        session_started_at: container.dataset.gpuBillingInitialStartedAt || null,
        observed_at: container.dataset.gpuBillingInitialObservedAt || null,
        estimated: container.dataset.gpuBillingInitialEstimated === "true",
      });
    }

    window.addEventListener("pagehide", destroy, { once: true });
    return { destroy, isPending, markStale, render };
  };

  function initializeLiveGeneratedAssets() {
    const panel = document.querySelector("[data-live-generated-assets]");
    if (!(panel instanceof HTMLElement) || !panel.dataset.liveAssetsUrl) return;
    const grid = panel.querySelector("[data-live-assets-grid]");
    const count = panel.querySelector("[data-live-assets-count]");
    const status = panel.querySelector("[data-live-assets-status]");
    const empty = panel.querySelector("[data-live-assets-empty]");
    const latest = panel.querySelector("[data-live-assets-latest]");
    const latestImage = panel.querySelector("[data-live-assets-latest-image]");
    const latestTitle = panel.querySelector("[data-live-assets-latest-title]");
    const latestBatch = panel.querySelector("[data-live-assets-latest-batch]");
    const latestPosition = panel.querySelector("[data-live-assets-latest-position]");
    const latestResolution = panel.querySelector("[data-live-assets-latest-resolution]");
    const latestOpenButtons = panel.querySelectorAll("[data-live-assets-latest-open]");
    const gridHeading = panel.querySelector("[data-live-assets-grid-heading]");
    if (!(grid instanceof HTMLElement)) return;

    const assetIdPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
    const assets = new Map();
    let cursor = "";
    let expected = Math.max(0, integerValue(panel.dataset.liveAssetsExpected, 0));
    let timer = null;
    let networkFailures = 0;
    let terminalAfterRefresh = false;
    let lastGenerated = -1;
    let incompleteReads = 0;
    let rescanned = false;
    let stopped = false;
    let refreshing = false;
    let refreshRequested = false;
    let immediatePages = 0;
    let latestAssetId = "";

    const positiveInteger = (value, fallback = 0) => {
      const parsed = integerValue(value, fallback);
      return parsed > 0 ? parsed : fallback;
    };

    const safeAssetUrl = (value, assetId) => {
      if (typeof value !== "string" || value.length === 0 || value.length > 16_384) return "";
      try {
        const url = new URL(value, window.location.href);
        const expectedPrefix = `/dashboard/assets/${assetId.toLowerCase()}/`;
        return url.origin === window.location.origin
          && url.pathname.toLowerCase().startsWith(expectedPrefix)
          ? url.href
          : "";
      } catch (_error) {
        return "";
      }
    };

    const normalizedAsset = (item) => {
      if (!isRecord(item) || typeof item.asset_id !== "string"
          || !assetIdPattern.test(item.asset_id)) return null;
      const assetId = item.asset_id.toLowerCase();
      const viewUrl = safeAssetUrl(item.view_url, assetId);
      const previewUrl = safeAssetUrl(item.preview_url, assetId);
      if (!viewUrl || !previewUrl) return null;
      const ordinal = Math.max(0, integerValue(item.ordinal, 0));
      const outputIndex = Math.max(0, integerValue(item.output_index, 0));
      const suppliedPosition = positiveInteger(item.queue_position, 0)
        || positiveInteger(item.position, 0);
      const position = suppliedPosition || ordinal + outputIndex + 1;
      const batchName = typeof item.batch_name === "string"
        ? item.batch_name.trim().slice(0, 120)
        : "";
      return {
        assetId,
        savedAt: Date.parse(item.available_at),
        batchImageNumber: positiveInteger(item.batch_image_number, 0),
        batchIndex: Math.max(0, integerValue(item.batch_index, 0)),
        batchName,
        downloadUrl: safeAssetUrl(item.download_url, assetId),
        generationDetailsUrl: safeAssetUrl(item.generation_details_url, assetId),
        height: positiveInteger(item.height, 1),
        ordinal,
        outputIndex,
        position,
        previewUrl,
        viewUrl,
        width: positiveInteger(item.width, 1),
      };
    };

    const assetLabel = (asset) => {
      const image = `Image ${asset.position}`;
      return asset.batchName ? `${image} · ${asset.batchName}` : image;
    };

    const createGenerationDetails = (asset) => {
      if (!asset.generationDetailsUrl) return null;
      const details = createNode("details", "generation-details");
      details.dataset.generationDetails = "";
      details.dataset.generationDetailsUrl = asset.generationDetailsUrl;
      details.append(createNode("summary", "", "Full prompt & generation settings"));
      const body = createNode("div", "generation-details-body");
      body.dataset.generationDetailsBody = "";
      const detailsStatus = createNode(
        "p",
        "generation-details-status",
        "Open this section to load the exact settings for this image.",
      );
      detailsStatus.dataset.generationDetailsStatus = "";
      detailsStatus.setAttribute("role", "status");
      const fallback = createNode(
        "a",
        "generation-details-fallback",
        "Open sanitized settings JSON",
      );
      fallback.dataset.generationDetailsFallback = "";
      fallback.href = asset.generationDetailsUrl;
      fallback.target = "_blank";
      fallback.rel = "noopener noreferrer";
      body.append(detailsStatus, fallback);
      details.append(body);
      return details;
    };

    const createAssetCard = (asset) => {
      const label = assetLabel(asset);
      const card = createNode("li", "asset-card live-generation-asset-card");
      card.dataset.assetCard = "";
      card.dataset.assetId = asset.assetId;
      card.dataset.assetLabel = label;
      card.dataset.assetPosition = String(asset.position);
      card.dataset.assetPreviewUrl = asset.previewUrl;
      card.dataset.assetViewUrl = asset.viewUrl;

      const media = createNode("div", "asset-media");
      const image = createNode("img", "asset-preview");
      image.src = asset.previewUrl;
      image.alt = `${label} generated image`;
      image.width = asset.width;
      image.height = asset.height;
      image.loading = "lazy";
      image.decoding = "async";
      image.referrerPolicy = "no-referrer";
      const badge = createNode("span", "asset-rank-badge live-generation-asset-badge", `#${asset.position}`);
      media.append(image, badge);

      const body = createNode("div", "asset-body");
      const titleRow = createNode("div", "rank-line");
      titleRow.append(
        createNode("span", "rank", `Image ${asset.position}`),
        createNode("span", "live-generation-asset-batch", asset.batchName || "Generated"),
      );
      const detailParts = [];
      if (asset.batchImageNumber > 0) detailParts.push(`batch image ${asset.batchImageNumber}`);
      detailParts.push(`${asset.width} × ${asset.height}`);
      body.append(
        titleRow,
        createNode(
          "p",
          "muted live-generation-asset-meta",
          `Verified raw master · ${detailParts.join(" · ")}`,
        ),
      );
      const details = createGenerationDetails(asset);
      if (details) {
        const reuse = createNode("button", "secondary-button reuse-settings", "Use in New set");
        reuse.type = "button";
        reuse.dataset.reuseInNewSet = "";
        reuse.hidden = true;
        body.append(reuse, details);
      }
      if (asset.downloadUrl) {
        const download = createNode("a", "download", "Download exact raw master");
        download.dataset.assetDownload = "";
        download.href = asset.downloadUrl;
        download.rel = "noopener noreferrer";
        body.append(download);
      }
      card.append(media, body);
      return card;
    };

    const compareAssets = (left, right) => (
      left.position - right.position
      || left.ordinal - right.ordinal
      || left.outputIndex - right.outputIndex
      || left.assetId.localeCompare(right.assetId)
    );

    const ordered = [];
    const reorderCards = (incoming) => {
      // Most pages just append. A late save belongs in its original slot;
      // never move the existing cards or rescan their image/settings controls.
      for (const asset of incoming.sort(compareAssets)) {
        let low = 0;
        let high = ordered.length;
        while (low < high) {
          const middle = Math.floor((low + high) / 2);
          if (compareAssets(ordered[middle], asset) < 0) low = middle + 1;
          else high = middle;
        }
        grid.insertBefore(asset.card, ordered[low]?.card || null);
        ordered.splice(low, 0, asset);
      }
    };

    const renderLatestAsset = (asset) => {
      if (!(latest instanceof HTMLElement) || !(latestImage instanceof HTMLImageElement)) return;
      if (assets.get(latestAssetId)?.savedAt > asset.savedAt) return;
      latestAssetId = asset.assetId;
      const label = assetLabel(asset);
      latestImage.src = asset.previewUrl;
      latestImage.alt = `${label} latest generated image`;
      latestImage.width = asset.width;
      latestImage.height = asset.height;
      if (latestTitle) latestTitle.textContent = `Image ${asset.position}`;
      if (latestBatch) {
        const batchDetails = asset.batchImageNumber > 0
          ? `${asset.batchName || "Generated"} \u00b7 batch image ${asset.batchImageNumber}`
          : (asset.batchName || "Generated");
        latestBatch.textContent = batchDetails;
      }
      if (latestPosition) latestPosition.textContent = `#${asset.position}`;
      if (latestResolution) latestResolution.textContent = `${asset.width} \u00d7 ${asset.height}`;
      latestOpenButtons.forEach((button) => {
        button.setAttribute("aria-label", `Open ${label} in the full-screen viewer`);
      });
      latest.hidden = false;
      if (gridHeading instanceof HTMLElement) gridHeading.hidden = false;
    };

    const openLatestAsset = () => {
      const card = assets.get(latestAssetId)?.card;
      if (!(card instanceof HTMLElement)) return;
      const trigger = card.querySelector("[data-asset-viewer-trigger], .asset-preview");
      if (trigger instanceof HTMLElement) trigger.click();
    };

    latestOpenButtons.forEach((button) => {
      button.addEventListener("click", openLatestAsset);
    });

    const renderCount = () => {
      if (count) count.textContent = expected > 0
        ? `${assets.size} / ${expected} ready`
        : `${assets.size} ready`;
      if (empty) empty.hidden = assets.size > 0;
    };

    const addAssets = (items) => {
      const incoming = [];
      items.forEach((item) => {
        const asset = normalizedAsset(item);
        if (!asset || assets.has(asset.assetId)) return;
        asset.card = createAssetCard(asset);
        assets.set(asset.assetId, asset);
        incoming.push(asset);
      });
      if (!incoming.length) return 0;
      const latestAdded = incoming[incoming.length - 1];
      reorderCards(incoming);
      renderLatestAsset(latestAdded);
      renderCount();
      document.dispatchEvent(new CustomEvent("gen-automation:assets-updated", {
        detail: { root: grid, generated: assets.size, expected, addedCards: incoming.map(a => a.card) },
      }));
      return incoming.length;
    };

    const schedule = (delay) => {
      if (stopped) return;
      if (timer !== null) window.clearTimeout(timer);
      timer = window.setTimeout(refresh, Math.min(30_000, Math.max(2_000, delay)));
    };

    const stopWithMessage = (message) => {
      stopped = true;
      if (timer !== null) window.clearTimeout(timer);
      if (status) status.textContent = message;
    };

    async function refresh() {
      if (stopped) return;
      if (refreshing) {
        refreshRequested = true;
        return;
      }
      if (document.visibilityState === "hidden") {
        schedule(10_000);
        return;
      }
      if (timer !== null) window.clearTimeout(timer);
      timer = null;
      const terminalRequest = terminalAfterRefresh;
      refreshing = true;
      try {
        const url = new URL(panel.dataset.liveAssetsUrl, window.location.href);
        if (cursor) url.searchParams.set("cursor", cursor);
        const response = await fetch(url.href, {
          method: "GET",
          signal: globalThis.AbortSignal?.timeout?.(15000),
          credentials: "same-origin",
          cache: "no-store",
          headers: { Accept: "application/json" },
        });
        if (response.redirected || response.status === 401 || response.status === 403) {
          stopWithMessage("Your session no longer permits live image previews. Sign in again to continue.");
          return;
        }
        if (!response.ok) throw new Error("generated assets unavailable");
        const payload = await response.json();
        if (!isRecord(payload)) throw new Error("invalid generated assets response");
        const items = Array.isArray(payload.items)
          ? payload.items
          : (Array.isArray(payload.assets) ? payload.assets : null);
        if (items === null) throw new Error("invalid generated assets response");
        const added = addAssets(items);
        const previousCursor = cursor;
        if (typeof payload.cursor === "string" && payload.cursor.length <= 4096) {
          cursor = payload.cursor;
        } else if (typeof payload.next_cursor === "string" && payload.next_cursor.length <= 4096) {
          cursor = payload.next_cursor;
        }
        networkFailures = 0;
        if (status) {
          status.textContent = added > 0
            ? `${added} new ${added === 1 ? "image" : "images"} ready. ${assets.size} loaded in queue order.`
            : (assets.size > 0 ? `${assets.size} images ready. Waiting for more.` : "Waiting for the first verified image.");
        }
        if (payload.has_more === true) {
          if (cursor !== previousCursor && immediatePages < 20) {
            immediatePages += 1;
            refreshRequested = true;
          } else {
            immediatePages = 0;
            schedule(2_000);
          }
          return;
        }
        immediatePages = 0;
        const terminal = payload.complete === true || terminalRequest;
        // A commit can arrive behind the (available_at, id) cursor. Confirm
        // the gap first, then replay metadata once per gap, retaining the DOM.
        if (lastGenerated > assets.size) {
          incompleteReads += 1;
          if (previousCursor && !rescanned && (terminal || incompleteReads >= 2)) {
            rescanned = true;
            cursor = "";
            refreshRequested = true;
            if (status) status.textContent = "Checking for late images…";
            return;
          }
          if (terminal) {
            stopWithMessage(`Showing ${assets.size} of ${lastGenerated} saved images. Refresh to check missing previews.`);
            return;
          }
        } else {
          incompleteReads = 0;
          rescanned = false;
        }
        if (terminal) {
          stopWithMessage(
            assets.size > 0
              ? `All ${assets.size} available images are shown.`
              : "Generation finished without an available image preview.",
          );
          return;
        }
        // The progress feed drives preview updates. Keep a slow reconciliation
        // for delayed commits and pages without a progress feed.
        schedule(lastGenerated > assets.size ? 5_000 : 30_000);
      } catch (_error) {
        immediatePages = 0;
        networkFailures += 1;
        if (status) status.textContent = "Live previews were interrupted. Retrying automatically…";
        schedule(Math.min(30_000, 3_000 * (2 ** Math.min(networkFailures, 3))));
      } finally {
        refreshing = false;
        if (refreshRequested && !stopped) {
          refreshRequested = false;
          window.setTimeout(refresh, 0);
        }
      }
    }

    document.addEventListener("gen-automation:generation-progress", (event) => {
      const detail = event.detail;
      if (!isRecord(detail)) return;
      const nextExpected = Math.max(0, integerValue(detail.expected, expected));
      if (nextExpected !== expected) {
        expected = nextExpected;
        renderCount();
      }
      const generated = Math.max(0, integerValue(detail.generated, 0));
      const advanced = generated > lastGenerated && generated > assets.size;
      lastGenerated = generated;
      if (detail.terminal === true) terminalAfterRefresh = true;
      if (terminalAfterRefresh || (advanced && !networkFailures)) refresh();
    });
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") refresh();
    });
    renderCount();
    timer = window.setTimeout(refresh, 500);
  }

  function renderGenerationActivity(node, activity) {
    if (!node) return;
    node.hidden = !activity;
    if (!activity) return;
    const show = (name, value) => {
      const field = node.querySelector(`[data-activity-${name}]`);
      if (field && field.textContent !== value) field.textContent = value;
    };
    const duration = (seconds) => {
      if (seconds < 60) return `${seconds}s`;
      const minutes = Math.floor(seconds / 60);
      if (minutes < 60) return `${minutes}m`;
      return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
    };
    show("running", String(activity.running));
    show("submitted", String(activity.submitted));
    show("age", activity.last_save_seconds == null ? "No saves yet"
      : activity.last_save_seconds < 5 ? "Just now" : duration(activity.last_save_seconds) + " ago");
    show("pace", activity.seconds_per_image ? `${activity.seconds_per_image}s / image` : "—");
    show("eta", activity.remaining_seconds ? "~" + duration(activity.remaining_seconds) : "—");
    show("notice", activity.notice || "");
    node.querySelector("[data-activity-notice]").hidden = !activity.notice;
  }

  function initializeGenerationProgress() {
    const panel = document.querySelector("[data-generation-progress]");
    if (!panel || !panel.dataset.progressUrl) return;

    const stageKeys = new Set([
      "queued",
      "gpu_starting",
      "generating",
      "scoring",
      "review",
      "paused",
      "cancelled",
      "error",
    ]);
    const stageBadge = document.querySelector("[data-progress-stage-badge]");
    const stageLabel = panel.querySelector("[data-progress-stage-label]");
    const stepLabel = panel.querySelector("[data-progress-step]");
    const activity = panel.querySelector("[data-generation-activity]");
    const imageCount = panel.querySelector("[data-progress-image-count]");
    const progressBar = panel.querySelector("[data-progress-bar]");
    const detail = panel.querySelector("[data-progress-detail]");
    const jobCount = panel.querySelector("[data-progress-job-count]");
    const activeJobs = panel.querySelector("[data-progress-active-jobs]");
    const errorBox = panel.querySelector("[data-progress-error]");
    const nextLink = panel.querySelector("[data-progress-next]");
    const releasePhase = document.querySelector("[data-progress-release-phase]");
    const jobStates = document.querySelector("[data-progress-job-states]");
    const stopOpen = document.querySelector("[data-stop-generation-open]");
    const stopDialog = document.querySelector("[data-stop-generation-dialog]");
    const stopForm = document.querySelector("[data-stop-generation-form]");
    const stopCancel = document.querySelector("[data-stop-generation-cancel]");
    const stopConfirm = document.querySelector("[data-stop-generation-confirm]");
    const stopError = document.querySelector("[data-stop-generation-error]");
    const stopStatus = panel.querySelector("[data-stop-generation-status]");
    const gpuBilling = createGpuBillingTimer(panel);
    let timer = null;
    let networkFailures = 0;
    let liveGenerated = 0;
    let liveExpected = 0;
    let stopSubmissionPending = false;
    let activeRead = null;

    const safeCount = (value) => (
      Number.isInteger(value) && value >= 0 ? value : 0
    );

    const renderImageProgress = (generated, expected) => {
      const displayedExpected = safeCount(expected);
      const progressMaximum = Math.max(1, displayedExpected);
      if (imageCount) imageCount.textContent = `${generated} / ${displayedExpected} images`;
      if (progressBar) {
        progressBar.max = progressMaximum;
        progressBar.value = Math.min(generated, progressMaximum);
      }
    };

    const renderStopState = (payload) => {
      const stop = isRecord(payload.stop) ? payload.stop : {};
      const requested = stop.requested === true;
      const settled = stop.settled === true;
      const available = stop.available === true;
      panel.dataset.stopGenerationRequested = requested ? "true" : "false";
      if (stopOpen instanceof HTMLButtonElement) {
        stopOpen.hidden = !available;
        stopOpen.disabled = requested || stopSubmissionPending;
        stopOpen.textContent = requested || stopSubmissionPending
          ? "Stopping generation…"
          : "Stop generation";
      }
      if (stopStatus) {
        stopStatus.hidden = !requested && !stopSubmissionPending;
        if (requested) {
          stopStatus.textContent = settled
            ? `Generation stopped. All ${liveGenerated} completed ${liveGenerated === 1 ? "image was" : "images were"} saved.`
            : `Stopping generation. ${liveGenerated} verified ${liveGenerated === 1 ? "image is" : "images are"} saved; active GPU jobs are being cancelled.`;
        } else if (stopSubmissionPending) {
          stopStatus.textContent = "Requesting generation stop…";
        } else {
          stopStatus.textContent = "";
        }
      }
    };

    const updatePipeline = (stage) => {
      panel.querySelectorAll("[data-pipeline-stage]").forEach((item) => {
        const order = ["queued", "gpu_starting", "generating", "scoring", "review"]
          .indexOf(item.dataset.pipelineStage);
        item.classList.toggle("completed", order >= 0 && order + 1 < stage.step);
        item.classList.toggle("active", order >= 0 && order + 1 === stage.step);
        if (order >= 0 && order + 1 === stage.step) {
          item.setAttribute("aria-current", "step");
        } else {
          item.removeAttribute("aria-current");
        }
      });
    };

    const renderJobStates = (states) => {
      if (!jobStates || !isRecord(states)) return;
      const items = Object.entries(states)
        .filter(([name, count]) => /^[a-z_]+$/.test(name) && Number.isInteger(count) && count > 0)
        .sort(([left], [right]) => left.localeCompare(right))
        .map(([name, count]) => {
          const item = createNode("li");
          const label = createNode("span", `status ${name}`);
          label.textContent = `${name.replaceAll("_", " ")} · ${count}`;
          item.append(label);
          return item;
        });
      jobStates.replaceChildren(...items);
      jobStates.hidden = items.length === 0;
    };

    const render = (payload) => {
      if (!isRecord(payload) || !isRecord(payload.stage)
        || !isRecord(payload.images) || !isRecord(payload.jobs)) return false;
      const stageKey = stageKeys.has(payload.stage.key) ? payload.stage.key : "error";
      const stageStep = Math.min(5, Math.max(1, safeCount(payload.stage.step)));
      const stage = { key: stageKey, step: stageStep };
      const expected = safeCount(payload.images.expected);
      const stopRequested = isRecord(payload.stop) && payload.stop.requested === true;
      liveExpected = stopRequested ? expected : Math.max(liveExpected, expected);
      liveGenerated = Math.max(liveGenerated, safeCount(payload.images.generated));
      const completedJobs = safeCount(payload.jobs.completed);
      const totalJobs = safeCount(payload.jobs.total);
      const failedJobs = safeCount(payload.jobs.failed);
      const unfinishedJobs = Math.max(0, totalJobs - completedJobs - failedJobs);

      panel.dataset.progressStage = stageKey;
      if (stepLabel) stepLabel.textContent = `Step ${stageStep} of 5`;
      renderGenerationActivity(activity, payload.activity);
      if (stageBadge) {
        stageBadge.className = `status ${stageKey}`;
        stageBadge.textContent = typeof payload.stage.label === "string"
          ? payload.stage.label
          : "Updating";
      }
      if (stageLabel && typeof payload.stage.label === "string") {
        stageLabel.textContent = payload.stage.label;
      }
      if (detail && typeof payload.stage.detail === "string") {
        detail.textContent = payload.stage.detail;
      }
      renderImageProgress(liveGenerated, liveExpected);
      if (jobCount) {
        const jobSummary = [`${completedJobs} / ${totalJobs} complete`];
        if (failedJobs > 0) jobSummary.push(`${failedJobs} failed`);
        if (unfinishedJobs > 0) jobSummary.push(`${unfinishedJobs} remaining`);
        jobCount.textContent = jobSummary.join(" · ");
      }
      if (activeJobs) activeJobs.textContent = String(safeCount(payload.jobs.active));
      if (releasePhase && typeof payload.phase === "string") {
        releasePhase.textContent = payload.phase.replaceAll("_", " ");
      }
      const stateSignature = JSON.stringify(payload.jobs.states);
      if (jobStates && jobStates.dataset.signature !== stateSignature) {
        renderJobStates(payload.jobs.states);
        jobStates.dataset.signature = stateSignature;
      }
      updatePipeline(stage);
      renderStopState(payload);
      gpuBilling?.render(payload.gpu_billing);

      if (errorBox) {
        const message = isRecord(payload.error) && typeof payload.error.message === "string"
          ? payload.error.message
          : "";
        errorBox.textContent = message;
        errorBox.hidden = !message;
      }
      if (nextLink) {
        const nextUrl = typeof payload.next_url === "string"
          && payload.next_url.startsWith("/dashboard/releases/")
          ? payload.next_url
          : "";
        nextLink.hidden = payload.ready_for_review !== true || !nextUrl;
        if (nextUrl) nextLink.href = nextUrl;
      }
      return true;
    };

    const schedule = (delay) => {
      if (timer !== null) window.clearTimeout(timer);
      timer = window.setTimeout(refresh, Math.min(30000, Math.max(2000, delay)));
    };

    const refresh = async () => {
      if (document.visibilityState === "hidden") {
        schedule(10000);
        return;
      }
      if (activeRead || stopSubmissionPending) return;
      const read = new AbortController();
      activeRead = read;
      const timeout = window.setTimeout(() => read.abort(), 15000);
      try {
        const response = await fetch(panel.dataset.progressUrl, {
          signal: read.signal,
          method: "GET",
          credentials: "same-origin",
          cache: "no-store",
          headers: { Accept: "application/json" },
        });
        if (response.redirected || !response.ok) throw new Error("progress unavailable");
        const payload = await response.json();
        if (activeRead !== read) return;
        if (!render(payload)) throw new Error("invalid progress response");
        networkFailures = 0;
        const releaseTerminal = payload.ready_for_review === true
          || ["cancelled"].includes(payload.stage.key)
          || (payload.stage.key === "error" && payload.error && payload.error.retryable === false);
        const terminal = releaseTerminal && gpuBilling?.isPending() !== true;
        document.dispatchEvent(new CustomEvent("gen-automation:generation-progress", {
          detail: {
            expected: safeCount(payload.images.expected),
            generated: safeCount(payload.images.generated),
            stage: payload.stage.key,
            terminal,
          },
        }));
        if (!terminal) schedule(safeCount(payload.poll_after_ms) || 5000);
      } catch (_error) {
        if (activeRead !== read) return;
        renderGenerationActivity(activity, null);
        networkFailures += 1;
        if (detail) detail.textContent = "Connection interrupted. Retrying automatically…";
        schedule(Math.min(30000, 3000 * (2 ** Math.min(networkFailures, 3))));
      } finally {
        window.clearTimeout(timeout);
        if (activeRead === read) activeRead = null;
      }
    };

    if (stopOpen instanceof HTMLButtonElement
      && stopDialog instanceof HTMLDialogElement
      && stopForm instanceof HTMLFormElement) {
      stopOpen.addEventListener("click", () => {
        if (typeof stopDialog.showModal === "function") {
          stopDialog.showModal();
        } else if (window.confirm(
          "Stop generation now? Finished uploads stay saved, but the image currently rendering may be interrupted.",
        )) {
          stopForm.requestSubmit();
        }
      });
      if (stopCancel instanceof HTMLButtonElement) {
        stopCancel.addEventListener("click", () => stopDialog.close());
      }
      stopForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (stopSubmissionPending) return;
        const stopUrl = new URL(stopForm.action, window.location.href);
        if (stopUrl.origin !== window.location.origin) return;
        stopSubmissionPending = true;
        activeRead?.abort();
        activeRead = null;
        if (stopConfirm instanceof HTMLButtonElement) stopConfirm.disabled = true;
        if (stopError) stopError.hidden = true;
        renderStopState({ stop: { requested: false, available: false } });
        try {
          const body = new URLSearchParams(new FormData(stopForm));
          const response = await fetch(stopUrl, {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: {
              Accept: "application/json",
              "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            },
            body,
          });
          const payload = await response.json();
          if (response.redirected || !response.ok || !render(payload)) {
            throw new Error(
              isRecord(payload) && typeof payload.detail === "string"
                ? payload.detail
                : "Generation could not be stopped.",
            );
          }
          stopSubmissionPending = false;
          stopDialog.close();
          renderStopState(payload);
          document.dispatchEvent(new CustomEvent("gen-automation:generation-progress", {
            detail: {
              expected: safeCount(payload.images.expected),
              generated: safeCount(payload.images.generated),
              stage: payload.stage.key,
              terminal: payload.ready_for_review === true || payload.stage.key === "cancelled",
            },
          }));
          schedule(500);
        } catch (error) {
          stopSubmissionPending = false;
          if (stopConfirm instanceof HTMLButtonElement) stopConfirm.disabled = false;
          if (stopOpen instanceof HTMLButtonElement) stopOpen.disabled = false;
          if (stopError) {
            stopError.textContent = error instanceof Error
              ? error.message
              : "Generation could not be stopped.";
            stopError.hidden = false;
          }
          renderStopState({ stop: { requested: false, available: true } });
          schedule(2000);
        }
      });
    }

    document.addEventListener("gen-automation:assets-updated", (event) => {
      const eventDetail = event.detail;
      if (!isRecord(eventDetail) || !Number.isInteger(eventDetail.generated)) return;
      liveGenerated = Math.max(liveGenerated, safeCount(eventDetail.generated));
      liveExpected = Math.max(liveExpected, safeCount(eventDetail.expected));
      renderImageProgress(liveGenerated, liveExpected);
    });

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") refresh();
    });
    schedule(1500);
  }


  const initializeControlledDuoBuilders = () => {
    const genericSharedTags = new Set([
      "adult", "adult character", "adult woman", "adult man", "woman", "man",
      "1girl", "1boy", "2girls", "2boys", "3girls", "3boys", "two characters",
      "three characters", "detailed face", "high quality", "best quality", "masterpiece",
    ]);
    const normalizedWords = (value) => String(value || "")
      .normalize("NFKD")
      .replace(/[\u0300-\u036f]/g, "")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, " ")
      .trim();
    const promptTags = (value) => new Set(String(value || "")
      .split(/[,;\n]+/)
      .map((tag) => tag
        .trim()
        .toLowerCase()
        .replace(/^\(+|\)+$/g, "")
        .replace(/:[+-]?(?:\d+(?:\.\d+)?|\.\d+)$/, "")
        .trim())
      .filter((tag) => tag.length >= 3 && !genericSharedTags.has(tag)));

    document.querySelectorAll("[data-controlled-duo-builder]").forEach((builder) => {
      if (!(builder instanceof HTMLElement) || builder.dataset.duoInitialized === "true") return;
      const form = builder.closest("form");
      if (!(form instanceof HTMLFormElement)) return;
      const workflow = form.querySelector("[data-workflow-profile]");
      const contractVersion = namedControl(form, "duo_contract_version");
      const preset = namedControl(form, "composition_preset_id");
      const interaction = namedControl(form, "interaction_prompt");
      const camera = namedControl(form, "camera_prompt");
      const isolation = namedControl(form, "duo_isolation_mode");
      const quality = namedControl(form, "duo_quality_mode");
      const sharedPrompt = namedControl(form, "prompt");
      const characterControls = [
        {
          key: "a",
          prompt: namedControl(form, "character_a_prompt"),
          pose: namedControl(form, "character_a_pose_prompt"),
          negative: namedControl(form, "character_a_negative_prompt"),
          card: builder.querySelector('[data-character-card="a"]'),
        },
        {
          key: "b",
          prompt: namedControl(form, "character_b_prompt"),
          pose: namedControl(form, "character_b_pose_prompt"),
          negative: namedControl(form, "character_b_negative_prompt"),
          card: builder.querySelector('[data-character-card="b"]'),
        },
        {
          key: "c",
          prompt: namedControl(form, "character_c_prompt"),
          pose: namedControl(form, "character_c_pose_prompt"),
          negative: namedControl(form, "character_c_negative_prompt"),
          card: builder.querySelector('[data-character-card="c"]'),
        },
      ];
      if (!(workflow instanceof HTMLSelectElement)
          || !(contractVersion instanceof HTMLInputElement)
          || !(preset instanceof HTMLSelectElement)
          || !(interaction instanceof HTMLTextAreaElement)
          || !(camera instanceof HTMLTextAreaElement)
          || !(isolation instanceof HTMLSelectElement)
          || !(quality instanceof HTMLSelectElement)
          || !(sharedPrompt instanceof HTMLTextAreaElement)
          || characterControls.some(({ prompt, pose, negative }) => (
            !(prompt instanceof HTMLTextAreaElement)
            || !(pose instanceof HTMLTextAreaElement)
            || !(negative instanceof HTMLTextAreaElement)
          ))) return;

      const [characterA, characterB, characterC] = characterControls;
      const modeControls = Array.from(form.querySelectorAll('[name="composition_mode"]'))
        .filter((control) => control instanceof HTMLInputElement
          || control instanceof HTMLSelectElement);
      const workbench = builder.querySelector("[data-duo-workbench]");
      const regionalContainer = builder.querySelector("[data-experiment-regional-prompts]");
      const promptFields = Array.from(builder.querySelectorAll("[data-character-prompt-field]"));
      const controlledControls = Array.from(builder.querySelectorAll("[data-duo-v2-control]"))
        .filter((control) => control instanceof HTMLInputElement
          || control instanceof HTMLTextAreaElement
          || control instanceof HTMLSelectElement);
      const strictOption = builder.querySelector("[data-duo-strict-option]");
      const balancedOption = isolation.querySelector('option[value="balanced"]');
      const highOption = builder.querySelector("[data-duo-high-option]");
      const isolationHint = builder.querySelector("[data-duo-isolation-hint]");
      const preview = builder.querySelector("[data-duo-mask-preview]");
      const regionCanvas = builder.querySelector("[data-controlled-region-canvas]");
      const maskC = builder.querySelector("[data-duo-mask-c]");
      const presetLabel = builder.querySelector("[data-duo-preset-label]");
      const presetDescription = builder.querySelector("[data-duo-preset-description]");
      const characterList = builder.querySelector("[data-controlled-character-list]");
      const populationLabel = builder.querySelector("[data-controlled-population-label]");
      const preflightLabel = builder.querySelector("[data-controlled-preflight-label]");
      const costNote = builder.querySelector("[data-duo-cost-note]");
      const lint = builder.querySelector("[data-duo-prompt-lint]");
      const capabilityStatus = builder.querySelector("[data-duo-capability-status]");
      const compositionStatus = builder.querySelector("[data-composition-status]");
      const swap = builder.querySelector("[data-swap-characters]");

      const activeMode = () => {
        const checked = modeControls.find((control) => (
          control instanceof HTMLInputElement && control.checked
        ));
        const select = modeControls.find((control) => control instanceof HTMLSelectElement);
        const requested = checked?.value || select?.value;
        return ["duo", "trio"].includes(requested) ? requested : "single";
      };
      const activeCharacters = (mode = activeMode()) => (
        mode === "trio" ? characterControls : mode === "duo" ? characterControls.slice(0, 2) : []
      );
      const selectedWorkflow = () => workflow.selectedOptions.item(0);
      const capabilities = () => {
        const option = selectedWorkflow();
        return {
          regional: option?.dataset.regionalPrompting === "true",
          v2: option?.dataset.duoContractV2 === "true",
          trio: option?.dataset.trioContractV1 === "true",
          strict: option?.dataset.duoStrictIsolation === "true",
        };
      };
      const supportsMode = (option, mode) => {
        if (mode === "trio") return option?.dataset.trioContractV1 === "true";
        if (mode === "duo") {
          return option?.dataset.duoContractV2 === "true"
            || option?.dataset.regionalPrompting === "true";
        }
        return option?.dataset.duoContractV2 !== "true"
          && option?.dataset.trioContractV1 !== "true"
          && option?.dataset.regionalPrompting !== "true";
      };
      const selectWorkflowForMode = (mode) => {
        const current = selectedWorkflow();
        if (supportsMode(current, mode)) return true;
        const candidates = Array.from(workflow.options).filter((option) => (
          !option.disabled && supportsMode(option, mode)
        ));
        const score = (option) => {
          let value = 0;
          if (option.dataset.upscalerEnabled === current?.dataset.upscalerEnabled) value += 4;
          if (option.dataset.detailerEnabled === current?.dataset.detailerEnabled) value += 4;
          if (mode === "trio" && option.dataset.trioContractV1 === "true") value += 16;
          if (mode === "duo" && option.dataset.duoContractV2 === "true") value += 8;
          if (mode === "duo" && option.dataset.duoStrictIsolation !== "true") value += 1;
          return value;
        };
        candidates.sort((left, right) => score(right) - score(left));
        if (!candidates[0]) return false;
        workflow.value = candidates[0].value;
        workflow.dispatchEvent(new Event("change", { bubbles: true }));
        return true;
      };
      const cacheMultiContract = () => {
        characterControls.forEach(({ key, prompt, pose, negative }) => {
          builder.dataset[`controlledPrompt${key}`] = prompt.value;
          builder.dataset[`controlledPose${key}`] = pose.value;
          builder.dataset[`controlledNegative${key}`] = negative.value;
        });
        builder.dataset.controlledInteraction = interaction.value;
        builder.dataset.controlledCamera = camera.value;
      };
      const restoreMultiContract = () => {
        characterControls.forEach(({ key, prompt, pose, negative }) => {
          [
            [prompt, `controlledPrompt${key}`],
            [pose, `controlledPose${key}`],
            [negative, `controlledNegative${key}`],
          ].forEach(([control, dataKey]) => {
            if (!control.value && builder.dataset[dataKey]) control.value = builder.dataset[dataKey];
          });
        });
        if (!interaction.value && builder.dataset.controlledInteraction) {
          interaction.value = builder.dataset.controlledInteraction;
        }
        if (!camera.value && builder.dataset.controlledCamera) {
          camera.value = builder.dataset.controlledCamera;
        }
      };
      const clearMultiContractForSingle = () => {
        cacheMultiContract();
        characterControls.forEach(({ prompt, pose, negative }) => {
          prompt.value = "";
          pose.value = "";
          negative.value = "";
        });
        interaction.value = "";
        camera.value = "";
      };
      const setSuggestedDirection = (control, key, suggested) => {
        const previous = control.dataset[key] || "";
        if (!control.value.trim() || control.value === previous) control.value = suggested;
        control.dataset[key] = suggested;
      };
      const renderPreset = ({ suggest = false, enabled = false } = {}) => {
        const mode = activeMode();
        const definitions = mode === "trio" ? CONTROLLED_TRIO_PRESETS : CONTROLLED_DUO_PRESETS;
        const defaultValue = mode === "trio" ? "trio_flexible" : "flexible";
        const savedKey = mode === "trio" ? "savedTrioPreset" : "savedDuoPreset";
        const requested = Object.hasOwn(definitions, preset.value) ? preset.value : "";
        if (requested) preset.dataset[savedKey] = requested;
        Array.from(preset.options).forEach((option) => {
          const visible = option.dataset.layoutMode === mode;
          option.hidden = !visible;
          option.disabled = !enabled || !visible;
        });
        const value = enabled
          ? (requested || preset.dataset[savedKey] || defaultValue)
          : defaultValue;
        preset.value = enabled ? value : "";
        const definition = definitions[value] || definitions[defaultValue];
        if (preview instanceof HTMLElement) preview.dataset.preset = value;
        if (maskC instanceof HTMLElement) maskC.hidden = mode !== "trio";
        if (regionCanvas instanceof HTMLElement) {
          regionCanvas.setAttribute(
            "aria-label",
            mode === "trio" ? "Three guided identity regions: A, B, and C" : "Two guided identity regions: A and B",
          );
        }
        if (presetLabel) presetLabel.textContent = definition.label;
        if (presetDescription) presetDescription.textContent = definition.description;
        if (suggest) {
          setSuggestedDirection(camera, "automaticCameraPrompt", definition.camera);
          setSuggestedDirection(interaction, "automaticInteractionPrompt", definition.interaction);
          camera.dispatchEvent(new Event("input", { bubbles: true }));
          interaction.dispatchEvent(new Event("input", { bubbles: true }));
        }
      };
      const renderLint = () => {
        if (!lint) return;
        const mode = activeMode();
        const characters = activeCharacters(mode);
        if (characters.length === 0) {
          lint.textContent = "";
          lint.className = "controlled-duo-lint";
          characterControls.forEach(({ card }) => card?.classList.remove("has-lint-warning"));
          return;
        }
        const warnings = [];
        const texts = characters.map(({ prompt, pose }) => (
          normalizedWords(`${prompt.value}\n${pose.value}`)
        ));
        const sharedPromptControls = [
          sharedPrompt,
          ...Array.from(form.querySelectorAll('[data-batch-field="prompt"]'))
            .filter((control) => control instanceof HTMLTextAreaElement),
        ];
        characters.forEach(({ key }, index) => {
          characters.slice(index + 1).forEach((other, otherOffset) => {
            const otherIndex = index + otherOffset + 1;
            if (texts[index] && texts[index] === texts[otherIndex]) {
              warnings.push(`${key.toUpperCase()} and ${other.key.toUpperCase()} prompts are identical`);
            }
          });
        });
        const populationTokens = Array.from(new Set(
          sharedPromptControls.map((control) => control.value).join("\n").toLowerCase().match(
            /\b(?:solo|1girl|1boy|2girls|2boys|3girls|3boys|two people|two characters|three people|three characters|multiple girls|multiple boys)\b/g,
          ) || [],
        ));
        const population = mode === "trio" ? "exact-three" : "exact-two";
        if (populationTokens.length) {
          warnings.push(
            `shared population tags (${populationTokens.slice(0, 4).join(", ")}) conflict with system-owned ${population} composition`,
          );
        }
        characters.forEach(({ key, prompt, pose }, index) => {
          const tags = promptTags(`${prompt.value}\n${pose.value}`);
          characters.slice(index + 1).forEach((other) => {
            const duplicated = Array.from(promptTags(`${other.prompt.value}\n${other.pose.value}`))
              .filter((tag) => tags.has(tag))
              .slice(0, 4);
            if (duplicated.length) {
              warnings.push(`${key.toUpperCase()}/${other.key.toUpperCase()} share character-only tags: ${duplicated.join(", ")}`);
            }
          });
        });
        const warning = warnings.length > 0;
        const slots = mode === "trio" ? "A, B, or C" : "A or B";
        lint.textContent = warning
          ? `Possible prompt bleed — ${Array.from(new Set(warnings)).join("; ")}. Keep identity, appearance, and individual pose in ${slots}, and remove population tags from the shared prompt.`
          : `Preflight clear: character cards are distinct and the shared prompt leaves ${population} composition to the controlled workflow.`;
        lint.className = `controlled-duo-lint ${warning ? "warning" : "success"}`;
        characters.forEach(({ card }) => card?.classList.toggle("has-lint-warning", warning));
        characterControls.filter((item) => !characters.includes(item))
          .forEach(({ card }) => card?.classList.remove("has-lint-warning"));
      };
      const renderCost = (controlledEnabled) => {
        if (!costNote) return;
        const mode = activeMode();
        if (!controlledEnabled) {
          costNote.textContent = "Legacy duo v1 uses the baseline regional path; identity-region guides and per-character overrides are locked.";
          return;
        }
        const draft = quality.value === "draft";
        if (mode === "trio") {
          costNote.textContent = `${draft ? "Lowest" : "Baseline"} Controlled Trio GPU work. Balanced identity-region guidance is fixed; exact billed time depends on image size, steps, and worker throughput.`;
          return;
        }
        const strict = isolation.value === "strict";
        const level = strict ? "Significantly higher GPU work"
          : draft ? "Lowest relative GPU work" : "Baseline Controlled Duo GPU work";
        const detail = strict
          ? "Strict adds isolated refinement passes."
          : "Balanced uses the base Controlled Duo path.";
        costNote.textContent = `${level}. ${detail} Exact billed time depends on image size, steps, and worker throughput.`;
      };
      const render = ({ presetChanged = false } = {}) => {
        const mode = activeMode();
        const multi = mode !== "single";
        const trio = mode === "trio";
        const capability = capabilities();
        const modeCompatible = supportsMode(selectedWorkflow(), mode);
        const controlledEnabled = (mode === "duo" && capability.v2)
          || (trio && capability.trio);
        const modeCapable = mode === "duo"
          ? capability.regional || capability.v2
          : trio ? capability.trio : modeCompatible;
        form.dataset.compositionMode = mode;
        contractVersion.value = trio ? "3" : mode === "duo" && capability.v2 ? "2" : "1";
        form.dataset.duoContractVersion = contractVersion.value;
        if (workbench instanceof HTMLElement) workbench.hidden = !multi;
        if (regionalContainer instanceof HTMLElement) regionalContainer.hidden = !multi;
        characterB.card.hidden = !multi;
        characterC.card.hidden = !trio;
        promptFields.forEach((node) => { node.hidden = !multi; });
        characterControls.forEach(({ key, prompt }) => {
          const contractActive = multi && (key !== "c" || trio);
          prompt.required = contractActive;
          prompt.disabled = !contractActive;
        });
        modeControls.forEach((control) => {
          control.setCustomValidity(
            !modeCompatible
              ? (trio
                ? "Choose a reviewed workflow that declares Controlled Trio v1."
                : mode === "duo"
                  ? "Choose a reviewed workflow that declares Controlled Duo or regional prompting."
                  : "Choose a standard single-character workflow without controlled multi-character capabilities.")
              : "",
          );
        });
        controlledControls.forEach((control) => {
          const inactiveCharacterCControl = characterC.card instanceof HTMLElement
            && characterC.card.contains(control) && !trio;
          control.disabled = !controlledEnabled || inactiveCharacterCControl;
        });
        if (balancedOption instanceof HTMLOptionElement) {
          balancedOption.disabled = mode === "duo" && controlledEnabled && capability.strict;
        }
        if (strictOption instanceof HTMLOptionElement) {
          strictOption.disabled = !controlledEnabled || trio || !capability.strict;
        }
        if (highOption instanceof HTMLOptionElement) highOption.disabled = true;
        isolation.value = mode === "duo" && controlledEnabled && capability.strict
          ? "strict" : "balanced";
        if (isolationHint) {
          isolationHint.textContent = trio
            ? "Controlled Trio v1 is reviewed for balanced identity-region guidance only."
            : !controlledEnabled
              ? "Isolation unlocks only on a reviewed Controlled Duo v2 workflow."
              : capability.strict
                ? "Strict is locked because the selected workflow has fixed isolated-refinement topology."
                : "Balanced is locked because the selected workflow has fixed base-path topology.";
        }
        if (quality.value === "high") quality.value = "standard";
        renderPreset({
          enabled: controlledEnabled,
          suggest: controlledEnabled && (presetChanged || !camera.value.trim()),
        });
        if (characterList) characterList.textContent = trio ? "A/B/C" : "A/B";
        if (populationLabel) populationLabel.textContent = trio ? "exact-three" : "exact-two";
        if (preflightLabel) preflightLabel.textContent = trio ? "Trio preflight" : "Pair preflight";
        renderCost(controlledEnabled);
        if (capabilityStatus) {
          capabilityStatus.textContent = !multi ? ""
            : !modeCapable
              ? `Blocked: the selected workflow does not declare a controlled-${trio ? "trio" : "duo"} capability.`
              : trio
                ? "Controlled Trio v1 ready · balanced identity-region guidance."
                : !capability.v2
                  ? "Legacy duo v1 fallback: fixed regional prompts only. Choose a Controlled Duo v2 workflow for identity-region guides, per-character negatives, and isolation modes."
                  : `Controlled Duo v2 ready${capability.strict ? " · strict isolation" : ""}.`;
          capabilityStatus.className = `controlled-duo-capability-status ${
            !multi || controlledEnabled ? "success" : "warning"
          }`;
        }
        if (compositionStatus) {
          compositionStatus.textContent = !modeCompatible
            ? `Select a compatible ${trio ? "trio" : mode === "duo" ? "duo" : "single-character"} workflow before queueing.`
            : multi
              ? "Use separate identity and pose prompts for each character."
              : "";
          compositionStatus.className = `composition-status${
            !modeCompatible ? " warning" : ""
          }`;
        }
        renderLint();
        form.dispatchEvent(new CustomEvent("gen-automation:profile-changed"));
      };

      let previousMode = activeMode();
      const handleModeChange = () => {
        const nextMode = activeMode();
        if (nextMode !== previousMode) {
          if (previousMode === "single" && nextMode !== "single") restoreMultiContract();
          if (previousMode !== "single" && nextMode === "single") clearMultiContractForSingle();
          selectWorkflowForMode(nextMode);
          previousMode = nextMode;
        }
        render({ presetChanged: nextMode !== "single" });
      };
      modeControls.forEach((control) => control.addEventListener("change", handleModeChange));
      workflow.addEventListener("change", () => render());
      preset.addEventListener("change", () => render({ presetChanged: true }));
      isolation.addEventListener("change", () => renderCost(contractVersion.value === "2"));
      quality.addEventListener("change", () => renderCost(["2", "3"].includes(contractVersion.value)));
      [
        ...characterControls.flatMap(({ prompt, pose }) => [prompt, pose]),
        interaction,
        camera,
        sharedPrompt,
      ].forEach((control) => control.addEventListener("input", renderLint));
      form.addEventListener("input", (event) => {
        if (event.target instanceof HTMLTextAreaElement
            && event.target.matches('[data-batch-field="prompt"]')) renderLint();
      });
      if (swap instanceof HTMLButtonElement && swap.dataset.duoSwapBound !== "true") {
        swap.dataset.duoSwapBound = "true";
        swap.addEventListener("click", () => {
          const values = {
            prompt: characterA.prompt.value,
            pose: characterA.pose.value,
            negative: characterA.negative.value,
          };
          characterA.prompt.value = characterB.prompt.value;
          characterA.pose.value = characterB.pose.value;
          characterA.negative.value = characterB.negative.value;
          characterB.prompt.value = values.prompt;
          characterB.pose.value = values.pose;
          characterB.negative.value = values.negative;
          [characterA, characterB].forEach(({ prompt, pose, negative }) => {
            [prompt, pose, negative].forEach((control) => (
              control.dispatchEvent(new Event("input", { bubbles: true }))
            ));
          });
          render();
        });
      }
      builder.dataset.duoInitialized = "true";
      render();
    });
  };

  const initializeWorkflowRefinement = () => {
    const workflow = document.querySelector("[data-workflow-profile]");
    const status = document.querySelector("[data-workflow-refinement-status]");
    if (!(workflow instanceof HTMLSelectElement) || !(status instanceof HTMLElement)) return;
    const hiresSettings = Array.from(document.querySelectorAll("[data-hires-setting]"));
    const detailerPresetControl = document.querySelector("[data-detailer-preset-control]");
    const detailerPresetState = document.querySelector("[data-detailer-preset-state]");
    const a1111SampleDetailerPreset = Object.freeze({
      detailer_prompt: "sexy, expressive, ",
      detailer_negative_prompt: "closed eyes, ",
      detailer_guide_size: "768",
      detailer_max_size: "1536",
      detailer_denoise: "0.4",
      detailer_bbox_threshold: "0.3",
      detailer_bbox_dilation: "4",
      detailer_bbox_crop_factor: "1.5",
      detailer_feather: "4",
    });
    const detailerPresetFields = Object.entries(a1111SampleDetailerPreset).map(([name, value]) => ({
      field: document.querySelector(`[name="${name}"]`),
      value,
    }));
    const toggleControl = document.querySelector("[data-upscaler-control]");
    const toggle = document.querySelector("[data-upscaler-toggle]");
    const toggleLabel = document.querySelector("[data-upscaler-toggle-label]");
    const toggleDescription = document.querySelector("[data-upscaler-toggle-description]");
    const workflowOptions = Array.from(workflow.options).filter(
      (option) => ["true", "false"].includes(option.dataset.upscalerEnabled),
    );
    const hiresFallbackValues = Object.freeze({
      hires_scale: "1",
      hires_denoise: "0.35",
      hires_upscale_method: "bislerp",
    });
    const normalizeHiddenHiresValues = () => {
      Object.entries(hiresFallbackValues).forEach(([name, fallback]) => {
        const control = namedControl(workflow.form, name);
        if (!(control instanceof HTMLInputElement)
            && !(control instanceof HTMLSelectElement)) return;
        if (!control.value || !control.checkValidity()) control.value = fallback;
      });
    };
    const workflowFamily = (option) => (option?.dataset.workflowName || "")
      .toLowerCase()
      .replace(/\b(base|hires|highres|upscale|upscaler|couple|duo|trio|regional)\b/g, " ")
      .replace(/[^a-z0-9]+/g, " ")
      .trim();
    const pairedWorkflow = (current, desired) => {
      const family = workflowFamily(current);
      if (!family) return null;
      return workflowOptions.find((option) => (
        !option.disabled
        && option !== current
        && option.dataset.upscalerEnabled === desired
        && option.dataset.detailerEnabled === current?.dataset.detailerEnabled
        && option.dataset.regionalPrompting === current?.dataset.regionalPrompting
        && option.dataset.duoContractV2 === current?.dataset.duoContractV2
        && option.dataset.trioContractV1 === current?.dataset.trioContractV1
        && option.dataset.workflowVersion === current?.dataset.workflowVersion
        && workflowFamily(option) === family
      )) || null;
    };

    const render = () => {
      const selected = workflow.selectedOptions.item(0);
      const upscalerEnabled = selected?.dataset.upscalerEnabled === "true";
      const detailerEnabled = selected?.dataset.detailerEnabled === "true";
      const pair = pairedWorkflow(selected, upscalerEnabled ? "false" : "true");
      if (!upscalerEnabled) normalizeHiddenHiresValues();
      const presetMatches = detailerPresetFields.every(({ field, value }) => (
        (field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement)
        && field.value === value
      ));
      status.textContent = upscalerEnabled
        ? `Full-image upscaler: On.${detailerEnabled ? " Face detailer: On." : " Face detailer: Off."}`
        : `Full-image upscaler: Off - this workflow has no upscale node.${detailerEnabled ? " Face detailer remains on." : " Face detailer is also off."}`;
      hiresSettings.forEach((field) => {
        field.hidden = !upscalerEnabled;
      });
      if (toggle instanceof HTMLInputElement) {
        toggle.checked = upscalerEnabled;
        toggle.disabled = !pair;
      }
      if (toggleLabel instanceof HTMLElement) {
        toggleLabel.textContent = upscalerEnabled ? "On" : "Off";
      }
      if (toggleDescription instanceof HTMLElement) {
        toggleDescription.textContent = pair
          ? (upscalerEnabled
            ? "Runs the paired hires workflow; scale, denoise, and upscale method apply."
            : "Base dimensions only - no upscale node or second sampler pass.")
          : "Choose a named workflow above; no matching base/hires pair is available.";
      }
      if (detailerPresetControl instanceof HTMLButtonElement) {
        detailerPresetControl.disabled = !detailerEnabled;
      }
      if (detailerPresetState instanceof HTMLElement) {
        detailerPresetState.textContent = detailerEnabled
          ? (presetMatches ? "Attached A1111 sample" : "Custom")
          : "Unavailable for this workflow";
      }
    };

    if (toggleControl instanceof HTMLElement) toggleControl.hidden = false;
    workflow.addEventListener("change", render);
    if (toggle instanceof HTMLInputElement) {
      toggle.addEventListener("change", () => {
        const desired = toggle.checked ? "true" : "false";
        const current = workflow.selectedOptions.item(0);
        const replacement = pairedWorkflow(current, desired);
        if (!replacement) {
          render();
          return;
        }
        workflow.value = replacement.value;
        workflow.dispatchEvent(new Event("change", { bubbles: true }));
      });
    }
    if (detailerPresetControl instanceof HTMLButtonElement) {
      detailerPresetControl.addEventListener("click", () => {
        const selected = workflow.selectedOptions.item(0);
        if (selected?.dataset.detailerEnabled !== "true") return;
        detailerPresetFields.forEach(({ field, value }) => {
          if (!(field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement)) return;
          field.value = value;
          field.dispatchEvent(new Event("input", { bubbles: true }));
        });
        render();
      });
    }
    detailerPresetFields.forEach(({ field }) => {
      if (!(field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement)) return;
      field.addEventListener("input", render);
    });
    render();
  };

  function initializeExperimentLab() {
    const form = document.querySelector("[data-experiment-form]");
    if (!(form instanceof HTMLFormElement)) return;
    const planField = form.querySelector("[data-experiment-plan]");
    const list = form.querySelector("[data-experiment-variant-list]");
    const template = document.querySelector("#experiment-variant-template");
    const labelInput = form.querySelector("[data-experiment-label]");
    const saveButton = form.querySelector("[data-experiment-save-variant]");
    const clearButton = form.querySelector("[data-experiment-clear-editor]");
    const editorHeading = form.querySelector("[data-experiment-editor-heading]");
    const editorStatus = form.querySelector("[data-experiment-editor-status]");
    const outputCount = form.querySelector("[data-experiment-output-count]");
    const empty = form.querySelector("[data-experiment-empty]");
    const count = form.querySelector("[data-experiment-count]");
    const submit = form.querySelector("[data-experiment-submit]");
    const submitStatus = form.querySelector("[data-experiment-submit-status]");
    const randomSeed = form.querySelector("[data-experiment-random-seed]");
    const baseSeed = form.querySelector("[data-experiment-base-seed]");
    if (!(planField instanceof HTMLTextAreaElement)
        || !(list instanceof HTMLOListElement)
        || !(template instanceof HTMLTemplateElement)
        || !(labelInput instanceof HTMLInputElement)
        || !(saveButton instanceof HTMLButtonElement)) return;

    const maximum = 12;
    const numericNames = new Set([
      "seed", "width", "height", "cfg", "steps", "clip_skip", "hires_scale",
      "hires_denoise", "detailer_guide_size", "detailer_max_size", "detailer_denoise",
      "detailer_bbox_threshold", "detailer_bbox_dilation", "detailer_bbox_crop_factor",
      "detailer_feather", "duo_contract_version",
    ]);
    const profileNames = [
      "composition_mode", "character_a_prompt",
      "character_b_prompt", "duo_contract_version", "composition_preset_id",
      "character_a_negative_prompt", "character_b_negative_prompt", "duo_isolation_mode",
      "duo_quality_mode", "interaction_prompt", "camera_prompt", "checkpoint_id",
      "workflow_id", "prompt", "negative_prompt",
      "detailer_prompt", "detailer_negative_prompt", "seed", "width", "height", "cfg",
      "steps", "sampler", "scheduler", "clip_skip", "hires_scale", "hires_denoise",
      "hires_upscale_method", "detailer_guide_size", "detailer_max_size",
      "detailer_denoise", "detailer_bbox_threshold", "detailer_bbox_dilation",
      "detailer_steps",
      "detailer_bbox_crop_factor", "detailer_feather",
    ];
    let variants = [];
    let editingIndex = null;
    const profileDefaults = Object.freeze({
      duo_contract_version: 1,
      composition_preset_id: "",
      character_a_negative_prompt: "",
      character_b_negative_prompt: "",
      duo_isolation_mode: "balanced",
      duo_quality_mode: "standard",
      interaction_prompt: "",
      camera_prompt: "",
    });
    const controlledDuoPresetIds = new Set(Object.keys(CONTROLLED_DUO_PRESETS));

    const nextLabel = () => `Variant ${String.fromCharCode(65 + Math.min(variants.length, 25))}`;
    const setEditorStatus = (message, tone = "") => {
      if (!(editorStatus instanceof HTMLElement)) return;
      editorStatus.textContent = message;
      editorStatus.className = `experiment-editor-status${tone ? ` ${tone}` : ""}`;
    };
    const formValue = (name) => {
      const control = namedControl(form, name);
      if (control instanceof HTMLInputElement
          || control instanceof HTMLTextAreaElement
          || control instanceof HTMLSelectElement) return control.value;
      return "";
    };
    const collect = () => {
      const result = { label: labelInput.value.trim() };
      profileNames.forEach((name) => {
        const raw = formValue(name);
        if (name === "detailer_steps") {
          result[name] = raw && !namedControl(form, name)?.disabled ? Number(raw) : null;
        } else {
          result[name] = numericNames.has(name) ? Number(raw) : raw;
        }
      });
      if (result.composition_mode !== "duo" || result.duo_contract_version !== 2) {
        result.duo_contract_version = 1;
        result.composition_preset_id = "";
        result.character_a_negative_prompt = "";
        result.character_b_negative_prompt = "";
        result.duo_isolation_mode = "balanced";
        result.duo_quality_mode = "standard";
        result.interaction_prompt = "";
        result.camera_prompt = "";
      }
      result.loras = Array.from(form.querySelectorAll("[data-lora-native-slot]")).flatMap((slot) => {
        const id = slot.querySelector("[data-lora-native-id]");
        const weight = slot.querySelector("[data-lora-native-weight]");
        if (!(id instanceof HTMLSelectElement) || !id.value) return [];
        return [{ approval_id: id.value, weight: Number(weight?.value || "1") }];
      });
      return result;
    };
    const profileIsValid = (variant) => {
      const duo = variant.composition_mode === "duo";
      const contractVersion = Number(variant.duo_contract_version ?? 1);
      const workflowOption = Array.from(namedControl(form, "workflow_id")?.options || [])
        .find((option) => option.value === variant.workflow_id);
      const compositionValid = !duo ? (
        workflowOption?.dataset.regionalPrompting !== "true"
        && workflowOption?.dataset.duoContractV2 !== "true"
      ) : (
        variant.character_a_prompt.trim().length > 0
        && variant.character_b_prompt.trim().length > 0
        && ((contractVersion === 1
          && workflowOption?.dataset.regionalPrompting === "true") || (
          contractVersion === 2
          && workflowOption?.dataset.duoContractV2 === "true"
          && controlledDuoPresetIds.has(variant.composition_preset_id)
          && variant.duo_isolation_mode === (
            workflowOption?.dataset.duoStrictIsolation === "true" ? "strict" : "balanced"
          )
          && ["draft", "standard"].includes(variant.duo_quality_mode)
          && (variant.duo_isolation_mode !== "strict"
            || workflowOption?.dataset.duoStrictIsolation === "true")
        ))
      );
      return variant.label.length > 0
      && variant.prompt.trim().length > 0
      && variant.checkpoint_id.length > 0
      && variant.workflow_id.length > 0
      && compositionValid
      && (variant.detailer_steps == null || (workflowOption?.dataset.detailerSteps === "true"
        && Number.isInteger(variant.detailer_steps) && variant.detailer_steps >= 1
        && variant.detailer_steps <= 200))
      && profileNames.filter((name) => numericNames.has(name)).every(
        (name) => Number.isFinite(Number(variant[name] ?? profileDefaults[name])),
      )
      && variant.loras.every((item) => Number.isFinite(item.weight));
    };
    const profileIsWarmReady = (variant) => {
      const checkpoint = Array.from(namedControl(form, "checkpoint_id")?.options || [])
        .find((option) => option.value === variant.checkpoint_id);
      if (checkpoint?.dataset.warmReady !== "true") return false;
      return variant.loras.every((item) => {
        const option = form.querySelector(`[data-lora-option][data-lora-id="${item.approval_id}"]`);
        return option?.dataset.warmReady === "true";
      });
    };
    const dispatchProfile = (variant) => {
      profileNames.forEach((name) => {
        const control = namedControl(form, name);
        if (!(control instanceof HTMLInputElement)
            && !(control instanceof HTMLTextAreaElement)
            && !(control instanceof HTMLSelectElement)) return;
        control.value = String(variant[name] ?? profileDefaults[name] ?? "");
        control.dispatchEvent(new Event("change", { bubbles: true }));
        control.dispatchEvent(new Event("input", { bubbles: true }));
      });
      window.dispatchEvent(new CustomEvent("gen-automation:apply-lora-stack", {
        detail: {
          selections: variant.loras.map((item) => ({
            id: item.approval_id,
            weight: String(item.weight),
          })),
        },
      }));
      labelInput.value = variant.label;
    };
    const valueLabel = (name, value) => {
      const control = namedControl(form, name);
      if (!(control instanceof HTMLSelectElement)) return String(value);
      const option = Array.from(control.options).find((candidate) => candidate.value === value);
      return (option?.textContent || String(value)).split(" · ")[0].trim();
    };
    const stackKey = (variant) => variant.loras
      .map((item) => `${item.approval_id}:${item.weight}`)
      .join("|");
    const diffLabels = (variant, baseline, index) => {
      if (index === 0 || !baseline) return ["Baseline"];
      const diffs = [];
      if (variant.checkpoint_id !== baseline.checkpoint_id) {
        diffs.push(`Checkpoint: ${valueLabel("checkpoint_id", variant.checkpoint_id)}`);
      }
      if (variant.workflow_id !== baseline.workflow_id) {
        diffs.push(`Workflow: ${valueLabel("workflow_id", variant.workflow_id)}`);
      }
      if (stackKey(variant) !== stackKey(baseline)) diffs.push("LoRA stack");
      if (variant.prompt !== baseline.prompt) diffs.push("Prompt");
      if (variant.negative_prompt !== baseline.negative_prompt) diffs.push("Negative prompt");
      if (variant.composition_preset_id !== baseline.composition_preset_id
          || variant.camera_prompt !== baseline.camera_prompt) diffs.push("Duo composition");
      if (variant.interaction_prompt !== baseline.interaction_prompt) diffs.push("Duo interaction");
      if (variant.character_a_prompt !== baseline.character_a_prompt
          || variant.character_b_prompt !== baseline.character_b_prompt
          || variant.character_a_negative_prompt !== baseline.character_a_negative_prompt
          || variant.character_b_negative_prompt !== baseline.character_b_negative_prompt) {
        diffs.push("Character contracts");
      }
      if (variant.duo_isolation_mode !== baseline.duo_isolation_mode
          || variant.duo_quality_mode !== baseline.duo_quality_mode) diffs.push("Duo quality");
      if (variant.steps !== baseline.steps) diffs.push(`Steps ${variant.steps}`);
      if (variant.cfg !== baseline.cfg) diffs.push(`CFG ${variant.cfg}`);
      if (variant.sampler !== baseline.sampler || variant.scheduler !== baseline.scheduler) {
        diffs.push(`${variant.sampler} / ${variant.scheduler}`);
      }
      if (variant.width !== baseline.width || variant.height !== baseline.height) {
        diffs.push(`${variant.width}×${variant.height}`);
      }
      if (variant.detailer_prompt !== baseline.detailer_prompt
          || variant.detailer_denoise !== baseline.detailer_denoise
          || (variant.detailer_steps ?? null) !== (baseline.detailer_steps ?? null)) diffs.push("Face detailer");
      if (variant.hires_scale !== baseline.hires_scale
          || variant.hires_denoise !== baseline.hires_denoise) diffs.push("Hires settings");
      return diffs.length ? diffs : ["Same settings as A"];
    };
    const serialize = () => {
      planField.value = JSON.stringify(variants);
    };
    const render = () => {
      list.replaceChildren();
      variants.forEach((variant, index) => {
        const fragment = template.content.cloneNode(true);
        const card = fragment.querySelector("[data-experiment-variant-card]");
        const letter = fragment.querySelector("[data-experiment-variant-letter]");
        const name = fragment.querySelector("[data-experiment-variant-name]");
        const diffs = fragment.querySelector("[data-experiment-diffs]");
        card.dataset.experimentIndex = String(index);
        letter.textContent = String.fromCharCode(65 + index);
        name.value = variant.label;
        diffLabels(variant, variants[0], index).forEach((label) => {
          diffs.append(createNode("span", "experiment-diff-chip", label));
        });
        list.append(fragment);
      });
      const images = variants.length * Math.max(1, integerValue(outputCount?.value, 2));
      form.querySelector("[data-experiment-summary-variants]").textContent = String(variants.length);
      form.querySelector("[data-experiment-summary-images]").textContent = String(images);
      form.querySelector("[data-experiment-summary-jobs]").textContent = String(variants.length);
      if (count) count.textContent = `${variants.length} / ${maximum}`;
      if (empty) empty.hidden = variants.length !== 0;
      const ready = variants.length >= 2;
      if (submit instanceof HTMLButtonElement) submit.disabled = !ready;
      if (submitStatus) {
        submitStatus.textContent = ready
          ? `${images} images in ${variants.length} jobs, queued for one allocation.`
          : "Add at least two variants.";
      }
      serialize();
    };
    const finishEdit = () => {
      editingIndex = null;
      labelInput.value = nextLabel();
      saveButton.textContent = "Add current profile";
      if (editorHeading) editorHeading.textContent = `Build ${nextLabel()}`;
    };

    try {
      const restored = JSON.parse(planField.value || "[]");
      if (Array.isArray(restored)) variants = restored.slice(0, maximum);
    } catch (_error) {
      variants = [];
    }
    labelInput.value = nextLabel();
    render();

    saveButton.addEventListener("click", () => {
      if (!form.checkValidity()) {
        form.reportValidity();
        setEditorStatus("Fix the highlighted profile setting before saving this variant.", "warning");
        return;
      }
      const variant = collect();
      if (!profileIsValid(variant)) {
        setEditorStatus("Complete the prompt, model choices, and numeric settings first.", "warning");
        form.reportValidity();
        return;
      }
      if (!profileIsWarmReady(variant)) {
        setEditorStatus(
          "This profile includes a checkpoint or LoRA that is not in the worker manifest. Onboard it and redeploy the worker before queueing this variant.",
          "warning",
        );
        return;
      }
      const duplicateName = variants.some((item, index) => (
        index !== editingIndex && item.label.toLowerCase() === variant.label.toLowerCase()
      ));
      if (duplicateName) {
        setEditorStatus("Use a unique label for each variant.", "warning");
        labelInput.focus();
        return;
      }
      if (editingIndex === null) {
        if (variants.length >= maximum) {
          setEditorStatus(`The comparison is limited to ${maximum} variants.`, "warning");
          return;
        }
        variants.push(variant);
        setEditorStatus(`${variant.label} added. Change only what you want to compare.`, "success");
      } else {
        variants[editingIndex] = variant;
        setEditorStatus(`${variant.label} updated.`, "success");
      }
      finishEdit();
      render();
    });

    list.addEventListener("input", (event) => {
      const name = event.target.closest("[data-experiment-variant-name]");
      const card = event.target.closest("[data-experiment-variant-card]");
      if (!(name instanceof HTMLInputElement) || !card) return;
      const index = integerValue(card.dataset.experimentIndex, -1);
      if (!variants[index]) return;
      variants[index].label = name.value.slice(0, 80);
      serialize();
    });
    list.addEventListener("click", (event) => {
      const button = event.target.closest("[data-experiment-action]");
      const card = event.target.closest("[data-experiment-variant-card]");
      if (!(button instanceof HTMLButtonElement) || !card) return;
      const index = integerValue(card.dataset.experimentIndex, -1);
      const variant = variants[index];
      if (!variant) return;
      if (button.dataset.experimentAction === "load") {
        editingIndex = index;
        dispatchProfile(variant);
        saveButton.textContent = "Update variant";
        if (editorHeading) editorHeading.textContent = `Editing ${variant.label}`;
        form.querySelector("[data-experiment-editor]")?.scrollIntoView({ behavior: "smooth" });
      } else if (button.dataset.experimentAction === "duplicate") {
        if (variants.length >= maximum) return;
        const duplicate = JSON.parse(JSON.stringify(variant));
        duplicate.label = `${variant.label} copy`.slice(0, 80);
        variants.splice(index + 1, 0, duplicate);
        render();
      } else if (button.dataset.experimentAction === "delete") {
        variants.splice(index, 1);
        finishEdit();
        render();
      }
    });
    if (clearButton instanceof HTMLButtonElement) {
      clearButton.addEventListener("click", () => {
        finishEdit();
        setEditorStatus("Edit cleared; the profile fields are unchanged.");
      });
    }
    if (outputCount instanceof HTMLSelectElement) outputCount.addEventListener("change", render);
    if (randomSeed instanceof HTMLButtonElement && baseSeed instanceof HTMLInputElement) {
      randomSeed.addEventListener("click", () => {
        const values = new Uint32Array(2);
        window.crypto.getRandomValues(values);
        baseSeed.value = String((BigInt(values[0]) << 31n) | BigInt(values[1] >>> 1));
      });
    }
    form.addEventListener("submit", (event) => {
      variants.forEach((variant) => { variant.label = variant.label.trim(); });
      if (variants.length < 2 || variants.some((variant) => (
        !profileIsValid(variant) || !profileIsWarmReady(variant)
      ))) {
        event.preventDefault();
        if (submitStatus) submitStatus.textContent = "Fix invalid variants before queueing.";
        return;
      }
      serialize();
      if (submit instanceof HTMLButtonElement) {
        submit.disabled = true;
        submit.textContent = "Queuing comparison…";
      }
    }, { capture: true });
  }

  function initializeExperimentWarmSession() {
    document.querySelectorAll("[data-experiment-warm-session]").forEach((panel) => {
      const statusNode = panel.querySelector("[data-warm-session-status]");
      const heading = panel.querySelector("[data-warm-session-heading]");
      const actions = panel.querySelector("[data-warm-session-actions]");
      const countdownValue = panel.querySelector("[data-warm-countdown-value]");
      const countdownLabel = panel.querySelector("[data-warm-countdown-label]");
      const countdownDetail = panel.querySelector("[data-warm-countdown-detail]");
      const buttons = Array.from(panel.querySelectorAll("[data-warm-start], [data-warm-extend], [data-warm-end]"));
      const csrf = panel.dataset.csrfToken || "";
      let endpointAvailable = false;
      let statusTimer = 0;
      let countdownTimer = 0;
      let countdownTarget = 0;
      let countdownState = "off";
      let hardStopTarget = 0;
      const parseTimestamp = (value) => {
        if (typeof value !== "string") return 0;
        const parsed = Date.parse(value);
        return Number.isFinite(parsed) ? parsed : 0;
      };
      const formatCountdown = (seconds) => {
        const bounded = Math.max(0, Math.floor(seconds));
        const hours = Math.floor(bounded / 3600);
        const minutes = Math.floor((bounded % 3600) / 60);
        const remainder = bounded % 60;
        return hours > 0
          ? `${hours}:${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`
          : `${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`;
      };
      const renderCountdown = () => {
        if (!(countdownValue instanceof HTMLElement)) return;
        if (countdownState === "ending") {
          countdownValue.textContent = "Releasing";
          if (countdownLabel) countdownLabel.textContent = "GPU session";
          if (countdownDetail) countdownDetail.textContent = "Waiting for provider confirmation";
          return;
        }
        if (!["warm", "starting"].includes(countdownState) || countdownTarget <= 0) {
          countdownValue.textContent = "--:--";
          if (countdownLabel) countdownLabel.textContent = "GPU auto-stop";
          if (countdownDetail) countdownDetail.textContent = "Starts after a test is queued";
          return;
        }
        countdownValue.textContent = formatCountdown((countdownTarget - Date.now()) / 1000);
        if (countdownLabel) countdownLabel.textContent = countdownState === "warm"
          ? "Idle auto-stop" : "Allocation hard stop";
        if (countdownDetail) {
          const hardRemaining = hardStopTarget > 0
            ? formatCountdown((hardStopTarget - Date.now()) / 1000)
            : "--:--";
          countdownDetail.textContent = countdownState === "warm"
            ? `Absolute session cap in ${hardRemaining}`
            : "The countdown continues if allocation is delayed";
        }
      };
      const syncCountdown = (payload, state) => {
        window.clearInterval(countdownTimer);
        countdownState = state;
        hardStopTarget = parseTimestamp(payload.hard_expires_at);
        countdownTarget = state === "warm"
          ? parseTimestamp(payload.expires_at)
          : state === "starting" ? hardStopTarget : 0;
        renderCountdown();
        if (["warm", "starting"].includes(state) && countdownTarget > 0) {
          countdownTimer = window.setInterval(renderCountdown, 1000);
        }
      };
      const selectedArtifactStack = () => {
        const form = document.querySelector("[data-automation-form]");
        if (!(form instanceof HTMLFormElement)) return {};
        const checkpoint = namedControl(form, "checkpoint_id");
        const selectedCheckpoint = checkpoint instanceof HTMLSelectElement
          ? checkpoint.selectedOptions.item(0)
          : null;
        const checkpointSha256 = selectedCheckpoint?.dataset.checkpointSha256 || "";
        if (!/^[0-9a-f]{64}$/.test(checkpointSha256)) return null;
        const loraSha256s = [];
        for (const slot of form.querySelectorAll("[data-lora-native-slot]")) {
          const control = slot.querySelector("[data-lora-native-id]");
          if (!(control instanceof HTMLSelectElement) || !control.value) continue;
          const sha256 = control.selectedOptions.item(0)?.dataset.loraSha256 || "";
          if (!/^[0-9a-f]{64}$/.test(sha256)) return null;
          loraSha256s.push(sha256);
        }
        return {
          requested_checkpoint_sha256: checkpointSha256,
          requested_lora_sha256s: Array.from(new Set(loraSha256s)),
        };
      };
      const safeEndpoint = (value) => {
        try {
          const url = new URL(value, window.location.href);
          return url.origin === window.location.origin ? url.href : "";
        } catch (_error) { return ""; }
      };
      const render = (payload) => {
        if (!isRecord(payload) || payload.available !== true) return false;
        endpointAvailable = true;
        if (actions) actions.hidden = false;
        const state = ["off", "starting", "warm", "ending"].includes(payload.state)
          ? payload.state : "off";
        syncCountdown(payload, state);
        if (heading) {
          heading.textContent = state === "warm"
            ? "Focus session · GPU ready for follow-up tests"
            : state === "starting"
              ? "Focus session · allocating one GPU"
              : state === "ending"
                ? "Returning to standard mode"
                : "Standard mode · starts from zero";
        }
        const seconds = Math.max(0, integerValue(payload.remaining_seconds, 0));
        const hardSeconds = Math.max(0, integerValue(payload.hard_remaining_seconds, 0));
        const canExtend = (
          state === "warm"
          && payload.usable === true
          && hardSeconds - seconds >= 15 * 60
        );
        const cost = typeof payload.hourly_rate_usd === "string" ? payload.hourly_rate_usd : "";
        const maximumCost = typeof payload.max_cost_usd === "string" ? payload.max_cost_usd : "";
        if (statusNode) {
          if (state === "warm") {
            statusNode.textContent = (
              `${Math.ceil(seconds / 60)} idle minutes remain`
              + `${cost ? ` at up to $${cost}/hour` : ""}. `
              + `Absolute auto-stop in ${Math.ceil(hardSeconds / 60)} minutes`
              + `${maximumCost ? ` · session cap $${maximumCost}` : ""}.`
            );
          } else if (state === "starting") {
            statusNode.textContent = "Allocating the single GPU now. Keep editing; queued batches will reuse it when ready.";
          } else if (state === "ending") {
            statusNode.textContent = "Releasing the warm worker and returning to scale-to-zero.";
          } else {
            statusNode.textContent = "Focus is off. The next Lab test scales from zero and starts a bounded 15-minute follow-up window.";
          }
        }
        buttons.forEach((button) => {
          if (button.hasAttribute("data-warm-start")) button.hidden = state !== "off";
          if (button.hasAttribute("data-warm-extend")) button.hidden = !canExtend;
          if (button.hasAttribute("data-warm-end")) button.hidden = !["starting", "warm"].includes(state);
        });
        return state;
      };
      const statusUrl = safeEndpoint(panel.dataset.warmStatusUrl || "");
      if (!statusUrl) return;
      const scheduleStatusRefresh = (state) => {
        window.clearTimeout(statusTimer);
        const delay = ["starting", "ending"].includes(state)
          ? 5000
          : state === "warm" ? 15000 : 0;
        if (delay) statusTimer = window.setTimeout(refreshStatus, delay);
      };
      const refreshStatus = async () => {
        try {
          const response = await fetch(statusUrl, {
            credentials: "same-origin",
            cache: "no-store",
            headers: { Accept: "application/json" },
          });
          if ([404, 501].includes(response.status)) {
            if (statusNode) statusNode.textContent = "Normal Automation queues still work; optional warm follow-up is not enabled yet.";
            return;
          }
          if (!response.ok) throw new Error("warm status unavailable");
          const state = render(await response.json());
          if (state) scheduleStatusRefresh(state);
        } catch (_error) {
          if (statusNode) statusNode.textContent = "Warm-session status is temporarily unavailable. Normal Automation queues still work.";
        }
      };
      refreshStatus();
      buttons.forEach((button) => button.addEventListener("click", async () => {
        if (!endpointAvailable) return;
        const url = safeEndpoint(
          button.hasAttribute("data-warm-start") ? panel.dataset.warmStartUrl
            : button.hasAttribute("data-warm-extend") ? panel.dataset.warmExtendUrl
              : panel.dataset.warmEndUrl,
        );
        if (!url) return;
        buttons.forEach((item) => { item.disabled = true; });
        try {
          const configuredDuration = integerValue(button.dataset.warmDurationMinutes, 15);
          const durationMinutes = button.hasAttribute("data-warm-start")
            && configuredDuration === 90
            ? 90
            : 15;
          const body = button.hasAttribute("data-warm-end")
            ? {}
            : { duration_minutes: durationMinutes };
          if (button.hasAttribute("data-warm-start")) {
            const artifactStack = selectedArtifactStack();
            if (artifactStack === null) throw new Error("warm artifact selection unavailable");
            Object.assign(body, artifactStack);
          }
          const response = await fetch(url, {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: { Accept: "application/json", "Content-Type": "application/json", "X-CSRF-Token": csrf },
            body: JSON.stringify(body),
          });
          if (!response.ok) throw new Error("warm session update failed");
          const state = render(await response.json());
          if (state) scheduleStatusRefresh(state);
        } catch (_error) {
          if (statusNode) statusNode.textContent = "Warm session could not be changed. Queued Automation work is unaffected.";
        } finally {
          buttons.forEach((item) => { item.disabled = false; });
        }
      }));
      window.addEventListener("pagehide", () => {
        window.clearTimeout(statusTimer);
        window.clearInterval(countdownTimer);
      }, { once: true });
    });
  }

  function initializeExperimentLabWorkspace() {
    const workspace = document.querySelector("[data-experiment-lab-workspace]");
    const form = workspace?.querySelector("[data-experiment-lab-form]");
    const root = workspace?.querySelector("[data-experiment-lab-output]");
    if (!(workspace instanceof HTMLElement)
        || !(form instanceof HTMLFormElement)
        || !(root instanceof HTMLElement)) return;

    const title = namedControl(form, "title");
    const slug = namedControl(form, "slug");
    const submission = namedControl(form, "submission_id");
    if (title instanceof HTMLInputElement && slug instanceof HTMLInputElement
        && !title.value.trim() && !slug.value.trim()) {
      const now = new Date();
      const date = now.toISOString().slice(0, 10);
      const time = now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      const suffix = submission instanceof HTMLInputElement
        ? submission.value.replaceAll("-", "").slice(0, 8)
        : Date.now().toString(36);
      title.value = `Experiment ${date} ${time}`;
      slug.value = `experiment-${date}-${suffix}`;
      title.dispatchEvent(new Event("input", { bubbles: true }));
      slug.dispatchEvent(new Event("input", { bubbles: true }));
    }

    const gallery = root.querySelector("[data-experiment-lab-gallery]");
    const galleryHeading = root.querySelector("[data-experiment-lab-gallery-heading]");
    const empty = root.querySelector("[data-experiment-lab-output-empty]");
    const active = root.querySelector("[data-experiment-lab-active]");
    const activeImage = root.querySelector("[data-experiment-lab-active-image]");
    const activeTitle = root.querySelector("[data-experiment-lab-active-title]");
    const activeMeta = root.querySelector("[data-experiment-lab-active-meta]");
    const activeOpen = root.querySelector("[data-experiment-lab-active-open]");
    const reuseButton = root.querySelector("[data-experiment-lab-reuse]");
    const reuseStatus = root.querySelector("[data-experiment-lab-reuse-status]");
    const count = root.querySelector("[data-experiment-lab-output-count]");
    const progress = root.querySelector("[data-experiment-lab-progress]");
    const progressbar = root.querySelector("[data-experiment-lab-progressbar]");
    const progressFill = root.querySelector("[data-experiment-lab-progress-fill]");
    const progressLabel = root.querySelector("[data-experiment-lab-progress-label]");
    const stage = root.querySelector("[data-experiment-lab-stage]");
    const networkStatus = root.querySelector("[data-experiment-lab-network-status]");
    if (!(gallery instanceof HTMLOListElement)) return;

    const assets = new Map();
    let selectedAssetId = "";
    let cursor = "";
    let expected = Math.max(0, integerValue(root.dataset.expectedImages, 0));
    let progressTimer = 0;
    let assetTimer = 0;
    let progressTerminal = false;
    let assetRefreshRunning = false;
    const assetIdPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

    const safeUrl = (value) => {
      if (typeof value !== "string" || value.length === 0 || value.length > 16_384) return "";
      try {
        const url = new URL(value, window.location.href);
        return url.origin === window.location.origin ? url.href : "";
      } catch (_error) { return ""; }
    };
    const progressUrl = safeUrl(root.dataset.progressUrl || "");
    const assetsUrl = safeUrl(root.dataset.assetsUrl || "");
    const safeAssetUrl = (value, id) => {
      const url = safeUrl(value);
      return url && new URL(url).pathname.toLowerCase().startsWith(
        `/dashboard/assets/${id.toLowerCase()}/`,
      ) ? url : "";
    };
    const normalizedAsset = (item) => {
      if (!isRecord(item) || typeof item.asset_id !== "string"
          || !assetIdPattern.test(item.asset_id)) return null;
      const id = item.asset_id.toLowerCase();
      const previewUrl = safeAssetUrl(item.preview_url, id);
      const viewUrl = safeAssetUrl(item.view_url, id);
      const detailsUrl = safeAssetUrl(item.generation_details_url, id);
      if (!previewUrl || !viewUrl || !detailsUrl) return null;
      return {
        id,
        batchName: typeof item.batch_name === "string" ? item.batch_name.slice(0, 120) : "",
        detailsUrl,
        downloadUrl: safeAssetUrl(item.download_url, id),
        height: Math.max(1, integerValue(item.height, 1)),
        position: Math.max(1, integerValue(item.queue_position, assets.size + 1)),
        previewUrl,
        viewUrl,
        width: Math.max(1, integerValue(item.width, 1)),
      };
    };
    const setReuseStatus = (message, tone = "") => {
      if (!(reuseStatus instanceof HTMLElement)) return;
      reuseStatus.textContent = message;
      reuseStatus.className = `experiment-lab-reuse-status${tone ? ` ${tone}` : ""}`;
    };
    const reuseAsset = async (asset) => {
      if (!asset || !asset.detailsUrl) return;
      if (reuseButton instanceof HTMLButtonElement) reuseButton.disabled = true;
      setReuseStatus("Loading exact settings…");
      try {
        const response = await fetch(asset.detailsUrl, {
          credentials: "same-origin",
          cache: "no-store",
          headers: { Accept: "application/json" },
        });
        if (!response.ok || response.redirected) throw new Error("details unavailable");
        const details = sanitizedGenerationDetails(await response.json());
        if (!details.available) throw new Error("details unavailable");
        const result = applyGenerationDetailsToExperimentLab(form, details);
        if (!result.applied) throw new Error("settings unavailable");
        const warning = result.missing.length > 0 ? ` ${result.missing.join(" ")}` : "";
        setReuseStatus(`Image ${asset.position} settings loaded into the controls.${warning}`, result.missing.length ? "warning" : "success");
      } catch (_error) {
        setReuseStatus("The exact settings could not be loaded. The current controls were left unchanged.", "warning");
      } finally {
        if (reuseButton instanceof HTMLButtonElement) reuseButton.disabled = false;
      }
    };
    const selectAsset = (asset, reuse = false) => {
      if (!asset) return;
      selectedAssetId = asset.id;
      gallery.querySelectorAll("[data-experiment-lab-thumbnail]").forEach((button) => {
        const selected = button.dataset.assetId === asset.id;
        button.classList.toggle("is-selected", selected);
        button.setAttribute("aria-current", selected ? "true" : "false");
      });
      if (active instanceof HTMLElement) active.hidden = false;
      if (empty instanceof HTMLElement) empty.hidden = true;
      if (activeImage instanceof HTMLImageElement) {
        activeImage.src = asset.previewUrl;
        activeImage.alt = `Generated image ${asset.position}${asset.batchName ? ` from ${asset.batchName}` : ""}`;
        activeImage.width = asset.width;
        activeImage.height = asset.height;
      }
      if (activeTitle) activeTitle.textContent = `Image ${asset.position}`;
      if (activeMeta) activeMeta.textContent = [
        asset.batchName || "Generated",
        `${asset.width} × ${asset.height}`,
      ].join(" · ");
      if (reuse) reuseAsset(asset);
    };
    const addAsset = (asset) => {
      const card = createNode("li", "experiment-lab-thumbnail-card");
      card.dataset.assetCard = "";
      card.dataset.assetId = asset.id;
      card.dataset.assetLabel = `Image ${asset.position}`;
      card.dataset.assetPreviewUrl = asset.previewUrl;
      card.dataset.assetViewUrl = asset.viewUrl;
      const button = createNode("button", "experiment-lab-thumbnail");
      button.type = "button";
      button.dataset.experimentLabThumbnail = "";
      button.dataset.assetId = asset.id;
      button.setAttribute("aria-label", `Select generated image ${asset.position}`);
      const image = document.createElement("img");
      image.className = "asset-preview";
      image.src = asset.previewUrl;
      image.alt = "";
      image.loading = "lazy";
      image.decoding = "async";
      image.referrerPolicy = "no-referrer";
      image.width = asset.width;
      image.height = asset.height;
      button.append(image, createNode("span", "", String(asset.position)));
      button.addEventListener("click", (event) => {
        event.stopPropagation();
        selectAsset(asset, true);
      });
      const open = createNode("a", "experiment-lab-thumbnail-open", "Full screen");
      open.href = asset.viewUrl;
      open.dataset.assetViewerTrigger = "";
      card.append(button, open);
      asset.card = card;
      asset.open = open;
      gallery.append(card);
      if (galleryHeading instanceof HTMLElement) galleryHeading.hidden = false;
    };
    const renderCount = () => {
      if (count) count.textContent = expected > 0
        ? `${assets.size} / ${expected}` : `${assets.size} image${assets.size === 1 ? "" : "s"}`;
    };
    const scheduleAssets = (delay = 3000) => {
      window.clearTimeout(assetTimer);
      if (!progressTerminal || assets.size < expected) {
        assetTimer = window.setTimeout(refreshAssets, Math.min(30_000, Math.max(2_000, delay)));
      }
    };
    async function refreshAssets() {
      if (!assetsUrl || assetRefreshRunning) return;
      assetRefreshRunning = true;
      try {
        let pages = 0;
        let hasMore = true;
        while (hasMore && pages < 8) {
          const url = new URL(assetsUrl);
          url.searchParams.set("limit", "64");
          if (cursor) url.searchParams.set("cursor", cursor);
          const response = await fetch(url.href, {
            credentials: "same-origin",
            cache: "no-store",
            headers: { Accept: "application/json" },
          });
          if (!response.ok || response.redirected) throw new Error("assets unavailable");
          const payload = await response.json();
          const items = isRecord(payload) && Array.isArray(payload.assets) ? payload.assets : null;
          if (items === null) throw new Error("invalid assets");
          let latest = null;
          items.forEach((item) => {
            const asset = normalizedAsset(item);
            if (!asset || assets.has(asset.id)) return;
            assets.set(asset.id, asset);
            addAsset(asset);
            latest = asset;
          });
          if (latest && !selectedAssetId) selectAsset(latest, false);
          if (typeof payload.next_cursor === "string" && payload.next_cursor.length <= 4096) {
            cursor = payload.next_cursor;
          }
          hasMore = payload.has_more === true;
          pages += 1;
        }
        renderCount();
        if (networkStatus) networkStatus.textContent = assets.size > 0
          ? "Verified images update automatically. Select one to restore its exact controls."
          : "Waiting for the first verified image…";
        document.dispatchEvent(new CustomEvent("gen-automation:assets-updated", {
          detail: { root: gallery },
        }));
      } catch (_error) {
        if (networkStatus) networkStatus.textContent = "Live results were interrupted; retrying automatically.";
      } finally {
        assetRefreshRunning = false;
        scheduleAssets();
      }
    }
    const scheduleProgress = (delay = 3000) => {
      window.clearTimeout(progressTimer);
      if (!progressTerminal) {
        progressTimer = window.setTimeout(refreshProgress, Math.min(30_000, Math.max(2_000, delay)));
      }
    };
    async function refreshProgress() {
      if (!progressUrl) return;
      try {
        const response = await fetch(progressUrl, {
          credentials: "same-origin",
          cache: "no-store",
          headers: { Accept: "application/json" },
        });
        if (!response.ok || response.redirected) throw new Error("progress unavailable");
        const payload = await response.json();
        if (!isRecord(payload) || !isRecord(payload.stage) || !isRecord(payload.images)) {
          throw new Error("invalid progress");
        }
        const generated = Math.max(0, integerValue(payload.images.generated, 0));
        expected = Math.max(0, integerValue(payload.images.expected, expected));
        const percent = Math.max(0, Math.min(100, Number(payload.images.percent) || 0));
        if (progress instanceof HTMLElement) progress.hidden = false;
        if (stage) stage.textContent = typeof payload.stage.label === "string"
          ? payload.stage.label : "Generating";
        if (progressLabel) progressLabel.textContent = `${generated} / ${expected} images`;
        if (progressFill instanceof HTMLElement) progressFill.style.width = `${percent}%`;
        if (progressbar instanceof HTMLElement) {
          progressbar.setAttribute("aria-valuemax", String(Math.max(1, expected)));
          progressbar.setAttribute("aria-valuenow", String(generated));
        }
        renderCount();
        progressTerminal = payload.ready_for_review === true
          || ["review", "cancelled"].includes(payload.stage.key)
          || (payload.stage.key === "error"
            && isRecord(payload.error)
            && payload.error.retryable === false);
        await refreshAssets();
        scheduleProgress(integerValue(payload.poll_after_ms, 3000));
      } catch (_error) {
        if (networkStatus) networkStatus.textContent = "Run status is temporarily unavailable; retrying automatically.";
        scheduleProgress(6000);
      }
    }

    if (activeOpen instanceof HTMLButtonElement) {
      activeOpen.addEventListener("click", () => assets.get(selectedAssetId)?.open?.click());
    }
    if (reuseButton instanceof HTMLButtonElement) {
      reuseButton.addEventListener("click", () => reuseAsset(assets.get(selectedAssetId)));
    }
    renderCount();
    if (assetsUrl) window.setTimeout(refreshAssets, 200);
    if (progressUrl) window.setTimeout(refreshProgress, 200);
    window.addEventListener("pagehide", () => {
      window.clearTimeout(assetTimer);
      window.clearTimeout(progressTimer);
    }, { once: true });
  }

  function initializeExperimentResults() {
    const root = document.querySelector("[data-experiment-results]");
    if (!(root instanceof HTMLElement)) return;
    const statusNode = root.querySelector("[data-experiment-results-status]");
    const progressLabel = root.querySelector("[data-experiment-progress-label]");
    const progressPercent = root.querySelector("[data-experiment-progress-percent]");
    const progressbar = root.querySelector("[data-experiment-progressbar]");
    const progressFill = root.querySelector("[data-experiment-progress-fill]");
    const gpuBilling = createGpuBillingTimer(root);
    const known = new Set();
    let stopped = false;
    const safeUrl = (value) => {
      try {
        const url = new URL(value, window.location.href);
        return url.origin === window.location.origin ? url.href : "";
      } catch (_error) { return ""; }
    };
    const progressUrl = safeUrl(root.dataset.progressUrl || "");
    const assetsUrl = safeUrl(root.dataset.assetsUrl || "");
    const assetUrl = (value, id) => {
      const url = safeUrl(value);
      return url && new URL(url).pathname.startsWith(`/dashboard/assets/${id}/`) ? url : "";
    };
    const assetCard = (asset) => {
      const id = typeof asset.asset_id === "string" ? asset.asset_id : "";
      const view = assetUrl(asset.view_url, id);
      const preview = assetUrl(asset.preview_url, id);
      if (!id || !view || !preview) return null;
      const card = createNode("article", "asset-card experiment-asset-card");
      card.dataset.assetCard = "";
      card.dataset.assetId = id;
      card.dataset.assetPreviewUrl = preview;
      card.dataset.assetViewUrl = view;
      card.dataset.outputIndex = String(Math.max(0, integerValue(asset.output_index, 0)));
      const link = createNode("a", "asset-preview-link");
      link.href = view;
      link.dataset.assetViewerTrigger = "";
      const image = document.createElement("img");
      image.className = "asset-preview";
      image.dataset.assetViewerImage = "";
      image.src = preview;
      image.alt = `Generated sample ${Math.max(0, integerValue(asset.output_index, 0)) + 1}`;
      image.loading = "lazy";
      image.decoding = "async";
      image.referrerPolicy = "no-referrer";
      image.width = Math.max(1, integerValue(asset.width, 1));
      image.height = Math.max(1, integerValue(asset.height, 1));
      link.append(image);
      card.append(link);
      const footer = createNode("div", "experiment-asset-footer");
      footer.append(createNode("strong", "", `Sample ${Math.max(0, integerValue(asset.output_index, 0)) + 1}`));
      const download = assetUrl(asset.download_url, id);
      if (download) {
        const anchor = createNode("a", "text-button", "Download");
        anchor.href = download;
        anchor.dataset.assetDownload = "";
        footer.append(anchor);
      }
      card.append(footer);
      const detailsUrl = assetUrl(asset.generation_details_url, id);
      if (detailsUrl) {
        const details = createNode("details", "generation-details");
        details.dataset.generationDetails = "";
        details.dataset.generationDetailsUrl = detailsUrl;
        details.append(createNode("summary", "", "Full prompt & settings"));
        const body = createNode("div", "generation-details-body");
        body.dataset.generationDetailsBody = "";
        const loading = createNode("p", "generation-details-status", "Open to load exact settings.");
        loading.dataset.generationDetailsStatus = "";
        body.append(loading);
        details.append(body);
        card.append(details);
      }
      return card;
    };
    const refreshAssets = async () => {
      if (!assetsUrl || stopped) return;
      try {
        const response = await fetch(assetsUrl, { credentials: "same-origin", cache: "no-store", headers: { Accept: "application/json" } });
        if (!response.ok) throw new Error("asset refresh failed");
        const payload = await response.json();
        if (!isRecord(payload) || !Array.isArray(payload.variants)) throw new Error("invalid assets");
        payload.variants.forEach((variant) => {
          if (!isRecord(variant) || !Array.isArray(variant.assets)) return;
          const index = Math.max(0, integerValue(variant.index, 0));
          const grid = root.querySelector(`[data-experiment-variant-assets="${index}"]`);
          const empty = root.querySelector(`[data-experiment-variant-empty="${index}"]`);
          if (!(grid instanceof HTMLElement)) return;
          variant.assets.sort((a, b) => integerValue(a.output_index, 0) - integerValue(b.output_index, 0));
          variant.assets.forEach((asset) => {
            if (!isRecord(asset) || known.has(asset.asset_id)) return;
            const card = assetCard(asset);
            if (!card) return;
            known.add(asset.asset_id);
            grid.append(card);
          });
          if (empty) empty.hidden = grid.childElementCount > 0;
          document.dispatchEvent(new CustomEvent("gen-automation:assets-updated", { detail: { root: grid } }));
        });
        if (statusNode) statusNode.textContent = "Results are updated automatically.";
      } catch (_error) {
        if (statusNode) statusNode.textContent = "Network interrupted live results; retrying automatically.";
      }
    };
    const refreshProgress = async () => {
      if (!progressUrl || stopped) return;
      try {
        const response = await fetch(progressUrl, { credentials: "same-origin", cache: "no-store", headers: { Accept: "application/json" } });
        if (!response.ok) throw new Error("progress failed");
        const payload = await response.json();
        if (!isRecord(payload) || !Array.isArray(payload.variants)) throw new Error("invalid progress");
        const generated = Math.max(0, integerValue(payload.generated, 0));
        const expected = Math.max(0, integerValue(payload.expected, 0));
        const percent = Math.max(0, Math.min(100, Number(payload.percent) || 0));
        if (progressLabel) progressLabel.textContent = `${generated} / ${expected} images`;
        if (progressPercent) progressPercent.textContent = `${percent.toFixed(1)}%`;
        if (progressFill) progressFill.style.width = `${percent}%`;
        if (progressbar) {
          progressbar.setAttribute("aria-valuemax", String(expected));
          progressbar.setAttribute("aria-valuenow", String(generated));
        }
        gpuBilling?.render(payload.gpu_billing);
        payload.variants.forEach((variant) => {
          if (!isRecord(variant) || !isRecord(variant.stage) || !isRecord(variant.images)) return;
          const node = root.querySelector(`[data-experiment-variant="${integerValue(variant.index, 0)}"] [data-experiment-variant-status]`);
          if (node) node.textContent = `${variant.stage.label || "Queued"} · ${integerValue(variant.images.generated, 0)}/${integerValue(variant.images.expected, 0)}`;
        });
        await refreshAssets();
        const comparisonComplete = payload.complete === true;
        if (comparisonComplete && gpuBilling?.isPending() !== true) {
          stopped = true;
          if (statusNode) statusNode.textContent = "Comparison complete. Open any image to inspect it at full size.";
          return;
        }
        if (comparisonComplete && statusNode) {
          const message = "Comparison complete. Shared GPU billing has not settled; this timer will freeze after Salad confirms the session ended.";
          if (statusNode.textContent !== message) statusNode.textContent = message;
        }
      } catch (_error) {
        if (statusNode) statusNode.textContent = "Network interrupted live progress; retrying automatically.";
      }
      window.setTimeout(refreshProgress, 3000);
    };
    root.querySelectorAll("[data-experiment-result-tab]").forEach((tab) => {
      tab.addEventListener("click", () => {
        root.querySelectorAll("[data-experiment-result-tab]").forEach((candidate) => candidate.setAttribute("aria-selected", String(candidate === tab)));
        root.querySelectorAll("[data-experiment-variant]").forEach((column) => column.classList.toggle("mobile-selected", column.dataset.experimentVariant === tab.dataset.experimentResultTab));
      });
    });
    root.querySelector('[data-experiment-variant="0"]')?.classList.add("mobile-selected");
    refreshProgress();
  }

  function initializeReviewBootstrap() {
    const form = document.querySelector("form[data-review-bootstrap]");
    if (!(form instanceof HTMLFormElement)) return;
    const submit = () => {
      if (!form.isConnected || form.dataset.reviewBootstrapSubmitted === "true") return;
      form.dataset.reviewBootstrapSubmitted = "true";
      form.setAttribute("aria-busy", "true");
      form.requestSubmit();
    };
    window.requestAnimationFrame(submit);
  }

  function initializeWatermarkComposers() {
    const trimmedWatermarks = new Map();

    const trimTransparentCanvas = async (url) => {
      if (trimmedWatermarks.has(url)) return trimmedWatermarks.get(url);
      const pending = (async () => {
        const image = new Image();
        image.src = url;
        await image.decode();
        if (!image.naturalWidth || !image.naturalHeight) throw new Error("empty watermark");

        const canvas = document.createElement("canvas");
        canvas.width = image.naturalWidth;
        canvas.height = image.naturalHeight;
        const context = canvas.getContext("2d", { willReadFrequently: true });
        if (!context) throw new Error("watermark preview is unavailable");
        context.drawImage(image, 0, 0);
        const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data;
        let left = canvas.width;
        let right = -1;
        let top = canvas.height;
        let bottom = -1;
        for (let y = 0; y < canvas.height; y += 1) {
          for (let x = 0; x < canvas.width; x += 1) {
            if (pixels[(y * canvas.width + x) * 4 + 3] === 0) continue;
            left = Math.min(left, x);
            right = Math.max(right, x);
            top = Math.min(top, y);
            bottom = Math.max(bottom, y);
          }
        }
        if (right < left || bottom < top) throw new Error("watermark has no visible pixels");

        const cropped = document.createElement("canvas");
        cropped.width = right - left + 1;
        cropped.height = bottom - top + 1;
        const croppedContext = cropped.getContext("2d");
        if (!croppedContext) throw new Error("watermark preview is unavailable");
        croppedContext.drawImage(
          canvas,
          left,
          top,
          cropped.width,
          cropped.height,
          0,
          0,
          cropped.width,
          cropped.height,
        );
        return Object.freeze({
          canvas: cropped,
          width: cropped.width,
          height: cropped.height,
        });
      })();
      trimmedWatermarks.set(url, pending);
      return pending;
    };

    document.querySelectorAll("[data-watermark-composer]").forEach((composer) => {
      if (!(composer instanceof HTMLElement)) return;
      const form = composer.closest("form");
      if (!(form instanceof HTMLFormElement)) return;
      const assetSelect = form.querySelector("[data-watermark-asset-select]");
      const placementsField = form.querySelector("[data-watermark-placements]");
      const globalPosition = form.querySelector('input[name="watermark_position"]');
      const completeStatus = form.querySelector("[data-watermark-complete-status]");
      const renderStatus = composer.querySelector("[data-watermark-render-status]");
      const step = composer.querySelector("[data-watermark-step]");
      const previous = composer.querySelector("[data-watermark-previous]");
      const next = composer.querySelector("[data-watermark-next]");
      const slides = Array.from(composer.querySelectorAll("[data-watermark-slide]"));
      const thumbnails = Array.from(composer.querySelectorAll("[data-watermark-thumbnail]"));
      if (
        !(assetSelect instanceof HTMLSelectElement)
        || !(placementsField instanceof HTMLInputElement)
        || !(globalPosition instanceof HTMLInputElement)
        || !(previous instanceof HTMLButtonElement)
        || !(next instanceof HTMLButtonElement)
        || !slides.length
      ) return;

      let currentIndex = 0;
      let watermarkRequest = 0;
      const placements = {};
      const relativeScale = 1_000_000;
      const watermarkWidth = Number.parseInt(composer.dataset.watermarkWidth || "264000", 10);
      const watermarkMargin = Number.parseInt(composer.dataset.watermarkMargin || "12000", 10);
      composer.style.setProperty(
        "--watermark-width",
        `${(watermarkWidth / relativeScale) * 100}%`,
      );

      const currentAssetId = assetSelect.dataset.watermarkCurrentAssetId || "";
      const hasCurrentAsset = currentAssetId && Array.from(assetSelect.options).some(
        (option) => option.value === currentAssetId,
      );
      if (hasCurrentAsset) {
        // A rendered revision is authoritative. Never let a browser preference silently
        // replace the watermark the operator is currently previewing.
        assetSelect.value = currentAssetId;
      } else {
        try {
          const savedAssetId = window.localStorage.getItem(
            scopedStorageKey(X_WATERMARK_ASSET_STORAGE_KEY),
          );
          if (savedAssetId && Array.from(assetSelect.options).some(
            (option) => option.value === savedAssetId,
          )) {
            assetSelect.value = savedAssetId;
          } else if (!assetSelect.value && assetSelect.options.length > 1) {
            assetSelect.selectedIndex = 1;
          }
        } catch (_error) {
          if (!assetSelect.value && assetSelect.options.length > 1) assetSelect.selectedIndex = 1;
        }
      }
      slides.forEach((slide) => {
        if (!(slide instanceof HTMLElement) || !slide.dataset.assetId) return;
        const source = slide.querySelector(".x-watermark-source");
        if (source instanceof HTMLImageElement) {
          const width = Number.parseFloat(source.getAttribute("width") || "0");
          const height = Number.parseFloat(source.getAttribute("height") || "0");
          if (width > 0 && height > 0) {
            const margin = Math.floor(
              Math.min(width, height) * watermarkMargin / relativeScale,
            );
            slide.style.setProperty("--watermark-inset-x", `${(margin / width) * 100}%`);
            slide.style.setProperty("--watermark-inset-y", `${(margin / height) * 100}%`);
          }
        }
        const checked = slide.querySelector("[data-watermark-corner]:checked");
        placements[slide.dataset.assetId] = checked instanceof HTMLInputElement
          ? checked.value
          : "bottom_right";
      });

      const updatePlacementPayload = () => {
        placementsField.value = JSON.stringify(placements);
        if (completeStatus instanceof HTMLElement) {
          completeStatus.textContent = `${Object.keys(placements).length} placements ready`;
        }
      };
      const showSlide = (requestedIndex) => {
        currentIndex = Math.max(0, Math.min(slides.length - 1, requestedIndex));
        slides.forEach((slide, index) => {
          if (!(slide instanceof HTMLElement)) return;
          slide.hidden = index !== currentIndex;
          slide.setAttribute("aria-hidden", index === currentIndex ? "false" : "true");
        });
        thumbnails.forEach((thumbnail, index) => {
          if (!(thumbnail instanceof HTMLButtonElement)) return;
          if (index === currentIndex) thumbnail.setAttribute("aria-current", "true");
          else thumbnail.removeAttribute("aria-current");
        });
        previous.disabled = currentIndex === 0;
        next.disabled = currentIndex === slides.length - 1;
        if (step instanceof HTMLElement) {
          step.textContent = `Image ${currentIndex + 1} of ${slides.length}`;
        }
      };
      const paintWatermarkOverlay = (slide, prepared) => {
        if (!(slide instanceof HTMLElement)) throw new Error("invalid watermark slide");
        const source = slide.querySelector(".x-watermark-source");
        const overlay = slide.querySelector("[data-watermark-overlay]");
        if (!(source instanceof HTMLImageElement) || !(overlay instanceof HTMLCanvasElement)) {
          throw new Error("watermark preview is unavailable");
        }
        const imageWidth = Number.parseInt(source.getAttribute("width") || "0", 10);
        const imageHeight = Number.parseInt(source.getAttribute("height") || "0", 10);
        if (imageWidth <= 0 || imageHeight <= 0) {
          throw new Error("watermark preview dimensions are invalid");
        }
        const margin = Math.floor(
          Math.min(imageWidth, imageHeight) * watermarkMargin / relativeScale,
        );
        const availableWidth = imageWidth - 2 * margin;
        const availableHeight = imageHeight - 2 * margin;
        let targetWidth = Math.max(
          1,
          Math.floor(imageWidth * watermarkWidth / relativeScale),
        );
        targetWidth = Math.min(targetWidth, availableWidth);
        let targetHeight = Math.max(1, Math.floor(prepared.height * targetWidth / prepared.width));
        if (targetHeight > availableHeight) {
          targetHeight = availableHeight;
          targetWidth = Math.max(1, Math.floor(prepared.width * targetHeight / prepared.height));
        }
        if (targetWidth <= 0 || targetHeight <= 0) {
          throw new Error("watermark does not fit this teaser");
        }
        overlay.width = targetWidth;
        overlay.height = targetHeight;
        overlay.style.width = `${(targetWidth / imageWidth) * 100}%`;
        overlay.style.height = `${(targetHeight / imageHeight) * 100}%`;
        const context = overlay.getContext("2d");
        if (!context) throw new Error("watermark preview is unavailable");
        context.clearRect(0, 0, targetWidth, targetHeight);
        context.drawImage(prepared.canvas, 0, 0, targetWidth, targetHeight);
        overlay.hidden = false;
      };
      const updateWatermarkPreview = async () => {
        const request = ++watermarkRequest;
        const option = assetSelect.selectedOptions[0];
        const previewUrl = option?.dataset.watermarkPreviewUrl || "";
        const overlays = composer.querySelectorAll("[data-watermark-overlay]");
        if (!previewUrl) {
          overlays.forEach((overlay) => {
            if (overlay instanceof HTMLCanvasElement) overlay.hidden = true;
          });
          if (renderStatus instanceof HTMLElement) {
            renderStatus.textContent = "Choose a saved watermark to see the final placement.";
          }
          return;
        }
        if (renderStatus instanceof HTMLElement) renderStatus.textContent = "Loading watermark preview…";
        try {
          const prepared = await trimTransparentCanvas(previewUrl);
          if (request !== watermarkRequest) return;
          slides.forEach((slide) => paintWatermarkOverlay(slide, prepared));
          if (renderStatus instanceof HTMLElement) {
            renderStatus.textContent = "Preview ready · final downloads use the same placement.";
          }
        } catch (_error) {
          if (request !== watermarkRequest) return;
          overlays.forEach((overlay) => {
            if (overlay instanceof HTMLCanvasElement) overlay.hidden = true;
          });
          if (renderStatus instanceof HTMLElement) {
            renderStatus.textContent = "The watermark preview could not load. Reload before preparing teasers.";
          }
        }
      };

      slides.forEach((slide) => {
        if (!(slide instanceof HTMLElement) || !slide.dataset.assetId) return;
        slide.querySelectorAll("[data-watermark-corner]").forEach((input) => {
          if (!(input instanceof HTMLInputElement)) return;
          input.addEventListener("change", () => {
            if (!input.checked) return;
            slide.querySelectorAll("[data-watermark-corner]").forEach((candidate) => {
              if (candidate instanceof HTMLInputElement && candidate !== input) {
                candidate.checked = false;
              }
            });
            placements[slide.dataset.assetId] = input.value;
            const overlay = slide.querySelector("[data-watermark-overlay]");
            if (overlay instanceof HTMLElement) overlay.dataset.position = input.value;
            globalPosition.value = input.value;
            updatePlacementPayload();
          });
        });
      });
      thumbnails.forEach((thumbnail) => {
        if (!(thumbnail instanceof HTMLButtonElement)) return;
        thumbnail.addEventListener("click", () => {
          showSlide(Number.parseInt(thumbnail.dataset.slideIndex || "0", 10));
        });
      });
      previous.addEventListener("click", () => showSlide(currentIndex - 1));
      next.addEventListener("click", () => showSlide(currentIndex + 1));
      composer.addEventListener("keydown", (event) => {
        if (!(event instanceof KeyboardEvent)) return;
        const target = event.target;
        if (target instanceof HTMLInputElement || target instanceof HTMLSelectElement) return;
        if (event.key === "ArrowLeft") {
          event.preventDefault();
          showSlide(currentIndex - 1);
        } else if (event.key === "ArrowRight") {
          event.preventDefault();
          showSlide(currentIndex + 1);
        }
      });
      assetSelect.addEventListener("change", () => {
        try {
          if (assetSelect.value) {
            window.localStorage.setItem(
              scopedStorageKey(X_WATERMARK_ASSET_STORAGE_KEY),
              assetSelect.value,
            );
          }
        } catch (_error) {
          // The selected watermark still works when private browsing blocks storage.
        }
        updateWatermarkPreview();
      });
      form.addEventListener("submit", updatePlacementPayload);
      updatePlacementPayload();
      showSlide(0);
      updateWatermarkPreview();
    });

  }

  function initializeBatchWatermarkTool() {
    const form = document.querySelector("[data-batch-watermark-form]");
    if (!(form instanceof HTMLFormElement)) return;
    const fileInput = form.querySelector("[data-batch-watermark-files]");
    const assetSelect = form.querySelector("[data-batch-watermark-asset]");
    const placementsField = form.querySelector("[data-batch-watermark-placements]");
    const archiveKindField = form.querySelector("[data-batch-watermark-archive-kind]");
    const review = form.querySelector("[data-batch-watermark-review]");
    const downloads = form.querySelector("[data-batch-watermark-downloads]");
    const composer = form.querySelector("[data-batch-watermark-composer]");
    const slidesRoot = form.querySelector("[data-batch-watermark-slides]");
    const filmstrip = form.querySelector("[data-batch-watermark-filmstrip]");
    const previous = form.querySelector("[data-batch-watermark-previous]");
    const next = form.querySelector("[data-batch-watermark-next]");
    const applyAll = form.querySelector("[data-batch-watermark-apply-all]");
    const step = form.querySelector("[data-batch-watermark-step]");
    const count = form.querySelector("[data-batch-watermark-count]");
    const ready = form.querySelector("[data-batch-watermark-ready]");
    const renderStatus = form.querySelector("[data-batch-watermark-render-status]");
    const downloadStatus = form.querySelector("[data-batch-watermark-status]");
    const downloadButtons = Array.from(form.querySelectorAll("[data-batch-watermark-download]"));
    if (
      !(fileInput instanceof HTMLInputElement)
      || !(assetSelect instanceof HTMLSelectElement)
      || !(placementsField instanceof HTMLInputElement)
      || !(archiveKindField instanceof HTMLInputElement)
      || !(review instanceof HTMLElement)
      || !(downloads instanceof HTMLElement)
      || !(composer instanceof HTMLElement)
      || !(slidesRoot instanceof HTMLElement)
      || !(filmstrip instanceof HTMLElement)
      || !(previous instanceof HTMLButtonElement)
      || !(next instanceof HTMLButtonElement)
      || !(applyAll instanceof HTMLButtonElement)
    ) return;

    const maxFiles = Number.parseInt(form.dataset.maxFiles || "300", 10);
    const relativeScale = 1_000_000;
    const watermarkWidth = Number.parseInt(composer.dataset.watermarkWidth || "264000", 10);
    const watermarkMargin = Number.parseInt(composer.dataset.watermarkMargin || "12000", 10);
    const supportedTypes = new Set(["image/jpeg", "image/png", "image/webp"]);
    const supportedExtensions = new Set(["jpg", "jpeg", "png", "webp"]);
    const trimmedWatermarks = new Map();
    let entries = [];
    let currentIndex = 0;
    let preparedWatermark = null;
    let watermarkRequest = 0;
    let busy = false;

    composer.style.setProperty(
      "--watermark-width",
      `${(watermarkWidth / relativeScale) * 100}%`,
    );

    try {
      const savedAssetId = window.localStorage.getItem(
        scopedStorageKey(X_WATERMARK_ASSET_STORAGE_KEY),
      );
      if (savedAssetId && Array.from(assetSelect.options).some(
        (option) => option.value === savedAssetId,
      )) {
        assetSelect.value = savedAssetId;
      } else if (!assetSelect.value && assetSelect.options.length > 1) {
        assetSelect.selectedIndex = 1;
      }
    } catch (_error) {
      if (!assetSelect.value && assetSelect.options.length > 1) assetSelect.selectedIndex = 1;
    }

    const setDownloadStatus = (message, tone = "muted") => {
      if (!(downloadStatus instanceof HTMLElement)) return;
      downloadStatus.textContent = message;
      downloadStatus.classList.remove("muted", "good", "danger");
      downloadStatus.classList.add(tone);
    };

    const updatePlacementPayload = () => {
      placementsField.value = JSON.stringify(entries.map((entry, index) => ({
        index,
        position: entry.position,
      })));
      if (ready instanceof HTMLElement) {
        ready.textContent = `${entries.length.toLocaleString()} placements ready`;
      }
    };

    const setBusy = (value) => {
      busy = value;
      form.setAttribute("aria-busy", String(value));
      applyAll.disabled = value;
      form.querySelectorAll("[data-batch-watermark-corner]").forEach((input) => {
        if (input instanceof HTMLInputElement) input.disabled = value;
      });
      downloadButtons.forEach((button) => {
        if (button instanceof HTMLButtonElement) button.disabled = value;
      });
      if (entries.length) showSlide(currentIndex);
    };

    const showSlide = (requestedIndex) => {
      if (!entries.length) return;
      currentIndex = Math.max(0, Math.min(entries.length - 1, requestedIndex));
      entries.forEach((entry, index) => {
        entry.slide.hidden = index !== currentIndex;
        entry.slide.setAttribute("aria-hidden", index === currentIndex ? "false" : "true");
        if (index === currentIndex) entry.thumbnail.setAttribute("aria-current", "true");
        else entry.thumbnail.removeAttribute("aria-current");
      });
      previous.disabled = busy || currentIndex === 0;
      next.disabled = busy || currentIndex === entries.length - 1;
      if (step instanceof HTMLElement) {
        step.textContent = `Image ${currentIndex + 1} of ${entries.length}`;
      }
      entries[currentIndex].thumbnail.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "center" });
    };

    const trimTransparentCanvas = async (url) => {
      if (trimmedWatermarks.has(url)) return trimmedWatermarks.get(url);
      const pending = (async () => {
        const image = new Image();
        image.src = url;
        await image.decode();
        if (!image.naturalWidth || !image.naturalHeight) throw new Error("empty watermark");
        const canvas = document.createElement("canvas");
        canvas.width = image.naturalWidth;
        canvas.height = image.naturalHeight;
        const context = canvas.getContext("2d", { willReadFrequently: true });
        if (!context) throw new Error("watermark preview is unavailable");
        context.drawImage(image, 0, 0);
        const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data;
        let left = canvas.width;
        let right = -1;
        let top = canvas.height;
        let bottom = -1;
        for (let y = 0; y < canvas.height; y += 1) {
          for (let x = 0; x < canvas.width; x += 1) {
            if (pixels[(y * canvas.width + x) * 4 + 3] === 0) continue;
            left = Math.min(left, x);
            right = Math.max(right, x);
            top = Math.min(top, y);
            bottom = Math.max(bottom, y);
          }
        }
        if (right < left || bottom < top) throw new Error("watermark has no visible pixels");
        const cropped = document.createElement("canvas");
        cropped.width = right - left + 1;
        cropped.height = bottom - top + 1;
        const croppedContext = cropped.getContext("2d");
        if (!croppedContext) throw new Error("watermark preview is unavailable");
        croppedContext.drawImage(
          canvas,
          left,
          top,
          cropped.width,
          cropped.height,
          0,
          0,
          cropped.width,
          cropped.height,
        );
        return Object.freeze({ canvas: cropped, width: cropped.width, height: cropped.height });
      })();
      trimmedWatermarks.set(url, pending);
      return pending;
    };

    const paintWatermarkOverlay = (entry) => {
      const { image, overlay, slide } = entry;
      if (!(overlay instanceof HTMLCanvasElement)) return;
      if (!preparedWatermark || !image.naturalWidth || !image.naturalHeight) {
        overlay.hidden = true;
        return;
      }
      const imageWidth = image.naturalWidth;
      const imageHeight = image.naturalHeight;
      const margin = Math.floor(Math.min(imageWidth, imageHeight) * watermarkMargin / relativeScale);
      const availableWidth = imageWidth - 2 * margin;
      const availableHeight = imageHeight - 2 * margin;
      let targetWidth = Math.max(1, Math.floor(imageWidth * watermarkWidth / relativeScale));
      targetWidth = Math.min(targetWidth, availableWidth);
      let targetHeight = Math.max(
        1,
        Math.floor(preparedWatermark.height * targetWidth / preparedWatermark.width),
      );
      if (targetHeight > availableHeight) {
        targetHeight = availableHeight;
        targetWidth = Math.max(
          1,
          Math.floor(preparedWatermark.width * targetHeight / preparedWatermark.height),
        );
      }
      if (targetWidth <= 0 || targetHeight <= 0) {
        overlay.hidden = true;
        return;
      }
      slide.style.setProperty("--watermark-inset-x", `${(margin / imageWidth) * 100}%`);
      slide.style.setProperty("--watermark-inset-y", `${(margin / imageHeight) * 100}%`);
      overlay.width = targetWidth;
      overlay.height = targetHeight;
      overlay.style.width = `${(targetWidth / imageWidth) * 100}%`;
      overlay.style.height = `${(targetHeight / imageHeight) * 100}%`;
      overlay.dataset.position = entry.position;
      const context = overlay.getContext("2d");
      if (!context) return;
      context.clearRect(0, 0, targetWidth, targetHeight);
      context.drawImage(preparedWatermark.canvas, 0, 0, targetWidth, targetHeight);
      overlay.hidden = false;
    };

    const updateWatermarkPreview = async () => {
      const request = ++watermarkRequest;
      const option = assetSelect.selectedOptions[0];
      const previewUrl = option?.dataset.watermarkPreviewUrl || "";
      if (!previewUrl) {
        preparedWatermark = null;
        entries.forEach((entry) => { entry.overlay.hidden = true; });
        if (renderStatus instanceof HTMLElement) {
          renderStatus.textContent = "Choose a saved watermark to see the final placement.";
        }
        return;
      }
      if (renderStatus instanceof HTMLElement) renderStatus.textContent = "Loading watermark preview…";
      try {
        const prepared = await trimTransparentCanvas(previewUrl);
        if (request !== watermarkRequest) return;
        preparedWatermark = prepared;
        entries.forEach(paintWatermarkOverlay);
        if (renderStatus instanceof HTMLElement) {
          renderStatus.textContent = "Preview ready · the ZIP uses the same size, inset, and corner.";
        }
      } catch (_error) {
        if (request !== watermarkRequest) return;
        preparedWatermark = null;
        entries.forEach((entry) => { entry.overlay.hidden = true; });
        if (renderStatus instanceof HTMLElement) {
          renderStatus.textContent = "The watermark preview could not load. Reload before exporting.";
        }
      }
    };

    const cornerLabel = (entry, value, shortLabel, label) => {
      const wrapper = document.createElement("label");
      const input = document.createElement("input");
      input.type = "radio";
      input.name = `batch-watermark-position-${entry.index}`;
      input.value = value;
      input.dataset.batchWatermarkCorner = "";
      input.checked = value === entry.position;
      input.addEventListener("change", () => {
        if (!input.checked) return;
        entry.position = value;
        entry.overlay.dataset.position = value;
        updatePlacementPayload();
      });
      const icon = document.createElement("span");
      icon.textContent = shortLabel;
      wrapper.append(input, icon, document.createTextNode(label));
      return wrapper;
    };

    const buildEntry = (file, index) => {
      const objectUrl = URL.createObjectURL(file);
      const slide = document.createElement("article");
      slide.className = "x-watermark-slide batch-watermark-slide";
      slide.dataset.batchWatermarkSlide = "";
      slide.hidden = index !== 0;

      const figure = document.createElement("figure");
      figure.className = "x-watermark-figure";
      const stage = document.createElement("div");
      stage.className = "x-watermark-stage";
      const canvas = document.createElement("div");
      canvas.className = "x-watermark-canvas";
      const image = document.createElement("img");
      image.className = "x-watermark-source";
      image.src = objectUrl;
      image.alt = `Watermark preview for ${file.name}`;
      const overlay = document.createElement("canvas");
      overlay.className = "x-watermark-overlay";
      overlay.dataset.position = "bottom_right";
      overlay.dataset.batchWatermarkOverlay = "";
      overlay.hidden = true;
      canvas.append(image, overlay);
      stage.append(canvas);
      const caption = document.createElement("figcaption");
      caption.textContent = file.name;
      figure.append(stage, caption);

      const fieldset = document.createElement("fieldset");
      fieldset.className = "watermark-corner-picker batch-watermark-corners";
      const legend = document.createElement("legend");
      legend.textContent = `Watermark corner for image ${index + 1}`;
      const options = document.createElement("div");
      options.className = "watermark-corner-options";
      const entry = {
        index,
        file,
        objectUrl,
        slide,
        image,
        overlay,
        thumbnail: null,
        position: "bottom_right",
      };
      options.append(
        cornerLabel(entry, "top_left", "↖", "Top left"),
        cornerLabel(entry, "top_right", "↗", "Top right"),
        cornerLabel(entry, "bottom_left", "↙", "Bottom left"),
        cornerLabel(entry, "bottom_right", "↘", "Bottom right"),
      );
      fieldset.append(legend, options);
      slide.append(figure, fieldset);

      const thumbnail = document.createElement("button");
      thumbnail.className = "x-watermark-thumbnail";
      thumbnail.type = "button";
      thumbnail.setAttribute("aria-label", `Show image ${index + 1}: ${file.name}`);
      const thumbnailImage = document.createElement("img");
      thumbnailImage.src = objectUrl;
      thumbnailImage.alt = "";
      const thumbnailNumber = document.createElement("span");
      thumbnailNumber.textContent = String(index + 1);
      thumbnail.append(thumbnailImage, thumbnailNumber);
      thumbnail.addEventListener("click", () => showSlide(index));
      entry.thumbnail = thumbnail;
      image.addEventListener("load", () => {
        caption.textContent = `${file.name} · ${image.naturalWidth.toLocaleString()}×${image.naturalHeight.toLocaleString()}`;
        paintWatermarkOverlay(entry);
      });
      return entry;
    };

    const resetEntries = () => {
      entries.forEach((entry) => URL.revokeObjectURL(entry.objectUrl));
      entries = [];
      currentIndex = 0;
      slidesRoot.replaceChildren();
      filmstrip.replaceChildren();
    };

    const loadFiles = () => {
      resetEntries();
      const files = Array.from(fileInput.files || []);
      const invalid = files.find((file) => {
        const extension = file.name.includes(".") ? file.name.split(".").pop().toLowerCase() : "";
        return !supportedTypes.has(file.type) && !supportedExtensions.has(extension);
      });
      if (invalid) {
        fileInput.value = "";
        if (count instanceof HTMLElement) count.textContent = "0 images";
        review.hidden = true;
        downloads.hidden = true;
        updatePlacementPayload();
        setDownloadStatus(`${invalid.name} is not a JPEG, PNG, or WebP image.`, "danger");
        return;
      }
      if (files.length > maxFiles) {
        fileInput.value = "";
        if (count instanceof HTMLElement) count.textContent = "0 images";
        review.hidden = true;
        downloads.hidden = true;
        updatePlacementPayload();
        setDownloadStatus(`Choose no more than ${maxFiles.toLocaleString()} images at once.`, "danger");
        return;
      }
      entries = files.map(buildEntry);
      entries.forEach((entry) => {
        slidesRoot.append(entry.slide);
        filmstrip.append(entry.thumbnail);
      });
      if (count instanceof HTMLElement) {
        count.textContent = `${entries.length.toLocaleString()} ${entries.length === 1 ? "image" : "images"}`;
      }
      review.hidden = entries.length === 0;
      downloads.hidden = entries.length === 0;
      if (!entries.length) {
        updatePlacementPayload();
        setDownloadStatus("Select images to begin.");
        return;
      }
      updatePlacementPayload();
      showSlide(0);
      updateWatermarkPreview();
      setDownloadStatus("Review the placements, then choose a download.");
    };

    const downloadBatch = (archiveKind) => {
      if (busy || !entries.length) return;
      if (archiveKind !== "originals" && !assetSelect.value) {
        assetSelect.focus();
        setDownloadStatus("Choose a saved watermark before exporting watermarked copies.", "danger");
        return;
      }
      archiveKindField.value = archiveKind;
      updatePlacementPayload();
      const csrfField = form.querySelector('input[name="csrf_token"]');
      if (!(csrfField instanceof HTMLInputElement)) return;
      setBusy(true);
      setDownloadStatus(
        `Starting a streamed ZIP for ${entries.length.toLocaleString()} images…`,
      );
      form.requestSubmit();
      window.setTimeout(() => {
        setBusy(false);
        showSlide(currentIndex);
        setDownloadStatus("Download started. Progress is shown by your browser.", "good");
      }, 1500);
    };

    fileInput.addEventListener("change", loadFiles);
    assetSelect.addEventListener("change", () => {
      try {
        if (assetSelect.value) {
          window.localStorage.setItem(
            scopedStorageKey(X_WATERMARK_ASSET_STORAGE_KEY),
            assetSelect.value,
          );
        }
      } catch (_error) {
        // The selected watermark still works when private browsing blocks storage.
      }
      updateWatermarkPreview();
    });
    previous.addEventListener("click", () => showSlide(currentIndex - 1));
    next.addEventListener("click", () => showSlide(currentIndex + 1));
    applyAll.addEventListener("click", () => {
      if (!entries.length) return;
      const position = entries[currentIndex].position;
      entries.forEach((entry) => {
        entry.position = position;
        entry.overlay.dataset.position = position;
        entry.slide.querySelectorAll("[data-batch-watermark-corner]").forEach((input) => {
          if (input instanceof HTMLInputElement) input.checked = input.value === position;
        });
      });
      updatePlacementPayload();
      if (renderStatus instanceof HTMLElement) {
        renderStatus.textContent = `Applied ${position.replace("_", " ")} to every image.`;
      }
    });
    composer.addEventListener("keydown", (event) => {
      if (!(event instanceof KeyboardEvent)) return;
      if (event.target instanceof HTMLInputElement || event.target instanceof HTMLSelectElement) return;
      if (event.key === "ArrowLeft") {
        event.preventDefault();
        showSlide(currentIndex - 1);
      } else if (event.key === "ArrowRight") {
        event.preventDefault();
        showSlide(currentIndex + 1);
      }
    });
    downloadButtons.forEach((button) => {
      if (!(button instanceof HTMLButtonElement)) return;
      button.addEventListener("click", () => downloadBatch(button.dataset.batchWatermarkDownload));
    });
    window.addEventListener("beforeunload", resetEntries, { once: true });
  }

  function initializeXPublishingControls() {
    document.querySelectorAll("[data-local-datetime]").forEach((node) => {
      if (!(node instanceof HTMLTimeElement)) return;
      const value = node.dateTime || node.textContent || "";
      const parsed = new Date(value);
      if (!Number.isNaN(parsed.valueOf())) {
        node.textContent = parsed.toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
      }
    });

    document.querySelectorAll('form[action$="delivery:prepare-x"]').forEach((form) => {
      if (!(form instanceof HTMLFormElement)) return;
      const caption = form.querySelector("[data-x-caption]");
      const count = form.querySelector("[data-x-caption-count]");
      const schedule = form.querySelector("[data-x-scheduled-local]");
      const timezone = form.querySelector("[data-x-timezone]");
      const timezoneLabel = form.querySelector("[data-x-timezone-label]");
      const submit = form.querySelector("[data-x-submit-label]");
      const browserTimezone = Intl.DateTimeFormat().resolvedOptions().timeZone || "Europe/Sofia";
      if (timezone instanceof HTMLInputElement) timezone.value = browserTimezone;
      if (timezoneLabel) timezoneLabel.textContent = browserTimezone;

      const updateCaptionCount = () => {
        if (!(caption instanceof HTMLTextAreaElement) || !count) return;
        const byteLength = new TextEncoder().encode(caption.value).length;
        count.textContent = `${byteLength.toLocaleString()} / 280 UTF-8 bytes`;
        caption.setCustomValidity(
          byteLength > 280 ? "Keep the X caption within 280 UTF-8 bytes." : "",
        );
      };
      if (caption instanceof HTMLTextAreaElement) {
        caption.addEventListener("input", updateCaptionCount);
        updateCaptionCount();
      }

      if (schedule instanceof HTMLInputElement && submit instanceof HTMLButtonElement) {
        const minimum = new Date(Math.ceil((Date.now() + 60_000) / 60_000) * 60_000);
        const localMinimum = new Date(
          minimum.getTime() - minimum.getTimezoneOffset() * 60_000,
        );
        const maximum = new Date(Date.now() + 366 * 24 * 60 * 60_000);
        const localMaximum = new Date(
          maximum.getTime() - maximum.getTimezoneOffset() * 60_000,
        );
        schedule.min = localMinimum.toISOString().slice(0, 16);
        schedule.max = localMaximum.toISOString().slice(0, 16);
        const immediateLabel = submit.textContent.trim();
        const updateSchedule = () => {
          submit.textContent = schedule.value ? "Approve and schedule X post" : immediateLabel;
        };
        schedule.addEventListener("input", updateSchedule);
        updateSchedule();
      }
    });
  }

  initializeModelFamilyPicker();
  const experimentFormPresent = Boolean(document.querySelector("[data-experiment-form]"));
  resetQueuedExperimentDraftIdentity();
  const reusedImageSettings = consumePendingImageProfile();
  if (!reusedImageSettings && !experimentFormPresent) restoreAutomationDraft();
  initializeSamePageScrollPreservation();
  initializeLoraPicker();
  initializePromptVariables();
  initializeAutomationBuilder();
  initializePromptWildcardPickers();
  initializeWorkflowRefinement();
  document.querySelectorAll("[data-face-steps-field]").forEach((label) => {
    const field = label.querySelector("input");
    const workflow = field?.form?.elements.namedItem("workflow_id");
    if (!field || !(workflow instanceof HTMLSelectElement)) return;
    const sync = () => {
      field.disabled = workflow.selectedOptions[0]?.dataset.detailerSteps !== "true";
      label.hidden = field.disabled;
    };
    workflow.addEventListener("change", sync);
    field.form.addEventListener("gen-automation:profile-changed", sync);
    sync();
  });
  initializeControlledDuoBuilders();
  initializeImageSettingsSummary();
  initializeAutomationPresets();
  if (!experimentFormPresent) initializeAutomationDraft();
  initializeReleaseLibrary();
  initializeAssetSorting();
  initializeWildcardLibraryTools();
  initializeBulkReview();
  initializeReviewActions();
  initializeReviewCompletionInspectionFlush();
  initializeGenerationDetails();
  initializeLiveGeneratedAssets();
  clearAutomationDraftAfterQueue();
  initializeGenerationProgress();
  initializeDeliveryReauthentication();
  initializeDeliveryProgress();
  initializeWatermarkComposers();
  initializeBatchWatermarkTool();
  initializeXPublishingControls();
  initializeExperimentLab();
  initializeExperimentLabWorkspace();
  initializeExperimentWarmSession();
  initializeExperimentResults();
  initializeReviewBootstrap();
})();
