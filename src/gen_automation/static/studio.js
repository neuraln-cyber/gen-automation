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
  const refresh = () => {
    specs.querySelector("[data-studio-model]").textContent =
      control("checkpoint_id").selectedOptions[0]?.textContent.trim() || "Select checkpoint";
    specs.querySelector("[data-studio-dimensions]").textContent =
      `${control("width").value} × ${control("height").value} base · ${control("steps").value} steps`;
    specs.querySelector("[data-studio-sampler]").textContent =
      [control("sampler").value, control("scheduler")?.value].filter(Boolean).join(" · ");
    specs.hidden = false;
    if (!links) return;
    const rows = batches();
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
      const label = `${i + 1}. ${field(row, "name").value || "Untitled"} · ${field(row, "image_count").value || 0}`;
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
