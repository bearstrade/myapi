/* ============================================================
   myapi UI — Keys page (wave A): live table (label, status,
   limits, spent/remaining progress, mask, timestamps), status
   filter, issue modal (label + optional limits + optional
   assign-to-user), one-time secret reveal with Copy, revoke/
   freeze/unfreeze/archive with confirm, delete for archived
   keys. All data via window.API; re-render after
   actions (no F5).
   ============================================================ */

window.PAGES = window.PAGES || {};

(function () {
  "use strict";

  const UI = window.UI;

  let renderToken = 0; /* stale-render guard: only the latest render writes DOM */
  let keyFilter = "all";

  function $(selector) {
    return document.querySelector(selector);
  }

  /* --- bits ------------------------------------------------------------ */

  function statusChip(status) {
    const cls = { active: "chip-active", frozen: "chip-frozen",
      revoked: "chip-revoked", archived: "chip-archived" }[status] || "";
    return '<span class="chip ' + cls + '"><span class="dot"></span>' +
      UI.esc(window.t("keys.status." + status)) + "</span>";
  }

  function isExhausted(key) {
    return (key.limit_in !== null && key.remaining_in <= 0) ||
      (key.limit_out !== null && key.remaining_out <= 0);
  }

  function progressHtml(spent, limit) {
    if (limit === null) {
      return '<span class="muted">' + window.t("common.no-limit") + "</span>";
    }
    const pct = limit > 0 ? Math.min(100, Math.round((spent / limit) * 100)) : 100;
    const cls = pct >= 90 ? " danger" : pct >= 70 ? " warn" : "";
    /* one compact line — number over the bar, the limit
       stays in the Limit column (and the title tooltip); compact
       number format makes the cell narrow */
    const tip = UI.esc(UI.fmtInt(spent) + " / " + UI.fmtInt(limit) +
      " (" + pct + "%)");
    return '<div class="progress" title="' + tip + '"><div class="progress-track">' +
      '<div class="progress-fill' + cls + '" style="width:' + pct + '%"></div></div>' +
      '<div class="progress-label"><span>' + UI.fmtCompact(spent) + "</span>" +
      '<span class="pl-limit">' + UI.fmtCompact(limit) + "</span></div></div>";
  }

  function fmtLimit(value) {
    return value === null ? "—" : UI.fmtInt(value);
  }

  function userLabel(userById, userId) {
    if (!userId || !userById[userId]) return null;
    const u = userById[userId];
    return u.display_name ? u.display_name + " (" + u.username + ")" : u.username;
  }

  function emptyHtml(title, text) {
    return '<div class="empty"><i class="ico ico-keys" aria-hidden="true"></i>' +
      '<div class="empty-title">' + UI.esc(title) + "</div>" +
      '<p class="empty-text">' + UI.esc(text) + "</p></div>";
  }

  /* --- table ------------------------------------------------------------- */

  async function renderKeys() {
    const token = ++renderToken;
    const box = $("#keys-content");
    box.innerHTML = "";
    box.appendChild(UI.skeleton(6));

    let items;
    const userById = {};
    try {
      const data = await window.API.api("/v1/keys");
      items = data.items;
    } catch (e) {
      if (token !== renderToken) return;
      box.innerHTML = emptyHtml(window.t("common.load-failed-title"),
        window.t("keys.fail-text"));
      return;
    }
    /* portal users for the User column; a failed list just
       leaves the cells "—" — keys stay visible */
    try {
      const users = await window.API.api("/v1/users");
      users.items.forEach((u) => { userById[u.id] = u; });
    } catch (e) { /* labels fall back to "—" */ }
    if (token !== renderToken) return; /* a newer render owns the DOM now */

    const list = keyFilter === "all"
      ? items
      : items.filter((k) => k.status === keyFilter);

    const rows = list.map((k) => {
      const dim = k.status !== "active" ? ' style="opacity:0.55"' : "";
      const chips = '<div class="chip-stack">' + statusChip(k.status) +
        (isExhausted(k) && k.status === "active"
          ? '<span class="chip chip-exhausted"><span class="dot"></span>' +
            window.t("keys.status.over-limit") + "</span>"
          : "") + "</div>";
      const label = userLabel(userById, k.user_id);
      /* the User cell shows only display_name; the login
         rides in the title tooltip */
      const userCell = (() => {
        if (!label) return '<span class="muted">—</span>';
        const u = userById[k.user_id];
        const tip = u && u.username ? UI.esc(u.username) : UI.esc(label);
        return '<span class="cell-user" title="' + tip + '">' +
          UI.esc(u && u.display_name ? u.display_name : label) + "</span>";
      })();
      const modelsCell = k.allowed_models === null
        ? '<span class="muted">' + window.t("keys.table.models-all") + "</span>"
        : String(k.allowed_models.length);
      const modelsTip = k.allowed_models === null
        ? ""
        : ' title="' + UI.esc(k.allowed_models.join(", ")) + '"';
      const remTip = ' title="' + UI.esc(
        UI.fmtInt(k.remaining_in) + " / " + UI.fmtInt(k.remaining_out)) + '"';
      let actions;
      if (k.status === "active") {
        actions =
          '<button class="btn btn-sm btn-secondary" data-freeze="' + UI.esc(k.id) + '" type="button">' + window.t("keys.action.freeze") + "</button>" +
          '<button class="btn btn-sm btn-danger" data-revoke="' + UI.esc(k.id) + '" type="button">' + window.t("keys.action.revoke") + "</button>";
      } else if (k.status === "frozen") {
        actions =
          '<button class="btn btn-sm btn-secondary" data-unfreeze="' + UI.esc(k.id) + '" type="button">' + window.t("keys.action.unfreeze") + "</button>";
      } else if (k.status === "revoked") {
        actions =
          '<button class="btn btn-sm btn-secondary" data-archive="' + UI.esc(k.id) + '" type="button">' + window.t("keys.action.archive") + "</button>";
      } else {
        /* archived: the only physical delete in the product */
        actions =
          '<button class="btn btn-sm btn-danger" data-delete="' + UI.esc(k.id) + '" type="button">' + window.t("keys.action.delete") + "</button>";
      }
      return (
        "<tr" + dim + "><td><div class='table-label'><span class='label-text'>" +
        UI.esc(k.label) + "</span><span class='label-id'>" + UI.esc(k.id) +
        "</span></div></td>" +
        "<td>" + userCell + "</td>" +
        "<td>" + chips + "</td>" +
        "<td class='num'>" + fmtLimit(k.limit_in) + "</td>" +
        "<td class='num'>" + fmtLimit(k.limit_out) + "</td>" +
        "<td class='cell-progress'>" + progressHtml(k.spent_in, k.limit_in) + "</td>" +
        "<td class='cell-progress'>" + progressHtml(k.spent_out, k.limit_out) + "</td>" +
        "<td class='num dim'" + remTip + ">" + UI.fmtCompact(k.remaining_in) + " / " +
        UI.fmtCompact(k.remaining_out) + "</td>" +
        "<td><span class='cell-mask' title=\"" + UI.esc(k.secret_mask) + "\">" +
        UI.esc(k.secret_mask) + "</span></td>" +
        "<td class='nowrap num'" + modelsTip + ">" + modelsCell + "</td>" +
        "<td class='nowrap cell-date muted' title=\"" + UI.esc(k.created_at || "") + "\">" +
        UI.fmtShortDate(k.created_at) + "</td>" +
        "<td class='nowrap cell-date muted' title=\"" + UI.esc(k.revoked_at || "") + "\">" +
        (k.revoked_at ? UI.fmtShortDate(k.revoked_at) : "—") + "</td>" +
        "<td class='nowrap cell-date muted' title=\"" + UI.esc(k.archived_at || "") + "\">" +
        (k.archived_at ? UI.fmtShortDate(k.archived_at) : "—") + "</td>" +
        "<td class='actions'>" + actions + "</td></tr>"
      );
    }).join("");

    const filter = UI.dropdown({
      items: [
        { value: "all", label: window.t("keys.filter.all") },
        { value: "active", label: window.t("keys.filter.active") },
        { value: "frozen", label: window.t("keys.filter.frozen") },
        { value: "revoked", label: window.t("keys.filter.revoked") },
        { value: "archived", label: window.t("keys.filter.archived") },
      ],
      value: keyFilter,
      onChange: (v) => {
        keyFilter = v;
        renderKeys();
      },
    });

    box.innerHTML =
      '<div class="stack">' +
      '<div class="filter-bar"><span class="filter-label">' + window.t("keys.filter") + "</span>" +
      '<span class="filter-count">' + window.t("keys.filter-count",
        { shown: list.length, total: items.length }) + "</span>" +
      "</div><div class='table-wrap'><table class='table keys-table'><thead><tr>" +
      "<th>" + window.t("table.key") + "</th><th>" + window.t("keys.table.user") + "</th><th>" +
      window.t("keys.table.status") + "</th><th class='num'>" + window.t("keys.table.limit-in") +
      "</th><th class='num'>" + window.t("keys.table.limit-out") + "</th>" +
      "<th>" + window.t("keys.table.spent-in") + "</th><th>" + window.t("keys.table.spent-out") +
      "</th><th class='num'>" + window.t("keys.table.left") + "</th>" +
      "<th>" + window.t("keys.table.mask") + "</th><th class='num'>" + window.t("keys.table.models") +
      "</th><th>" + window.t("keys.table.created") +
      "</th><th>" + window.t("keys.table.revoked-at") + "</th><th>" + window.t("keys.table.archived-at") +
      "</th><th class='actions'>" + window.t("keys.table.actions") + "</th></tr></thead><tbody>" +
      (rows || "") + "</tbody></table>" +
      (list.length === 0
        ? emptyHtml(window.t("keys.empty-title"), window.t("keys.empty-text"))
        : "") +
      "</div></div>";

    box.querySelector(".filter-bar").appendChild(filter);

    box.querySelectorAll("[data-freeze]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const key = list.find((k) => k.id === btn.dataset.freeze);
        UI.confirm({
          title: window.t("keys.freeze.title"),
          message: window.t("keys.freeze.text", { label: key.label }),
          confirmLabel: window.t("keys.action.freeze"),
          onConfirm: async () => {
            try {
              await window.API.api("/v1/keys/" + key.id + "/freeze", { method: "POST" });
              UI.toast(window.t("keys.toast.frozen", { label: key.label }));
            } catch (e) { /* toast already shown by api() */ }
            renderKeys();
          },
        });
      })
    );

    box.querySelectorAll("[data-unfreeze]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const key = list.find((k) => k.id === btn.dataset.unfreeze);
        UI.confirm({
          title: window.t("keys.unfreeze.title"),
          message: window.t("keys.unfreeze.text", { label: key.label }),
          confirmLabel: window.t("keys.action.unfreeze"),
          onConfirm: async () => {
            try {
              await window.API.api("/v1/keys/" + key.id + "/unfreeze", { method: "POST" });
              UI.toast(window.t("keys.toast.unfrozen", { label: key.label }));
            } catch (e) { /* toast already shown by api() */ }
            renderKeys();
          },
        });
      })
    );

    box.querySelectorAll("[data-revoke]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const key = list.find((k) => k.id === btn.dataset.revoke);
        UI.confirm({
          title: window.t("keys.revoke.title"),
          message: window.t("keys.revoke.text", { label: key.label }),
          confirmLabel: window.t("keys.action.revoke"),
          danger: true,
          onConfirm: async () => {
            try {
              await window.API.api("/v1/keys/" + key.id + "/revoke", { method: "POST" });
              UI.toast(window.t("keys.toast.revoked", { label: key.label }));
            } catch (e) { /* toast already shown by api() */ }
            renderKeys();
          },
        });
      })
    );

    box.querySelectorAll("[data-archive]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const key = list.find((k) => k.id === btn.dataset.archive);
        UI.confirm({
          title: window.t("keys.archive.title"),
          message: window.t("keys.archive.text", { label: key.label }),
          confirmLabel: window.t("keys.action.archive"),
          onConfirm: async () => {
            try {
              await window.API.api("/v1/keys/" + key.id + "/archive", { method: "POST" });
              UI.toast(window.t("keys.toast.archived", { label: key.label }));
            } catch (e) { /* toast already shown by api() */ }
            renderKeys();
          },
        });
      })
    );

    box.querySelectorAll("[data-delete]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const key = list.find((k) => k.id === btn.dataset.delete);
        UI.confirm({
          title: window.t("keys.delete.title"),
          message: window.t("keys.delete.text", { label: key.label }),
          confirmLabel: window.t("keys.action.delete"),
          danger: true,
          onConfirm: async () => {
            try {
              await window.API.api("/v1/keys/" + key.id, { method: "DELETE" });
              UI.toast(window.t("keys.toast.deleted", { label: key.label }));
            } catch (e) { /* toast already shown by api() */ }
            renderKeys();
          },
        });
      })
    );
  }

  /* --- issue modal + one-time reveal ---------------------------------------- */

  async function openIssueKeyModal() {
    /* portal users for the optional assignment */
    let userItems = [];
    try {
      const data = await window.API.api("/v1/users");
      userItems = data.items;
    } catch (e) { /* the dropdown degrades to "not assigned" */ }
    const userOptions = [{ value: "", label: window.t("keys.issue-modal.assign-none") }].concat(
      userItems.map((u) => ({
        value: u.id,
        label: u.display_name ? u.display_name + " (" + u.username + ")" : u.username,
      }))
    );
    let assignedUserId = "";

    /* allowed models for the key, grouped by provider
       (source: GET /v1/models/available); a failed fetch just leaves
       the "all" default — the key stays issuable */
    let availableItems = [];
    try {
      const data = await window.API.api("/v1/models/available");
      availableItems = data.items;
    } catch (e) { /* keep "All allowed models (default)" */ }
    const selectedModels = new Set();

    const body = UI.html(
      "<div class='stack' style='gap:12px'>" +
      "<div class='field'><label class='field-label' for='ik-label'>" + window.t("keys.issue-modal.label") + "</label>" +
      "<input class='input' id='ik-label' placeholder='" + UI.esc(window.t("keys.issue-modal.label-ph")) + "' maxlength='64'>" +
      "<span class='field-hint'>" + window.t("keys.issue-modal.label-hint") + "</span></div>" +
      "<div class='field'><label class='field-label'>" + window.t("keys.issue-modal.assign") + "</label>" +
      "<div id='ik-user-slot'></div>" +
      "<span class='field-hint'>" + window.t("keys.issue-modal.assign-hint") + "</span></div>" +
      "<div class='field'><label class='field-label'>" + window.t("keys.issue-modal.models") + "</label>" +
      "<div id='ik-models-box'></div>" +
      "<span class='field-hint'>" + window.t("keys.issue-modal.models-hint") + "</span></div>" +
      "<div class='row' style='gap:12px'>" +
      "<div class='field' style='flex:1'><label class='field-label' for='ik-lin'>" + window.t("keys.issue-modal.limit-in") + "</label>" +
      "<input class='input' id='ik-lin' type='number' min='0' step='1000' placeholder='" + UI.esc(window.t("keys.issue-modal.limit-ph")) + "'></div>" +
      "<div class='field' style='flex:1'><label class='field-label' for='ik-lout'>" + window.t("keys.issue-modal.limit-out") + "</label>" +
      "<input class='input' id='ik-lout' type='number' min='0' step='1000' placeholder='" + UI.esc(window.t("keys.issue-modal.limit-ph")) + "'></div></div>" +
      "<div class='callout callout-info'><i class='ico ico-book' aria-hidden='true'></i>" +
      "<p class='callout-text'>" + window.t("keys.issue-modal.hint") + "</p></div></div>"
    );

    UI.openModal({
      title: window.t("keys.issue-modal.title"),
      body,
      buttons: [
        { label: window.t("common.cancel") },
        {
          label: window.t("keys.issue"),
          kind: "btn-primary",
          onClick: async () => {
            const label = $("#ik-label").value.trim();
            const linRaw = $("#ik-lin").value.trim();
            const loutRaw = $("#ik-lout").value.trim();
            if (!label) {
              UI.toast(window.t("keys.issue-modal.label-required"), "warn");
              return;
            }
            const body = { label: label };
            if (assignedUserId) body.user_id = assignedUserId;
            const modelsBox = document.getElementById("ik-models-all");
            if (modelsBox && !modelsBox.checked && selectedModels.size) {
              body.allowed_models = Array.from(selectedModels);
            }
            if (linRaw !== "") {
              const lin = Number(linRaw);
              if (!Number.isInteger(lin) || lin < 0) {
                UI.toast(window.t("keys.issue-modal.limit-int",
                  { dir: window.t("keys.issue-modal.limit-int.dir").split("|")[0] }), "warn");
                return;
              }
              body.limit_in = lin;
            }
            if (loutRaw !== "") {
              const lout = Number(loutRaw);
              if (!Number.isInteger(lout) || lout < 0) {
                UI.toast(window.t("keys.issue-modal.limit-int",
                  { dir: window.t("keys.issue-modal.limit-int.dir").split("|")[1] }), "warn");
                return;
              }
              body.limit_out = lout;
            }
            try {
              const data = await window.API.api("/v1/keys",
                { method: "POST", body: body });
              openKeyReveal(data);
            } catch (e) { /* toast already shown by api() */ }
          },
        },
      ],
    });

    $("#ik-user-slot").appendChild(UI.dropdown({
      items: userOptions,
      value: "",
      onChange: (v) => { assignedUserId = v; },
    }));

    /* "All allowed models (default)" + per-provider groups */
    const modelsBox = document.getElementById("ik-models-box");
    if (modelsBox) {
      if (!availableItems.length) {
        modelsBox.appendChild(UI.html(
          "<p class='field-hint'>" + window.t("keys.issue-modal.models-none") + "</p>"));
      } else {
        const allRow = UI.html(
          "<label class='model-check model-check-all'>" +
          "<input type='checkbox' id='ik-models-all' checked>" +
          "<span>" + window.t("keys.issue-modal.models-all") + "</span></label>");
        modelsBox.appendChild(allRow);
        const groups = new Map();
        availableItems.forEach((it) => {
          if (!groups.has(it.provider_id)) {
            groups.set(it.provider_id, {
              name: it.provider_name, models: [], free: !!it.free,
            });
          }
          groups.get(it.provider_id).models.push(it.model);
        });
        const groupsHtml = UI.html("<div class='model-groups'></div>");
        groups.forEach((group) => {
          /* a free provider's group carries the free
             context badge so the admin sees what the key will reach */
          const freeMark = group.free
            ? ' <span class="chip chip-active free-chip" title="' +
                UI.esc(window.t("providers.free.tip")) + '">' +
                UI.esc(window.t("keys.issue-modal.free-badge")) + "</span>"
            : "";
          const groupEl = UI.html(
            "<div class='model-group'><div class='model-group-name'>" +
            UI.esc(group.name) + freeMark + "</div></div>");
          group.models.forEach((model) => {
            const item = UI.html(
              "<label class='model-check'><input type='checkbox'" +
              " data-model='" + UI.esc(model) + "'><span>" + UI.esc(model) +
              "</span></label>");
            const input = item.querySelector("input");
            input.addEventListener("change", () => {
              if (input.checked) {
                selectedModels.add(model);
              } else {
                selectedModels.delete(model);
              }
              const allToggle = document.getElementById("ik-models-all");
              if (allToggle) {
                allToggle.checked = selectedModels.size === 0;
              }
            });
            groupEl.appendChild(item);
          });
          groupsHtml.appendChild(groupEl);
        });
        modelsBox.appendChild(groupsHtml);
        const allToggle = allRow.querySelector("#ik-models-all");
        allToggle.addEventListener("change", () => {
          if (allToggle.checked) {
            selectedModels.clear();
            groupsHtml.querySelectorAll("input[data-model]").forEach((input) => {
              input.checked = false;
            });
          }
        });
      }
    }
  }

  function openKeyReveal(key) {
    const body = UI.html(
      "<div class='stack' style='gap:12px'>" +
      "<div class='callout callout-warn'><i class='ico ico-warn' aria-hidden='true'></i>" +
      "<p class='callout-text'>" + window.t("keys.reveal.warn") + "</p></div>" +
      "<div class='key-reveal'><code>" + UI.esc(key.secret) + "</code>" +
      "<button class='icon-btn' id='kr-copy' type='button' aria-label='" +
      UI.esc(window.t("keys.reveal.copy-label")) + "'>" +
      "<i class='ico ico-copy' aria-hidden='true'></i></button></div>" +
      "<p class='modal-text muted'>" + window.t("keys.reveal.meta", {
        label: UI.esc(key.label), in: UI.fmtInt(key.limit_in),
        out: UI.fmtInt(key.limit_out),
        assigned: key.user_id ? window.t("keys.reveal.assigned") : "",
      }) + "</p></div>"
    );

    UI.openModal({
      title: window.t("keys.reveal.title"),
      body,
      buttons: [
        {
          label: window.t("keys.reveal.done"),
          kind: "btn-primary",
          onClick: () => {
            UI.closeModal();
            UI.toast(window.t("keys.toast.issued", { label: key.label }));
            renderKeys();
          },
        },
      ],
    });

    $("#kr-copy").addEventListener("click", () =>
      UI.copyText(key.secret, window.t("keys.reveal.copied")));
  }

  /* --- wiring --------------------------------------------------------------- */

  function bindStatic() {
    const btn = $("#btn-issue-key");
    if (btn) btn.addEventListener("click", () => { openIssueKeyModal(); });
  }

  window.PAGES.renderKeys = renderKeys;
  window.PAGES.bindKeys = bindStatic;
})();
