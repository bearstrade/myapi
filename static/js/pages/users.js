/* ============================================================
   myapi UI — Users page: the admin manages portal
   users. Table (username, display name, status, keys, spent
   in/out, created, last seen) + Add user / Edit display name /
   Change password / Disable / Enable / Delete (with the
   archive_keys gate). adds the password
   toolkit (Show/Hide, Generate, Copy), the Last seen column,
   the temporary-lock badge and the Edit modal.
   All data via window.API; re-render after actions (no F5).
   ============================================================ */

window.PAGES = window.PAGES || {};

(function () {
  "use strict";

  const UI = window.UI;

  const MIN_PASS_LEN = 8;
  /* no 0/O/1/l/I — every character stays recognizable in a password
     manager screenshot or a paper note */
  const PASS_ALPHABET =
    "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789";

  let renderToken = 0; /* stale-render guard: only the latest render writes DOM */

  function $(selector) {
    return document.querySelector(selector);
  }

  /* --- bits ------------------------------------------------------------ */

  function statusChip(status) {
    const cls = status === "active" ? "chip-active" : "chip-disabled";
    return '<span class="chip ' + cls + '"><span class="dot"></span>' +
      UI.esc(window.t("users.status." + status)) + "</span>";
  }

  /* compact warn badge when the rate limiter locked the
     account after failed sign-ins (field lock_remaining_s;
     absent/0 → no badge). The tooltip shows the
     seconds left. */
  function lockedBadge(user) {
    const sec = user && user.lock_remaining_s;
    if (!sec || sec <= 0) return "";
    const tip = window.t("users.status.locked-tip", { sec: UI.fmtInt(sec) });
    return '<span class="chip chip-revoked" title="' + UI.esc(tip) + '">' +
      '<span class="dot"></span>' +
      UI.esc(window.t("users.status.locked")) + "</span>";
  }

  function emptyHtml(title, text) {
    return '<div class="empty"><i class="ico ico-users" aria-hidden="true"></i>' +
      '<div class="empty-title">' + UI.esc(title) + "</div>" +
      '<p class="empty-text">' + UI.esc(text) + "</p></div>";
  }

  /* --- password field toolkit ---------------------------------------------
     Show/Hide + Generate + Copy + a live minimum-length meter — one
     implementation shared by the Add-user and Change-password modals
     (no copy-paste between modals). */

  function generatePassword() {
    /* 16 unambiguous characters ≈ 93 bits: crypto.getRandomValues
       with rejection sampling (no modulo bias); Math.random fallback
       for the rare browser without window.crypto */
    const length = 16;
    const limit = PASS_ALPHABET.length;
    let next;
    if (window.crypto && window.crypto.getRandomValues) {
      const buf = new Uint8Array(1);
      const cap = Math.floor(256 / limit) * limit;
      next = () => {
        let value = 0;
        do {
          window.crypto.getRandomValues(buf);
          value = buf[0];
        } while (value >= cap);
        return value % limit;
      };
    } else {
      next = () => Math.floor(Math.random() * limit);
    }
    let password = "";
    for (let i = 0; i < length; i += 1) password += PASS_ALPHABET.charAt(next());
    return password;
  }

  function passwordRow(prefix, labelHtml, hintKey) {
    /* One password field + the three controls; `prefix` namespaces
       the ids ("au" in Add user, "up" in Change password). */
    return (
      "<div class='field'><label class='field-label' for='" + prefix + "-pass'>" +
      labelHtml + "</label>" +
      "<div class='row' style='gap:8px;flex-wrap:wrap'>" +
      "<input class='input' id='" + prefix + "-pass' type='password' placeholder='" +
      UI.esc(window.t("users.add-modal.password-ph")) +
      "' maxlength='256' autocomplete='new-password' style='flex:1;min-width:180px'>" +
      "<button class='btn btn-sm btn-secondary' id='" + prefix + "-pass-toggle' type='button' aria-label='" +
      UI.esc(window.t("users.pass.show")) + "'>" + UI.esc(window.t("users.pass.show")) + "</button>" +
      "<button class='btn btn-sm btn-secondary' id='" + prefix + "-pass-gen' type='button'>" +
      UI.esc(window.t("users.pass.generate")) + "</button>" +
      "<button class='btn btn-sm btn-secondary' id='" + prefix + "-pass-copy' type='button'>" +
      UI.esc(window.t("users.pass.copy")) + "</button></div>" +
      "<span class='field-hint' id='" + prefix + "-pass-meter'>" +
      window.t("users.pass.min-length") + "</span>" +
      "<span class='field-hint'>" + window.t(hintKey) + "</span></div>"
    );
  }

  function syncMeter(prefix) {
    const input = document.getElementById(prefix + "-pass");
    const meter = document.getElementById(prefix + "-pass-meter");
    if (!input || !meter) return;
    meter.textContent = window.t(input.value.length >= MIN_PASS_LEN
      ? "users.pass.length-ok" : "users.pass.min-length");
  }

  function wirePassControls(prefix) {
    /* Call right after UI.openModal — the body is in the DOM by then */
    const input = document.getElementById(prefix + "-pass");
    if (!input) return;
    const toggle = document.getElementById(prefix + "-pass-toggle");
    const gen = document.getElementById(prefix + "-pass-gen");
    const copy = document.getElementById(prefix + "-pass-copy");

    const reveal = (show) => {
      input.type = show ? "text" : "password";
      if (!toggle) return;
      const label = window.t(show ? "users.pass.hide" : "users.pass.show");
      toggle.textContent = label;
      toggle.setAttribute("aria-label", label);
      toggle.setAttribute("title", label);
    };

    if (toggle) toggle.addEventListener("click", () => {
      reveal(input.type === "password");
      input.focus();
    });
    if (gen) gen.addEventListener("click", () => {
      input.value = generatePassword();
      reveal(true); /* the generated password is shown at once */
      syncMeter(prefix);
      input.focus();
    });
    if (copy) copy.addEventListener("click", () => {
      if (!input.value) { input.focus(); return; }
      UI.copyText(input.value, window.t("users.pass.copied"));
    });
    input.addEventListener("input", () => syncMeter(prefix));
  }

  function passTooShort(prefix) {
    const input = document.getElementById(prefix + "-pass");
    return Boolean(input && input.value.length < MIN_PASS_LEN);
  }

  /* --- table ------------------------------------------------------------- */

  async function renderUsers() {
    const token = ++renderToken;
    const box = $("#users-content");
    box.innerHTML = "";
    box.appendChild(UI.skeleton(6));

    let items;
    try {
      const data = await window.API.api("/v1/users");
      items = data.items;
    } catch (e) {
      if (token !== renderToken) return;
      box.innerHTML = emptyHtml(window.t("common.load-failed-title"),
        window.t("users.fail-text"));
      return;
    }
    if (token !== renderToken) return; /* a newer render owns the DOM now */

    const rows = items.map((u) => {
      const name = u.display_name || "";
      const actions =
        '<button class="btn btn-sm btn-secondary" data-edit="' + UI.esc(u.id) + '" type="button">' + window.t("users.action.edit") + "</button>" +
        '<button class="btn btn-sm btn-secondary" data-pass="' + UI.esc(u.id) + '" type="button">' + window.t("users.action.password") + "</button>" +
        (u.status === "active"
          ? '<button class="btn btn-sm btn-secondary" data-disable="' + UI.esc(u.id) + '" type="button">' + window.t("users.action.disable") + "</button>"
          : '<button class="btn btn-sm btn-secondary" data-enable="' + UI.esc(u.id) + '" type="button">' + window.t("users.action.enable") + "</button>") +
        '<button class="btn btn-sm btn-danger" data-delete="' + UI.esc(u.id) + '" type="button">' + window.t("users.action.delete") + "</button>";
      return (
        "<tr" + (u.status !== "active" ? ' style="opacity:0.65"' : "") + ">" +
        "<td><div class='table-label'><span class='label-text'>" + UI.esc(u.username) +
        "</span><span class='label-id'>" + UI.esc(u.id) + "</span></div></td>" +
        "<td>" + (name ? UI.esc(name) : '<span class="muted">—</span>') + "</td>" +
        "<td>" + statusChip(u.status) + " " + lockedBadge(u) + "</td>" +
        "<td class='num'>" + UI.fmtInt(u.keys_count) + "</td>" +
        "<td class='num'>" + UI.fmtInt(u.spent_in) + "</td>" +
        "<td class='num'>" + UI.fmtInt(u.spent_out) + "</td>" +
        "<td class='nowrap muted'>" + UI.fmtDate(u.created_at) + "</td>" +
        "<td class='nowrap muted'>" + UI.fmtDate(u.last_seen) + "</td>" +
        "<td class='actions'>" + actions + "</td></tr>"
      );
    }).join("");

    box.innerHTML =
      '<div class="stack">' +
      '<div class="table-wrap"><table class="table"><thead><tr>' +
      "<th>" + window.t("users.table.username") + "</th><th>" + window.t("users.table.display") +
      "</th><th>" + window.t("users.table.status") + "</th><th class='num'>" + window.t("users.table.keys") + "</th>" +
      "<th class='num'>" + window.t("users.table.spent-in") + "</th><th class='num'>" +
      window.t("users.table.spent-out") + "</th><th>" + window.t("users.table.created") + "</th>" +
      "<th>" + window.t("users.table.last-seen") + "</th>" +
      "<th class='actions'>" + window.t("users.table.actions") + "</th></tr></thead><tbody>" +
      (rows || "") + "</tbody></table>" +
      (items.length === 0
        ? emptyHtml(window.t("users.empty-title"), window.t("users.empty-text"))
        : "") +
      "</div>" +
      '<p class="muted" style="margin:0;font-size:var(--fs-small)">' +
      window.t("users.note") + "</p>" +
      "</div>";

    box.querySelectorAll("[data-edit]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const user = items.find((u) => u.id === btn.dataset.edit);
        openEditModal(user);
      })
    );

    box.querySelectorAll("[data-pass]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const user = items.find((u) => u.id === btn.dataset.pass);
        openPasswordModal(user);
      })
    );

    box.querySelectorAll("[data-disable]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const user = items.find((u) => u.id === btn.dataset.disable);
        UI.confirm({
          title: window.t("users.disable.title"),
          message: window.t("users.disable.text", { name: user.username }),
          confirmLabel: window.t("users.action.disable"),
          danger: true,
          onConfirm: async () => {
            try {
              await window.API.api("/v1/users/" + user.id + "/disable", { method: "POST" });
              UI.toast(window.t("users.toast.disabled", { name: user.username }));
            } catch (e) { /* toast already shown by api() */ }
            renderUsers();
          },
        });
      })
    );

    box.querySelectorAll("[data-enable]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const user = items.find((u) => u.id === btn.dataset.enable);
        UI.confirm({
          title: window.t("users.enable.title"),
          message: window.t("users.enable.text", { name: user.username }),
          confirmLabel: window.t("users.action.enable"),
          onConfirm: async () => {
            try {
              await window.API.api("/v1/users/" + user.id + "/enable", { method: "POST" });
              UI.toast(window.t("users.toast.enabled", { name: user.username }));
            } catch (e) { /* toast already shown by api() */ }
            renderUsers();
          },
        });
      })
    );

    box.querySelectorAll("[data-delete]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const user = items.find((u) => u.id === btn.dataset.delete);
        openDeleteModal(user);
      })
    );
  }

  /* --- modals --------------------------------------------------------------- */

  function openAddUserModal() {
    const body = UI.html(
      "<div class='stack' style='gap:12px'>" +
      "<div class='field'><label class='field-label' for='au-username'>" + window.t("users.add-modal.username") + "</label>" +
      "<input class='input' id='au-username' placeholder='" + UI.esc(window.t("users.add-modal.username-ph")) + "' maxlength='32' autocomplete='off'>" +
      "<span class='field-hint'>" + window.t("users.add-modal.username-hint") + "</span></div>" +
      "<div class='field'><label class='field-label' for='au-display'>" + window.t("users.add-modal.display") + "</label>" +
      "<input class='input' id='au-display' placeholder='" + UI.esc(window.t("users.add-modal.display-ph")) + "' maxlength='64'>" +
      "<span class='field-hint'>" + window.t("users.add-modal.display-hint") + "</span></div>" +
      passwordRow("au", window.t("users.add-modal.password"),
        "users.add-modal.password-hint") +
      "<div class='callout callout-info'><i class='ico ico-book' aria-hidden='true'></i>" +
      "<p class='callout-text'>" + window.t("users.add-modal.callout") + "</p></div></div>"
    );

    UI.openModal({
      title: window.t("users.add-modal.title"),
      body,
      buttons: [
        { label: window.t("common.cancel") },
        {
          label: window.t("users.add-modal.create"),
          kind: "btn-primary",
          onClick: async () => {
            const username = $("#au-username").value.trim();
            const displayName = $("#au-display").value.trim();
            const password = $("#au-pass").value;
            if (!username) {
              UI.toast(window.t("users.add-modal.username-required"), "warn");
              return;
            }
            if (!password) {
              UI.toast(window.t("users.add-modal.password-required"), "warn");
              return;
            }
            if (passTooShort("au")) {
              UI.toast(window.t("users.pass.too-short"), "warn");
              return;
            }
            const createBody = { username: username, password: password };
            if (displayName) createBody.display_name = displayName;
            try {
              const data = await window.API.api("/v1/users", { method: "POST", body: createBody });
              UI.toast(window.t("users.toast.created", { name: data.username }));
              UI.closeModal();
              renderUsers();
            } catch (e) { /* toast already shown by api() */ }
          },
        },
      ],
    });
    wirePassControls("au");
  }

  function openPasswordModal(user) {
    const body = UI.html(
      "<div class='stack' style='gap:12px'>" +
      passwordRow("up",
        UI.esc(window.t("users.pass-modal.label", { name: user.username })),
        "users.pass-modal.hint") +
      "</div>"
    );

    UI.openModal({
      title: window.t("users.pass-modal.title"),
      body,
      buttons: [
        { label: window.t("common.cancel") },
        {
          label: window.t("users.pass-modal.set"),
          kind: "btn-primary",
          onClick: async () => {
            const password = $("#up-pass").value;
            if (!password) {
              UI.toast(window.t("users.pass-modal.required"), "warn");
              return;
            }
            if (passTooShort("up")) {
              UI.toast(window.t("users.pass.too-short"), "warn");
              return;
            }
            try {
              await window.API.api("/v1/users/" + user.id + "/password",
                { method: "POST", body: { new_password: password } });
              UI.toast(window.t("users.toast.password", { name: user.username }));
              UI.closeModal();
            } catch (e) { /* toast already shown by api() */ }
          },
        },
      ],
    });
    wirePassControls("up");
  }

  /* rename the display name without touching the password or
     the user's keys. The server route is PATCH /v1/users/{id};
     if it fails, api() honestly toasts the error. */
  function openEditModal(user) {
    const body = UI.html(
      "<div class='stack' style='gap:12px'>" +
      "<div class='field'><label class='field-label' for='ue-display'>" +
      UI.esc(window.t("users.edit-modal.label", { name: user.username })) + "</label>" +
      "<input class='input' id='ue-display' placeholder='" +
      UI.esc(window.t("users.add-modal.display-ph")) +
      "' maxlength='64' value='" + UI.esc(user.display_name || "") + "'>" +
      "<span class='field-hint'>" + window.t("users.add-modal.display-hint") + "</span>" +
      "<span class='field-hint'>" + window.t("users.edit-modal.scope") + "</span></div></div>"
    );

    UI.openModal({
      title: window.t("users.edit-modal.title"),
      body,
      buttons: [
        { label: window.t("common.cancel") },
        {
          label: window.t("users.edit-modal.save"),
          kind: "btn-primary",
          onClick: async () => {
            const displayName = $("#ue-display").value.trim();
            try {
              const data = await window.API.api("/v1/users/" + user.id,
                { method: "PATCH", body: { display_name: displayName } });
              UI.toast(window.t("users.toast.updated",
                { name: (data && data.username) || user.username }));
              UI.closeModal();
              renderUsers();
            } catch (e) { /* toast already shown by api() */ }
          },
        },
      ],
    });
    document.getElementById("ue-display").focus();
  }

  function openDeleteModal(user) {
    const liveKeys = user.keys_count || 0;
    const needsGate = liveKeys > 0 && user.status === "active";

    /* the archive_keys gate: an ACTIVE user with live keys
       is deleted only when the keys are archived first; a disabled user
       needs no flag. Usage history is kept either way (pin). */
    const gateBlock = liveKeys > 0
      ? "<div class='row' style='gap:12px;align-items:center'>" +
        "<label class='switch'><input type='checkbox' id='ud-archive'" +
        (needsGate ? " checked" : "") + ">" +
        "<span class='switch-track'></span></label>" +
        "<div class='field-hint' style='flex:1'>" +
        UI.esc(window.t("users.delete.gate", { n: UI.fmtInt(liveKeys) })) +
        "</div></div>"
      : "";

    const body = UI.html(
      "<div class='stack' style='gap:12px'>" +
      "<p class='modal-text'>" + window.t("users.delete.text", { name: UI.esc(user.username) }) +
      "</p>" +
      gateBlock +
      (liveKeys > 0
        ? "<div class='callout callout-warn'><i class='ico ico-warn' aria-hidden='true'></i>" +
          "<p class='callout-text'>" + UI.esc(window.t("users.delete.warn-keys", { n: UI.fmtInt(liveKeys) })) + "</p></div>"
        : "<div class='callout callout-info'><i class='ico ico-book' aria-hidden='true'></i>" +
          "<p class='callout-text'>" + window.t("users.delete.info-nokeys") + "</p></div>") +
      "</div>"
    );

    UI.openModal({
      title: window.t("users.delete.title"),
      body,
      buttons: [
        { label: window.t("common.cancel") },
        {
          label: window.t("users.delete.button"),
          kind: "btn-danger btn-secondary",
          onClick: async () => {
            const archiveBox = $("#ud-archive");
            const archiveKeys = Boolean(archiveBox && archiveBox.checked);
            try {
              const result = await window.API.api("/v1/users/" + user.id + "/delete",
                { method: "POST", body: { archive_keys: archiveKeys } });
              UI.toast(result.keys_archived
                ? window.t("users.toast.deleted-keys",
                    { name: user.username, n: result.keys_archived })
                : window.t("users.toast.deleted", { name: user.username }));
              UI.closeModal();
              renderUsers();
            } catch (e) { /* toast already shown by api() */ }
          },
        },
      ],
    });
  }

  /* --- wiring --------------------------------------------------------------- */

  function bindStatic() {
    const btn = $("#btn-add-user");
    if (btn) btn.addEventListener("click", openAddUserModal);
  }

  window.PAGES.renderUsers = renderUsers;
  window.PAGES.bindUsers = bindStatic;
})();
