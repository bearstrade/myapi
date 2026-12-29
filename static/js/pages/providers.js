/* ============================================================
   myapi UI — Providers page: search/sort toolbar +
   provider cards (name, base_url, models chips, allowed
   checkboxes, enabled chip, archived chip, stored-secret mask,
   latency from the last Test) + full CRUD: Add/Edit modal
   (name ro on edit, base URL, models lines, enabled switch,
   write-only Secret field — blank keeps, "clear" removes),
   Archive/Restore and archived-only Delete with a usage_facts
   All data via window.API; re-render after actions (no F5).
   ============================================================ */

window.PAGES = window.PAGES || {};
window.NODES = window.NODES || {};

(function () {
  "use strict";

  const UI = window.UI;

  let renderToken = 0; /* stale-render guard: only the latest render writes DOM */

  function $(selector) {
    return document.querySelector(selector);
  }

  /* Toolbar state: search string + sort key; persists for the
     session (a transient filter, not a Settings UI option) */
  const state = { search: "", sort: "name" };

  /* Latency cache shared with the Dashboard Nodes widget: the
     last Test answer per provider id {reachable, latency_ms} */
  window.NODES.latency = window.NODES.latency || {};

  const SORTS = ["name", "status", "latency"];

  /* --- sorting / filtering ---------------------------------------- */

  function statusRank(p) {
    if (p.archived) return 2;
    return p.enabled ? 0 : 1;
  }

  function latencyRank(p) {
    const mark = window.NODES.latency[p.id];
    if (mark && mark.reachable) return mark.latency_ms;
    if (mark && !mark.reachable) return 9999998;
    return 9999999; /* never tested last */
  }

  function sortItems(items) {
    const list = items.slice();
    if (state.sort === "name") {
      list.sort((a, b) => a.name.localeCompare(b.name));
    } else if (state.sort === "status") {
      list.sort((a, b) => statusRank(a) - statusRank(b) ||
        a.name.localeCompare(b.name));
    } else if (state.sort === "latency") {
      list.sort((a, b) => latencyRank(a) - latencyRank(b) ||
        a.name.localeCompare(b.name));
    }
    return list;
  }

  function filterItems(items) {
    const q = state.search.trim().toLowerCase();
    if (!q) return items;
    return items.filter((p) =>
      p.name.toLowerCase().indexOf(q) !== -1 ||
      (p.base_url || "").toLowerCase().indexOf(q) !== -1);
  }

  /* --- bits ------------------------------------------------------------ */

  function emptyHtml() {
    return '<div class="empty"><i class="ico ico-providers" aria-hidden="true"></i>' +
      '<div class="empty-title">' + window.t("providers.empty-title") + "</div>" +
      '<p class="empty-text">' + window.t("providers.empty-text") + "</p></div>";
  }

  function noResultsHtml() {
    return '<div class="empty"><i class="ico ico-providers" aria-hidden="true"></i>' +
      '<div class="empty-title">' + UI.esc(state.search) + "</div>" +
      '<p class="empty-text">' + window.t("providers.no-results") + "</p></div>";
  }

  function latencyBadge(p) {
    const mark = window.NODES.latency[p.id];
    if (!mark) {
      return '<span class="p-latency none">' +
        window.t("providers.latency.none") + "</span>";
    }
    return mark.reachable
      ? '<span class="p-latency ok">' + window.t("providers.test.ok",
          { ms: UI.fmtInt(mark.latency_ms) }) + "</span>"
      : '<span class="p-latency down">' +
          window.t("providers.test.unreachable") + "</span>";
  }

  /* Avatar in the card head: a stored image 40×40 object-fit:cover,
     or the name-initial fallback on the inset background —
     every head stays aligned. */
  function avatarHtml(name, src, extraClass) {
    if (src) {
      return '<img class="p-avatar' + (extraClass || "") +
        '" src="' + UI.esc(src) + '" alt="">';
    }
    const initial = (String(name || "?").trim()[0] || "?").toUpperCase();
    return '<span class="p-avatar p-avatar-fallback' + (extraClass || "") +
      '" aria-hidden="true">' + UI.esc(initial) + "</span>";
  }

  function cardHtml(p) {
    const enabledChip = p.archived
      ? '<span class="chip chip-archived">' + window.t("providers.badge.archived") + "</span>"
      : p.enabled
      ? '<span class="chip chip-up"><span class="dot"></span>' + window.t("common.enabled") + "</span>"
      : '<span class="chip chip-disabled">' + window.t("common.disabled") + "</span>";
    const kindBadge = (p.secret_display || p.secret_set)
      ? '<span class="chip"><span class="dot"></span>' + window.t("providers.badge.external") + "</span>"
      : '<span class="chip"><span class="dot"></span>' + window.t("providers.badge.local") + "</span>";
    /* free cards carry the green FREE chip with the
       1000/day hint (title tooltip — no extra chrome on the card) */
    const freeBadge = p.free_filter
      ? '<span class="chip chip-active" title="' +
          UI.esc(window.t("providers.free.tip")) + '">FREE</span>'
      : "";
    const allowedSet = new Set(p.allowed_models || []);
    const newSet = new Set((p.new_models || []));
    const models = p.models.length
      ? p.models.map((m) =>
        '<label class="model-check' + (newSet.has(m) ? " is-new" : "") + '">' +
        '<input type="checkbox" data-allow="' + UI.esc(p.id) + '" data-model="' + UI.esc(m) + '"' +
        (allowedSet.has(m) ? " checked" : "") + ">" +
        "<span>" + UI.esc(m) + "</span>" +
        (newSet.has(m) ? '<em class="model-new">' + window.t("providers.models.new-badge") + "</em>" : "") +
        "</label>").join("")
      : '<span class="none">' + window.t("providers.no-models") + "</span>";
    /* Contract: secret_display is the masked tail; blank = no
       secret stored (local endpoint). Never a value. */
    const secret = p.secret_display
      ? '<span class="mask">' + UI.esc(p.secret_display) + "</span>" +
        '<span class="p-secret-note">' + window.t("providers.secret-stored") + "</span>"
      : "<span>" + window.t("providers.no-secret") + "</span>";
    /* archived providers keep Test/Edit/Sync; Delete shows for
       archived only (the gate lives server-side too) */
    const archiveButtons = p.archived
      ? '<button class="btn btn-sm btn-secondary" data-restore="' + UI.esc(p.id) + '" type="button">' + window.t("providers.restore") + "</button>" +
        '<button class="btn btn-sm btn-danger" data-delete="' + UI.esc(p.id) + '" type="button">' + window.t("providers.delete") + "</button>"
      : '<button class="btn btn-sm btn-secondary" data-archive="' + UI.esc(p.id) + '" type="button">' + window.t("providers.archive") + "</button>";
    return (
      '<div class="card provider-card' + (p.archived ? " is-archived" : "") + '">' +
      '<div class="head">' + avatarHtml(p.name, p.avatar) +
      '<span class="p-name">' + UI.esc(p.name) + "</span>" +
      enabledChip + kindBadge + freeBadge +
      archiveButtons +
      '<span class="test-badge" id="test-badge-' + UI.esc(p.id) + '"></span></div>' +
      '<div class="p-url">' + UI.esc(p.base_url) + "</div>" +
      '<div class="p-models">' + models + "</div>" +
      '<div class="p-models-meta"><span data-counter="' + UI.esc(p.id) + '">' +
      window.t("providers.models.allowed-count",
        { allowed: (p.allowed_models || []).length, total: p.models.length }) +
      '</span><span class="dim">' + window.t("providers.models.hint") + "</span></div>" +
      '<div class="p-secret"><i class="ico ico-keys ico-sm" aria-hidden="true"></i>' +
      secret + "</div>" +
      '<div class="foot"><span>' + latencyBadge(p) +
      '</span><div class="btns">' +
      '<button class="btn btn-sm btn-secondary" data-test="' + UI.esc(p.id) + '" type="button">' + window.t("providers.test") + "</button>" +
      '<button class="btn btn-sm btn-secondary" data-sync="' + UI.esc(p.id) + '" type="button">' + window.t("providers.sync") + "</button>" +
      '<button class="btn btn-sm btn-secondary" data-edit="' + UI.esc(p.id) + '" type="button">' + window.t("providers.edit") + "</button>" +
      "</div></div></div>"
    );
  }

  function toolbarHtml(count) {
    return (
      '<div class="p-toolbar">' +
      '<div class="p-search"><input class="input" id="p-search" type="search" placeholder="' +
      UI.esc(window.t("providers.search-ph")) + '" aria-label="' +
      UI.esc(window.t("providers.search-label")) + '" value="' +
      UI.esc(state.search) + '"></div>' +
      '<span class="p-count">' + window.t("providers.found", { n: count }) + "</span>" +
      '<span class="p-sort" id="p-sort-slot" aria-label="' +
      UI.esc(window.t("providers.sort-label")) + '"></span></div>'
    );
  }

  async function renderProviders() {
    const token = ++renderToken;
    const box = document.getElementById("providers-content");
    box.innerHTML = "";
    box.appendChild(UI.skeleton(4));

    let items;
    try {
      const data = await window.API.api("/v1/providers");
      items = data.items;
    } catch (e) {
      if (token !== renderToken) return;
      box.innerHTML = '<div class="empty"><div class="empty-title">' +
        window.t("providers.fail-title") + "</div>" +
        '<p class="empty-text">' + window.t("providers.fail-text") + "</p></div>";
      return;
    }

    if (token !== renderToken) return; /* a newer render owns the DOM now */
    if (!items.length) {
      box.innerHTML = emptyHtml();
      return;
    }
    renderList(box, items);
  }

  function renderList(box, items) {
    const visible = sortItems(filterItems(items));
    box.innerHTML = toolbarHtml(visible.length) +
      (visible.length
        ? '<div class="provider-grid">' + visible.map(cardHtml).join("") + "</div>"
        : noResultsHtml());
    bindToolbar(box, items);
    bindCards(box, items);
  }

  function bindToolbar(box, items) {
    const input = box.querySelector("#p-search");
    if (input) {
      input.addEventListener("input", () => {
        state.search = input.value;
        renderList(box, items);
        const fresh = box.querySelector("#p-search");
        if (fresh) {
          fresh.focus();
          fresh.setSelectionRange(fresh.value.length, fresh.value.length);
        }
      });
    }
    const slot = box.querySelector("#p-sort-slot");
    if (slot) {
      slot.appendChild(UI.dropdown({
        items: SORTS.map((key) => ({
          value: key, label: window.t("providers.sort." + key),
        })),
        value: state.sort,
        onChange: (v) => {
          state.sort = v;
          renderList(box, items);
        },
      }));
    }
  }

  function bindCards(box, items) {
    box.querySelectorAll("[data-edit]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const provider = items.find((p) => p.id === btn.dataset.edit);
        if (provider) openProviderModal(provider);
      })
    );

    box.querySelectorAll("[data-archive]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const provider = items.find((p) => p.id === btn.dataset.archive);
        if (!provider) return;
        UI.confirm({
          title: window.t("providers.archive.title"),
          message: window.t("providers.archive.text", { name: provider.name }),
          confirmLabel: window.t("providers.archive"),
          onConfirm: async () => {
            try {
              await window.API.api("/v1/providers/" + provider.id + "/archive",
                { method: "POST" });
              UI.toast(window.t("providers.toast.archived",
                { name: provider.name }));
            } catch (e) { /* toast already shown by api() */ }
            renderProviders();
          },
        });
      })
    );

    box.querySelectorAll("[data-restore]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const provider = items.find((p) => p.id === btn.dataset.restore);
        if (!provider) return;
        UI.confirm({
          title: window.t("providers.restore.title"),
          message: window.t("providers.restore.text", { name: provider.name }),
          confirmLabel: window.t("providers.restore"),
          onConfirm: async () => {
            try {
              await window.API.api("/v1/providers/" + provider.id + "/restore",
                { method: "POST" });
              UI.toast(window.t("providers.toast.restored",
                { name: provider.name }));
            } catch (e) { /* toast already shown by api() */ }
            renderProviders();
          },
        });
      })
    );

    /* Delete renders for archived providers only; the confirm and
       the toast show usage_facts_left from the DELETE answer) */
    box.querySelectorAll("[data-delete]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const provider = items.find((p) => p.id === btn.dataset.delete);
        if (!provider) return;
        UI.confirm({
          title: window.t("providers.delete.title"),
          message: window.t("providers.delete.text",
            { name: provider.name, n: provider.usage_facts || 0 }),
          confirmLabel: window.t("providers.delete"),
          danger: true,
          onConfirm: async () => {
            try {
              const data = await window.API.api("/v1/providers/" + provider.id,
                { method: "DELETE" });
              UI.toast(window.t("providers.toast.deleted",
                { name: provider.name }) +
                (data && data.usage_facts_left !== undefined
                  ? " · " + window.t("providers.delete.facts",
                      { n: data.usage_facts_left })
                  : ""));
            } catch (e) { /* toast already shown by api() */ }
            renderProviders();
          },
        });
      })
    );

    /* Test button — reachable + latency badge, or
       unreachable; the answer never changes data. The mark also
       feeds the Nodes widget through window.NODES.latency */
    box.querySelectorAll("[data-test]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        const id = btn.dataset.test;
        const badge = box.querySelector("#test-badge-" + id);
        btn.disabled = true;
        if (badge) badge.textContent = window.t("providers.test.running");
        try {
          const data = await window.API.api(
            "/v1/providers/" + id + "/test", { method: "POST" });
          window.NODES.latency[id] = {
            reachable: !!data.reachable,
            latency_ms: data.latency_ms || 0,
          };
          if (badge) {
            badge.textContent = data.reachable
              ? window.t("providers.test.ok", { ms: data.latency_ms })
              : window.t("providers.test.unreachable");
            badge.classList.toggle("badge-down", !data.reachable);
            badge.classList.toggle("badge-up", !!data.reachable);
          }
        } catch (e) {
          window.NODES.latency[id] = { reachable: false, latency_ms: 0 };
          if (badge) {
            badge.textContent = window.t("providers.test.unreachable");
            badge.classList.add("badge-down");
          }
        } finally {
          btn.disabled = false;
        }
      })
    );

    /* Sync models — spinner while running, toast with
       +added/−disappeared after; new models render with a "new" badge */
    box.querySelectorAll("[data-sync]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        const provider = items.find((p) => p.id === btn.dataset.sync);
        const label = btn.textContent;
        btn.disabled = true;
        btn.textContent = window.t("providers.sync.running");
        try {
          const data = await window.API.api(
            "/v1/providers/" + provider.id + "/sync-models",
            { method: "POST" });
          /* the free report leads with the free count and
             names models that stopped being free */
          let toast;
          if (data.free) {
            toast = window.t("providers.free.sync-done", {
              name: provider.name,
              fetched: data.fetched,
              total: data.fetched_total,
              added: data.added.length,
              gone: data.disappeared.length,
            });
            if (data.became_paid && data.became_paid.length) {
              toast += " · " + window.t("providers.free.became-paid", {
                models: data.became_paid.join(", "),
              });
            }
            UI.toast(toast, "ok");
          } else {
            toast = window.t("providers.sync.done", {
              name: provider.name,
              fetched: data.fetched,
              added: data.added.length,
              gone: data.disappeared.length,
            });
            UI.toast(toast,
              (data.added.length || data.disappeared.length) ? "ok" : "info");
          }
          const fresh = await window.API.api("/v1/providers");
          const target = fresh.items.find((p) => p.id === provider.id);
          if (target) target.new_models = data.added || [];
          items = fresh.items;
          renderList(box, items);
        } catch (e) {
          UI.toast(window.t("providers.sync.failed",
            { name: provider.name }), "danger");
          btn.disabled = false;
          btn.textContent = label;
        }
      })
    );

    /* allowed checkboxes — optimistic PATCH with revert */
    box.querySelectorAll("[data-allow]").forEach((input) =>
      input.addEventListener("change", async () => {
        const provider = items.find((p) => p.id === input.dataset.allow);
        if (!provider) return;
        const wasChecked = input.checked; // optimistic: keep the click
        const next = (provider.allowed_models || []).slice();
        const model = input.dataset.model;
        const at = next.indexOf(model);
        if (wasChecked && at === -1) next.push(model);
        if (!wasChecked && at !== -1) next.splice(at, 1);
        try {
          const data = await window.API.api("/v1/providers/" + provider.id,
            { method: "PATCH", body: { allowed_models: next } });
          provider.allowed_models = data.allowed_models;
          updateAllowedCounter(box, provider);
          UI.toast(window.t("providers.models.toast-saved"), "ok");
        } catch (e) {
          input.checked = !wasChecked; // revert
          UI.toast(window.t("providers.models.toast-failed"), "warn");
        }
      })
    );
  }

  /* keep the "X of Y allowed" counter in sync after a checkbox PATCH */
  function updateAllowedCounter(box, provider) {
    const el = box.querySelector(
      '[data-counter="' + UI.esc(provider.id) + '"]');
    if (el) el.textContent = window.t("providers.models.allowed-count", {
      allowed: (provider.allowed_models || []).length,
      total: provider.models.length,
    });
  }

  /* --- add/edit modal --------------------------------------------------- */

  /* the preset catalog — Custom FIRST and DEFAULT
     (product decision: «стандартное подключение по OpenAI API»),
     then the catalog in the order below. Each non-custom card carries a memo
     frame: exact docs + key links (target=_blank rel=noopener) and a
     one-line note — i18n'd; the URLs are live-checked against the
     provider docs. The preset only PRE-FILLS fields;
     name/URL stay editable, free_filter mirrors the
     choice. base_url values are pinned by tests on the backend
     (PRESETS/PRESET_ORDER in api/handlers/providers.py). */
  /* each non-custom preset carries its brand logo from
     static/avatars/presets (the ai-brand-logos seed, dark theme
     preferred) — a 24×24 mini avatar in the spoiler row. The paths
     mirror PRESETS[...]["avatar"] on the backend (openrouter_free
     deliberately shares the OpenRouter mark); a missing file just
     hides the img (onerror), the row falls back to text. */
  /* wide wordmark brands (viewBox wider than 2:1,
     measured per file: groq 2.7, fireworks 8.1, cerebras 2.3,
     sambanova.png 4.6) carry wide:true — the spoiler renders their
     icon 28×28 via data-wide. The LOCAL presets (ollama / lmstudio /
     vllm) sit right after Custom (the most frequent self-hosted
     endpoints) and need no API key: no keyUrl in the memo. */
  const PRESET_LIST = [
    { key: "custom", name: "", url: "", free: false,
      label: "providers.preset.custom", hint: "providers.preset.custom-hint" },
    { key: "ollama", name: "Ollama (local)",
      url: "http://127.0.0.1:11434", free: false,
      label: "providers.preset.ollama",
      hint: "providers.preset.ollama-hint",
      note: "providers.preset.ollama-note",
      icon: "avatars/presets/ollama.svg",
      docs: "https://github.com/ollama/ollama/blob/main/docs/api.md" },
    { key: "lmstudio", name: "LM Studio (local)",
      url: "http://127.0.0.1:1234", free: false,
      label: "providers.preset.lmstudio",
      hint: "providers.preset.lmstudio-hint",
      note: "providers.preset.lmstudio-note",
      icon: "avatars/presets/lmstudio.svg",
      docs: "https://lmstudio.ai/docs/app/api/endpoint/openai" },
    { key: "vllm", name: "vLLM (local)",
      url: "http://127.0.0.1:8000", free: false,
      label: "providers.preset.vllm",
      hint: "providers.preset.vllm-hint",
      note: "providers.preset.vllm-note",
      icon: "avatars/presets/vllm.svg",
      docs: "https://docs.vllm.ai/en/latest/serving/openai_compatible_server.html" },
    { key: "openrouter", name: "OpenRouter", url: "https://openrouter.ai/api/v1",
      free: false, label: "providers.preset.openrouter",
      hint: "providers.preset.openrouter-hint",
      note: "providers.preset.openrouter-note",
      icon: "avatars/presets/openrouter.svg",
      docs: "https://openrouter.ai/docs",
      keyUrl: "https://openrouter.ai/settings/keys" },
    { key: "openrouter_free", name: "OpenRouter-free",
      url: "https://openrouter.ai/api/v1", free: true,
      label: "providers.preset.openrouter-free",
      hint: "providers.preset.openrouter-free-hint",
      note: "providers.preset.openrouter-free-note",
      icon: "avatars/presets/openrouter.svg",
      docs: "https://openrouter.ai/docs/features/models-and-pricing",
      keyUrl: "https://openrouter.ai/settings/keys" },
    { key: "openai", name: "OpenAI", url: "https://api.openai.com/v1",
      free: false, label: "providers.preset.openai",
      hint: "providers.preset.openai-hint",
      note: "providers.preset.openai-note",
      icon: "avatars/presets/openai.svg",
      docs: "https://platform.openai.com/docs",
      keyUrl: "https://platform.openai.com/api-keys" },
    { key: "zai", name: "Z.ai", url: "https://api.z.ai/api/v1",
      free: false, label: "providers.preset.zai",
      hint: "providers.preset.zai-hint",
      note: "providers.preset.zai-note",
      icon: "avatars/presets/zai.svg",
      docs: "https://docs.z.ai",
      keyUrl: "https://z.ai/manage-apikey/apikey-list" },
    { key: "zai_coding", name: "Z.ai Coding Plan",
      url: "https://api.z.ai/api/coding/paas/v4", free: false,
      label: "providers.preset.zai-coding",
      hint: "providers.preset.zai-coding-hint",
      note: "providers.preset.zai-coding-note",
      icon: "avatars/presets/zai_coding.svg",
      docs: "https://docs.z.ai/devpack/quick-start",
      keyUrl: "https://z.ai" },
    { key: "groq", name: "Groq", url: "https://api.groq.com/openai/v1",
      free: false, label: "providers.preset.groq",
      hint: "providers.preset.groq-hint",
      note: "providers.preset.groq-note",
      icon: "avatars/presets/groq.svg", wide: true,
      docs: "https://console.groq.com/docs",
      keyUrl: "https://console.groq.com/keys" },
    { key: "deepseek", name: "DeepSeek", url: "https://api.deepseek.com/v1",
      free: false, label: "providers.preset.deepseek",
      hint: "providers.preset.deepseek-hint",
      note: "providers.preset.deepseek-note",
      icon: "avatars/presets/deepseek.svg",
      docs: "https://api-docs.deepseek.com",
      keyUrl: "https://platform.deepseek.com" },
    { key: "mistral", name: "Mistral", url: "https://api.mistral.ai/v1",
      free: false, label: "providers.preset.mistral",
      hint: "providers.preset.mistral-hint",
      note: "providers.preset.mistral-note",
      icon: "avatars/presets/mistral.svg",
      docs: "https://docs.mistral.ai",
      keyUrl: "https://console.mistral.ai" },
    { key: "together", name: "Together", url: "https://api.together.ai/v1",
      free: false, label: "providers.preset.together",
      hint: "providers.preset.together-hint",
      note: "providers.preset.together-note",
      icon: "avatars/presets/together.png",
      docs: "https://docs.together.ai",
      keyUrl: "https://api.together.ai" },
    { key: "xai", name: "xAI", url: "https://api.x.ai/v1",
      free: false, label: "providers.preset.xai",
      hint: "providers.preset.xai-hint",
      note: "providers.preset.xai-note",
      icon: "avatars/presets/xai.svg",
      docs: "https://docs.x.ai",
      keyUrl: "https://console.x.ai" },
    { key: "fireworks", name: "Fireworks",
      url: "https://api.fireworks.ai/inference/v1", free: false,
      label: "providers.preset.fireworks",
      hint: "providers.preset.fireworks-hint",
      note: "providers.preset.fireworks-note",
      icon: "avatars/presets/fireworks.svg", wide: true,
      docs: "https://docs.fireworks.ai",
      keyUrl: "https://fireworks.ai/account/api-keys" },
    { key: "cerebras", name: "Cerebras", url: "https://api.cerebras.ai/v1",
      free: false, label: "providers.preset.cerebras",
      hint: "providers.preset.cerebras-hint",
      note: "providers.preset.cerebras-note",
      icon: "avatars/presets/cerebras.svg", wide: true,
      docs: "https://inference-docs.cerebras.ai",
      keyUrl: "https://cloud.cerebras.ai" },
    { key: "sambanova", name: "SambaNova",
      url: "https://api.sambanova.ai/v1", free: false,
      label: "providers.preset.sambanova",
      hint: "providers.preset.sambanova-hint",
      note: "providers.preset.sambanova-note",
      icon: "avatars/presets/sambanova.png", wide: true,
      docs: "https://docs.sambanova.ai",
      keyUrl: "https://cloud.sambanova.ai" },
  ];

  /* short "host/path…" label for the memo links (full URL in title) */
  function linkLabel(url) {
    try {
      const parsed = new URL(url);
      const path = parsed.pathname.replace(/^\/+/, "");
      return parsed.host + (path ? "/" + path.slice(0, 24) : "");
    } catch (e) {
      return url;
    }
  }

  function presetMemoHtml(preset) {
    if (!preset.docs) return "";
    const link = (url) =>
      '<a href="' + UI.esc(url) + '" target="_blank" rel="noopener" ' +
      'title="' + UI.esc(url) + '">' + UI.esc(linkLabel(url)) + "</a>";
    /* the LOCAL presets need no API key — the "API key:"
       line renders only when the preset carries keyUrl. */
    const keyLine = preset.keyUrl
      ? '<span class="preset-memo-line"><span class="preset-memo-k">' +
        window.t("providers.preset.key") + ":</span> " +
        link(preset.keyUrl) + "</span>"
      : "";
    return (
      '<div class="preset-memo">' +
      '<span class="preset-memo-line"><span class="preset-memo-k">' +
      window.t("providers.preset.docs") + ":</span> " + link(preset.docs) +
      "</span>" +
      keyLine +
      '<span class="preset-memo-line">' +
      UI.esc(window.t(preset.note)) + "</span></div>"
    );
  }

  function presetRadioHtml(preset, checked) {
    /* 24×24 brand logo left of the name (decorative, the
       label text follows); a missing/broken file removes itself and
       the row reads as before — the catalog never breaks on assets.
       wide wordmark brands get data-wide (28×28 in the
       spoiler). */
    const icon = preset.icon
      ? '<img class="preset-icon"' + (preset.wide ? ' data-wide="1"' : "") +
        ' src="' + UI.esc(preset.icon) +
        '" alt="" loading="lazy" onerror="this.remove()">'
      : "";
    return (
      '<div class="preset-card' + (checked ? " is-selected" : "") + '">' +
      '<label class="preset-item' + (checked ? " is-selected" : "") + '">' +
      '<input type="radio" name="pf-preset" value="' + preset.key + '"' +
      (checked ? " checked" : "") + ">" +
      '<span class="preset-name">' + icon +
      UI.esc(window.t(preset.label)) + "</span>" +
      '<span class="preset-hint">' + UI.esc(window.t(preset.hint)) +
      "</span></label>" +
      presetMemoHtml(preset) +
      "</div>"
    );
  }

  function presetGroupHtml() {
    return PRESET_LIST.map((preset, i) =>
      presetRadioHtml(preset, i === 0)).join("");
  }

  function openProviderModal(existing) {
    const p = existing ||
      { name: "", base_url: "", models: [], enabled: true };
    const secretCurrent = existing && existing.secret_display
      ? '<div class="field-hint">' + window.t("providers.modal.env-current",
          { tail: UI.esc(existing.secret_display) }) + "</div>"
      : "";
    /* Custom is FIRST and the DEFAULT (empty fields at
       open); the 14-card catalog lives in the collapsed <details>
       spoiler, each card with its memo frame. Editing keeps the
       fixed-type canon (no preset block). */
    const presetBlock = existing ? "" : (
      "<details class='preset-details' id='pf-preset-details'>" +
      "<summary>" + window.t("providers.preset.type") + "<span class='preset-current' id='pf-preset-current'>" +
      UI.esc(window.t("providers.preset.custom")) + "</span>" +
      "<i class='ico ico-chevron preset-chevron' aria-hidden='true'></i></summary>" +
      "<div class='preset-group' id='pf-preset-group'>" +
      presetGroupHtml() +
      "</div></details>"
    );
    /* avatar lives in the EDIT modal only — the upload
       endpoint needs the provider id, and a fresh provider is
       created first (the card then shows the name initial). */
    let avatarField = "";
    if (existing) {
      avatarField =
      "<div class='field'><label class='field-label'>" + window.t("providers.avatar.label") + "</label>" +
      "<div class='avatar-row'>" +
      "<span id='pf-avatar-preview'>" + avatarHtml(p.name, p.avatar, " lg") + "</span>" +
      "<div class='avatar-controls'>" +
      "<button class='btn btn-sm btn-secondary' id='pf-avatar-pick' type='button'>" +
      window.t("providers.avatar.pick") + "</button>" +
      "<button class='btn btn-sm btn-secondary' id='pf-avatar-remove' type='button'" +
      (p.avatar ? "" : " hidden") + ">" + window.t("providers.avatar.remove") + "</button>" +
      "<span class='field-hint'>" + window.t("providers.avatar.hint") + "</span>" +
      "</div></div>" +
      "<input type='file' id='pf-avatar-file' accept='image/png,image/jpeg,image/webp,image/svg+xml' hidden>" +
      "</div>";
    }
    const body = UI.html(
      "<div class='stack' style='gap:12px'>" +
      presetBlock +
      "<div class='field'><label class='field-label' for='pf-name'>" + window.t("providers.modal.name") + "</label>" +
      (existing
        ? "<input class='input' id='pf-name' value='" + UI.esc(p.name) + "' readonly aria-readonly='true'>" +
          "<span class='field-hint'>" + window.t("providers.modal.name-ro-hint") + "</span>"
        : "<input class='input' id='pf-name' placeholder='" + UI.esc(window.t("providers.modal.name-ph")) + "' " +
          "maxlength='64' value='" + UI.esc(p.name) + "'>" +
          "<span class='field-hint'>" + window.t("providers.modal.name-hint") + "</span>") +
      "</div>" +
      avatarField +
      "<div class='field'><label class='field-label' for='pf-url'>" + window.t("providers.modal.url") + "</label>" +
      "<input class='input input-mono' id='pf-url' placeholder='" + UI.esc(window.t("providers.modal.url-ph")) + "' " +
      "maxlength='512' value='" + UI.esc(p.base_url) + "'>" +
      "<span class='field-hint'>" + window.t("providers.modal.url-hint") + "</span></div>" +
      /* the model picker sits ABOVE the manual textarea —
         [Load list] pulls the live listing by base_url+key and shows
         checkboxes with scroll; the manual lines below are never
         touched by a reload */
      "<div class='field'>" +
      "<div class='pf-models-head'><label class='field-label' for='pf-models'>" +
      window.t("providers.modal.models") + "</label>" +
      "<div class='picker-bar'>" +
      "<button class='btn btn-sm btn-secondary' id='pf-load' type='button'>" +
      window.t("providers.picker.load") + "</button>" +
      "<button class='btn-link' id='pf-all' type='button' hidden>" +
      window.t("providers.picker.select-all") + "</button>" +
      "<button class='btn-link' id='pf-none' type='button' hidden>" +
      window.t("providers.picker.clear-all") + "</button>" +
      "<span class='dim' id='pf-picker-status'></span>" +
      "</div></div>" +
      "<span class='field-hint'>" + window.t("providers.picker.hint") + "</span>" +
      "<div class='model-picker' id='pf-picker' hidden></div>" +
      "<textarea class='input input-mono' id='pf-models' rows='4' placeholder='" +
      UI.esc(window.t("providers.modal.models-ph")) + "'>" +
      UI.esc(p.models.join("\n")) + "</textarea>" +
      "<span class='field-hint'>" + window.t("providers.modal.models-hint") + "</span></div>" +
      /* secret_value is write-only — password input, no
         autocomplete; blank keeps, literal "clear" removes */
      "<div class='field'><label class='field-label' for='pf-secret'>" + window.t("providers.modal.env") + "</label>" +
      "<input class='input input-mono' id='pf-secret' type='password' autocomplete='new-password' " +
      "spellcheck='false' placeholder='" + UI.esc(window.t("providers.modal.env-ph")) + "'>" +
      "<span class='field-hint'>" + window.t("providers.modal.env-hint") + "</span>" +
      secretCurrent + "</div>" +
      /* the manual free_filter switch — any provider
         with a priced catalog can use it, not just presets */
      "<div class='field'><label class='field-label'>" + window.t("providers.free.filter-label") + "</label>" +
      "<div class='row'><span class='switch'><input type='checkbox' id='pf-free' role='switch'" +
      ((existing && existing.free_filter) ? " checked" : "") + "><span class='switch-track'></span></span>" +
      "<span class='dim'>" + UI.esc(window.t("providers.free.filter-hint")) + "</span></div></div>" +
      "<div class='row'><span class='switch'><input type='checkbox' id='pf-enabled' role='switch'" +
      (p.enabled ? " checked" : "") + "><span class='switch-track'></span></span>" +
      "<span class='dim'>" + window.t("providers.modal.enabled") + "</span></div>" +
      "<div class='callout callout-info'><i class='ico ico-book' aria-hidden='true'></i>" +
      "<p class='callout-text'>" + window.t("providers.modal.callout") + "</p></div></div>"
    );

    /* picker state on the modal instance: `loaded` guards the
       save-time merge; manual textarea lines are the source of truth
       for "hand-added" models and survive list reloads untouched */
    const picker = { loaded: false };

    const modalRoot = UI.openModal({
      title: window.t(existing ? "providers.modal.title-edit" : "providers.modal.title-add"),
      body,
      buttons: [
        { label: window.t("common.cancel") },
        {
          label: window.t(existing ? "providers.modal.save" : "providers.add"),
          kind: "btn-primary",
          onClick: async () => {
            const name = $("#pf-name").value.trim();
            const baseUrl = $("#pf-url").value.trim();
            const secretRaw = $("#pf-secret").value;
            const secret = secretRaw.trim();
            /* models = manual lines + picker checkboxes
               (dedup, manual order first). For a NEW provider the
               selection IS models+allowed — allowed_models stays
               unset, so the API default makes everything listed
               allowed (the 014 create canon). */
            const manual = $("#pf-models").value
              .split("\n").map((s) => s.trim()).filter(Boolean);
            const checked = picker.loaded
              ? Array.from(body.querySelectorAll("#pf-picker input:checked"))
                  .map((el) => el.value)
              : [];
            const models = Array.from(new Set(manual.concat(checked)));
            if (!existing && !name) {
              UI.toast(window.t("providers.toast.name-required"), "warn");
              return;
            }
            if (!baseUrl) {
              UI.toast(window.t("providers.toast.url-required"), "warn");
              return;
            }
            if (secret && secret !== "clear" && secret.length < 8) {
              UI.toast(window.t("providers.toast.secret-too-short"), "warn");
              return;
            }
            const payload = {
              base_url: baseUrl,
              models: models,
              enabled: $("#pf-enabled").checked,
              free_filter: $("#pf-free").checked,
            };
            /* (Edit + loaded picker): a checkbox is the
               one-step opt-in — checked models join allowed; models
               dropped from the list fall out of allowed naturally.
               Without the picker the patch keeps the 014 canon (the
               server prunes allowed to the new models). */
            if (existing && picker.loaded) {
              const kept = (existing.allowed_models || [])
                .filter((m) => models.indexOf(m) !== -1);
              payload.allowed_models =
                Array.from(new Set(kept.concat(checked)));
            }
            /* Write-only semantics: only send the field when
               the admin typed something */
            if (secret === "clear") {
              payload.secret_value = "";
            } else if (secret) {
              payload.secret_value = secretRaw;
            }
            try {
              if (existing) {
                await window.API.api("/v1/providers/" + existing.id,
                  { method: "PATCH", body: payload });
                UI.toast(window.t("providers.toast.saved", { name: name }));
              } else {
                const checkedPreset = body.querySelector(
                  "input[name='pf-preset']:checked");
                const presetKey = checkedPreset ? checkedPreset.value : "custom";
                await window.API.api("/v1/providers",
                  { method: "POST", body: Object.assign(
                    { name: name, preset: presetKey }, payload) });
                UI.toast(window.t("providers.toast.added", { name: name }));
              }
              UI.closeModal();
              renderProviders();
            } catch (e) { /* toast already shown by api() */ }
          },
        },
      ],
    });
    /* the modal root is not referenced further — the wiring below
       works on the `body` element that lives inside it */
    void modalRoot;

    /* preset switching pre-fills name/URL/free and puts
       the focus on the secret (preset kinds only need the key
       pasted); Custom leaves the fields empty and focuses the name.
       Fields stay editable. The DEFAULT (Custom) applies at open —
       empty fields, nothing surprising. */
    if (!existing) {
      const group = body.querySelector("#pf-preset-group");
      if (group) {
        const applyPreset = () => {
          const checkedRadio = group.querySelector("input:checked");
          const preset = PRESET_LIST.find((item) =>
            item.key === (checkedRadio ? checkedRadio.value : "custom"));
          const nameInput = $("#pf-name");
          const urlInput = $("#pf-url");
          const freeInput = $("#pf-free");
          if (nameInput) nameInput.value = preset.name;
          if (urlInput) urlInput.value = preset.url;
          if (freeInput) freeInput.checked = preset.free;
          group.querySelectorAll(".preset-item").forEach((item) => {
            item.classList.toggle("is-selected",
              item.querySelector("input").checked);
          });
          group.querySelectorAll(".preset-card").forEach((card) => {
            card.classList.toggle("is-selected",
              card.querySelector("input").checked);
          });
          const current = body.querySelector("#pf-preset-current");
          if (checkedRadio && current) {
            current.textContent =
              checkedRadio.closest(".preset-item").querySelector(
                ".preset-name").textContent;
          }
          if (preset.url) $("#pf-secret").focus();
        };
        group.addEventListener("change", applyPreset);
        applyPreset();  /* default (Custom) — empty fields at open */
      }
    }

    /* the picker wiring */
    wirePicker(body, existing, picker);
    /* the avatar wiring (Edit only) */
    if (existing) wireAvatar(body, existing);
  }

  /* --- model picker -------------------------------------------------- */

  function pickerStatus(body, loadedCount) {
    const box = body.querySelector("#pf-picker");
    const status = body.querySelector("#pf-picker-status");
    const boxes = box ? Array.from(box.querySelectorAll("input")) : [];
    const selected = boxes.filter((el) => el.checked).length;
    if (status) {
      status.textContent = loadedCount
        ? window.t("providers.picker.selected",
            { n: selected, m: loadedCount })
        : "";
      /* when the catalog exceeded the picker cap, the load
         result was truncated — the same status line keeps the
         "shown N of M" counter (one i18n string, no markup change) */
      const truncated = body.dataset.pickerTruncated || "";
      if (truncated) {
        status.textContent = truncated +
          (status.textContent ? " · " + status.textContent : "");
      }
    }
  }

  function renderPickerRows(body, models, checkedSet) {
    const box = body.querySelector("#pf-picker");
    if (!box) return;
    box.innerHTML = models.map((m) =>
      '<label class="picker-row">' +
      '<input type="checkbox" value="' + UI.esc(m) + '"' +
      (checkedSet.has(m) ? " checked" : "") + ">" +
      "<span>" + UI.esc(m) + "</span></label>").join("");
    box.querySelectorAll("input").forEach((input) =>
      input.addEventListener("change", () => pickerStatus(body, models.length))
    );
  }

  async function loadPickerList(body, existing) {
    const loadBtn = body.querySelector("#pf-load");
    const baseUrl = (body.querySelector("#pf-url") || {}).value || "";
    if (!baseUrl.trim()) {
      UI.toast(window.t("providers.toast.url-required"), "warn");
      return;
    }
    const secretRaw = (body.querySelector("#pf-secret") || {}).value || "";
    const secret = secretRaw.trim();
    const payload = { base_url: baseUrl.trim() };
    /* "clear" is the remove-magic-word, not a key — never probe with
       it; a typed key wins over the stored one */
    if (secret && secret !== "clear") payload.secret_value = secretRaw;
    if (existing) payload.provider_id = existing.id;
    const label = loadBtn.textContent;
    loadBtn.disabled = true;
    loadBtn.textContent = window.t("providers.picker.loading");
    try {
      const data = await window.API.api("/v1/providers/models-preview",
        { method: "POST", body: payload });
      const models = data.models || [];
      /* the preview meta — total is the UNCAPPED catalog
         size, truncated flags a cap cut (1000); the counter line in
         pickerStatus reads this until the next load */
      body.dataset.pickerTruncated = (data.truncated && data.total)
        ? window.t("providers.picker.truncated",
            { n: models.length, m: data.total })
        : "";
      /* current selection = textarea lines + (Edit) the provider's
         known models; a reload never clears manual lines */
      const current = new Set(
        body.querySelector("#pf-models").value
          .split("\n").map((s) => s.trim()).filter(Boolean)
          .concat(existing ? existing.models || [] : []));
      renderPickerRows(body, models, current);
      const box = body.querySelector("#pf-picker");
      const all = body.querySelector("#pf-all");
      const none = body.querySelector("#pf-none");
      if (box) box.hidden = false;
      if (all) all.hidden = false;
      if (none) none.hidden = false;
      pickerStatus(body, models.length);
      if (!models.length) {
        UI.toast(window.t("providers.picker.empty"), "info");
      }
    } catch (e) {
      /* api() already toasted the transport/status error; add the
         actionable hint — the loaded list (if any) is NOT cleared */
      UI.toast(window.t("providers.picker.error-hint"), "warn");
    } finally {
      loadBtn.disabled = false;
      loadBtn.textContent = label;
    }
  }

  function wirePicker(body, existing, pickerState) {
    const loadBtn = body.querySelector("#pf-load");
    const allBtn = body.querySelector("#pf-all");
    const noneBtn = body.querySelector("#pf-none");
    if (!loadBtn) return;
    loadBtn.addEventListener("click", async () => {
      await loadPickerList(body, existing);
      pickerState.loaded = true;
      const box = body.querySelector("#pf-picker");
      if (box && box.hidden) pickerState.loaded = false;
    });
    if (allBtn) allBtn.addEventListener("click", () => {
      body.querySelectorAll("#pf-picker input").forEach((el) => {
        el.checked = true;
      });
      pickerStatus(body,
        body.querySelectorAll("#pf-picker input").length);
    });
    if (noneBtn) noneBtn.addEventListener("click", () => {
      body.querySelectorAll("#pf-picker input").forEach((el) => {
        el.checked = false;
      });
      pickerStatus(body,
        body.querySelectorAll("#pf-picker input").length);
    });
  }

  /* --- avatar upload/remove (Edit modal) ----------------------------- */

  function refreshAvatarPreview(body, name, src) {
    const preview = body.querySelector("#pf-avatar-preview");
    const removeBtn = body.querySelector("#pf-avatar-remove");
    if (preview) {
      preview.innerHTML = avatarHtml(name, src, " lg");
    }
    if (removeBtn) removeBtn.hidden = !src;
  }

  function wireAvatar(body, existing) {
    const pick = body.querySelector("#pf-avatar-pick");
    const file = body.querySelector("#pf-avatar-file");
    const removeBtn = body.querySelector("#pf-avatar-remove");
    if (!pick || !file) return;
    pick.addEventListener("click", () => file.click());
    file.addEventListener("change", () => {
      const chosen = file.files && file.files[0];
      if (!chosen) return;
      if (chosen.size > 200 * 1024) {
        UI.toast(window.t("providers.avatar.too-large"), "warn");
        file.value = "";
        return;
      }
      const reader = new FileReader();
      reader.onload = async () => {
        try {
          const data = await window.API.api(
            "/v1/providers/" + existing.id + "/avatar",
            { method: "POST", body: { data_url: reader.result } });
          existing.avatar = data.avatar;
          refreshAvatarPreview(body, existing.name, data.avatar);
          UI.toast(window.t("providers.avatar.saved"), "ok");
        } catch (e) { /* toast already shown by api() */ }
        file.value = "";
      };
      reader.onerror = () => {
        UI.toast(window.t("providers.avatar.failed"), "warn");
      };
      reader.readAsDataURL(chosen);
    });
    if (removeBtn) removeBtn.addEventListener("click", async () => {
      try {
        const data = await window.API.api(
          "/v1/providers/" + existing.id + "/avatar", { method: "DELETE" });
        existing.avatar = data.avatar;
        refreshAvatarPreview(body, existing.name, null);
        UI.toast(window.t("providers.avatar.removed"), "info");
      } catch (e) { /* toast already shown by api() */ }
    });
  }

  /* --- wiring --------------------------------------------------------------- */

  function bindStatic() {
    const btn = $("#btn-add-provider");
    if (btn) btn.addEventListener("click", () => openProviderModal(null));
  }

  window.PAGES.renderProviders = renderProviders;
  window.PAGES.bindProviders = bindStatic;
})();
