(() => {
  "use strict";
  const formatter = new Intl.DateTimeFormat(undefined, {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
  });
  document.querySelectorAll("time[data-studio-time]").forEach((time) => {
    const date = new Date(time.dateTime);
    if (!Number.isNaN(date.valueOf())) {
      time.textContent = formatter.format(date);
      time.title = date.toLocaleString();
    }
  });

  const specs = document.querySelector("[data-studio-specs]");
  const form = specs?.closest("form");
  if (!form) return;
  const control = (name) => form.elements.namedItem(name);
  const links = form.querySelector("[data-batch-links]");
  const batches = () => Array.from(form.querySelectorAll("[data-batch-row]"));
  const field = (row, key) => row.querySelector(`[data-batch-field="${key}"]`);
  const bulk = form.querySelector("[data-batch-bulk]");
  const undo = bulk?.querySelector("[data-undo-batches]");
  const feedback = bulk?.querySelector("[data-bulk-feedback]");
  let changes = [];
  const updateBulk = (size) => {
    if (!bulk) return;
    bulk.hidden = size < 2;
    if (changes.some(({input, next}) => !form.contains(input) || input.value !== next)) {
      changes = [];
      undo.hidden = true;
      feedback.textContent = "";
    }
  };
  if (bulk) {
    const count = bulk.querySelector("[data-bulk-count]");
    const orientation = bulk.querySelector("[data-bulk-orientation]");
    const apply = bulk.querySelector("[data-apply-batches]");
    const recalculate = () => form.dispatchEvent(new CustomEvent("gen-automation:refresh-batch-plan"));
    count.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        apply.click();
      }
    });
    apply.addEventListener("click", () => {
      const value = count.value.trim();
      const rows = batches();
      if (value && (!/^[0-9]+$/.test(value) || Number(value) < 1 ||
          Number(value) > Number(field(rows[0], "image_count").max))) {
        feedback.textContent = "Enter a whole number within the batch size range.";
        return;
      }
      const edits = [];
      const stage = (input, next) => {
        if (next && input.value !== next) edits.push({input, previous: input.value, next});
      };
      for (const row of rows) {
        stage(field(row, "image_count"), value && String(Number(value)));
        stage(field(row, "orientation"), orientation.value);
      }
      if (!edits.length) {
        feedback.textContent = "No changes. Enter a new count or choose an orientation.";
        return;
      }
      changes = edits;
      for (const {input, next} of changes) input.value = next;
      count.value = "";
      orientation.value = "";
      undo.hidden = false;
      feedback.textContent = `Applied to ${rows.length} batches. Prompts and seeds unchanged.`;
      recalculate();
    });
    undo.addEventListener("click", () => {
      updateBulk(batches().length);
      if (!changes.length) return;
      for (const {input, previous} of changes) input.value = previous;
      changes = [];
      undo.hidden = true;
      feedback.textContent = "Previous batch settings restored.";
      recalculate();
    });
  }
  const refreshSpecs = () => {
    specs.querySelector("[data-studio-model]").textContent =
      control("checkpoint_id").selectedOptions[0]?.textContent.trim() || "Select checkpoint";
    specs.querySelector("[data-studio-dimensions]").textContent =
      `${control("width").value} × ${control("height").value} base · ${control("steps").value} steps`;
    specs.querySelector("[data-studio-sampler]").textContent =
      [control("sampler").value, control("scheduler")?.value].filter(Boolean).join(" · ");
    specs.hidden = false;
  };
  const refresh = (event) => {
    if (!event?.detail?.editingBatch) refreshSpecs();
    const rows = event?.detail?.plan || batches();
    updateBulk(rows.length);
    if (!links) return;
    links.hidden = rows.length < 2;
    while (links.childElementCount > rows.length) links.lastElementChild.remove();
    rows.forEach((row, i) => {
      let button = links.children[i];
      if (!button) {
        button = document.createElement("button");
        button.type = "button";
        button.addEventListener("click", () => {
          const target = batches()[i];
          target.querySelector('[data-batch-action="collapse"][aria-expanded="false"]')?.click();
          target.scrollIntoView({block: "start"});
          field(target, "prompt").focus({preventScroll: true});
        });
        links.append(button);
      }
      const name = row.name ?? field(row, "name").value;
      const count = row.image_count ?? field(row, "image_count").value;
      const label = `${i + 1}. ${name || "Untitled"} · ${count || 0}`;
      if (button.textContent !== label) {
        button.textContent = label;
        button.title = label;
      }
    });
  };
  form.addEventListener("gen-automation:builder-updated", refresh);
  form.addEventListener("change", refresh);
  form.querySelector("[data-swap-size]")?.addEventListener("click", () => {
    const width = control("width");
    const height = control("height");
    [width.value, height.value] = [height.value, width.value];
    for (const input of [width, height]) {
      input.dispatchEvent(new Event("input", {bubbles: true}));
      input.dispatchEvent(new Event("change", {bubbles: true}));
    }
  });
  document.querySelector('.automation-jump-nav a[href="#image-settings"]')?.addEventListener("click", () => {
    document.getElementById("image-settings").open = true;
  });
  form.addEventListener("invalid", (event) => {
    let details = event.target.closest("details");
    while (details) {
      details.open = true;
      details = details.parentElement.closest("details");
    }
  }, true);
  refresh();
})();
