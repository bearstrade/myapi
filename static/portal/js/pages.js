/* ============================================================
   myapi user portal — page renderers (read-only).
   Live-data adaptation of the approved mock (docs/design/mock-user,
): My keys = user card + own keys WITHOUT any actions;
   My usage = period presets + own-key filter, SVG chart, facts
   table with server-side pagination and a total row; Help = the
   portal user documentation. No providers/settings
   blocks anywhere; provider identity never reaches this code.
   ============================================================ */

window.PPORTAL_PAGES = (function () {
  "use strict";

  const UI = window.UI;
  const CHART = window.CHART;
  const PORTAL = window.PORTAL;

  const PAGE_SIZE = 10;

  const $ = (sel) => document.querySelector(sel);

  /* --- shared bits ---------------------------------------------------------- */

  const statusChip = (status) =>
    '<span class="chip chip-' + UI.esc(status) + '"><span class="dot"></span>' +
    UI.esc(window.t("keys.status." + status)) + "</span>";

  function emptyHtml(title, text, icon) {
    return (
      '<div class="empty"><i class="ico ' + (icon || "ico-usage") + '" aria-hidden="true"></i>' +
      '<div class="empty-title">' + UI.esc(title) + "</div>" +
      '<p class="empty-text">' + UI.esc(text) + "</p></div>"
    );
  }

  function progressHtml(spent, limit) {
    if (limit === null) {
      return '<span class="muted">' + window.t("common.no-limit") + "</span>";
    }
    const pct = limit > 0 ? Math.min(100, Math.round((spent / limit) * 100)) : 100;
    const cls = pct >= 90 ? " danger" : pct >= 70 ? " warn" : "";
    /* compact one-line cell (number over the bar; the full
       "spent / limit (pct)" rides in the title) */
    const tip = UI.esc(UI.fmtInt(spent) + " / " + UI.fmtInt(limit) +
      " (" + pct + "%)");
    return (
      '<div class="progress" title="' + tip + '"><div class="progress-track">' +
      '<div class="progress-fill' + cls + '" style="width:' + pct + '%"></div></div>' +
      '<div class="progress-label"><span>' + UI.fmtCompact(spent) + "</span>" +
      '<span class="pl-limit">' + UI.fmtCompact(limit) + " · " + pct + "%</span></div></div>"
    );
  }

  const fmtLimit = (value) => (value === null ? "—" : UI.fmtInt(value));

  /* ================= My keys ================= */

  /* the collapsible playground panel state */
  const pgState = { open: false, model: "", busy: false };

  function renderKeys() {
    const box = $("#keys-content");
    const me = PORTAL.state.me || {};
    const keys = PORTAL.state.keys || [];
    const name = me.display_name || me.username || "User";

    /* user card: who is signed in, role viewer — managed by the admin;
       the display name is the headline (large), the login
       rides under it */
    const userCard =
      '<div class="card user-card">' +
      '<div class="avatar" aria-hidden="true">' + UI.esc(name.charAt(0).toUpperCase()) + "</div>" +
      '<div class="who"><div class="u-name">' + UI.esc(name) +
      ' <span class="chip chip-viewer"><span class="dot"></span>' + window.t("portal.keys.viewer") + "</span></div>" +
      '<div class="u-login">' + UI.esc(window.t("portal.keys.login", { name: me.username || "" })) + "</div></div>" +
      '<div class="u-meta">' + window.t("portal.keys.user-meta") + "</div></div>";

    const rows = keys
      .map((k) => {
        const dim = k.status !== "active" ? ' style="opacity:0.55"' : "";
        const remTip = ' title="' + UI.esc(
          UI.fmtInt(k.remaining_in) + " / " + UI.fmtInt(k.remaining_out)) + '"';
        /* frozen: dimmed row + a small "frozen by admin" note chip;
           the id anchor is what the summary plaque scrolls to */
        const chips = '<div class="chip-stack">' + statusChip(k.status) +
          (k.status === "frozen"
            ? '<span class="chip-note"><i class="ico ico-clock" aria-hidden="true"></i>' +
              window.t("portal.keys.frozen-note") + "</span>"
            : "") + "</div>";
        return (
          "<tr" + dim + ' id="key-row-' + UI.esc(k.id) + '"><td><div class="table-label"><span class="label-text">' + UI.esc(k.label) +
          "</span><span class='label-mask'>" + UI.esc(k.secret_mask) + "</span></div></td>" +
          "<td>" + chips + "</td>" +
          "<td class='num'>" + fmtLimit(k.limit_in) + "</td>" +
          "<td class='num'>" + fmtLimit(k.limit_out) + "</td>" +
          "<td class='cell-progress'>" + progressHtml(k.spent_in, k.limit_in) + "</td>" +
          "<td class='cell-progress'>" + progressHtml(k.spent_out, k.limit_out) + "</td>" +
          "<td class='num dim'" + remTip + ">" + UI.fmtCompact(k.remaining_in) + " / " +
          UI.fmtCompact(k.remaining_out) + "</td>" +
          "<td class='nowrap cell-date muted' title=\"" + UI.esc(k.created_at || "") + "\">" +
          UI.fmtShortDate(k.created_at) + "</td></tr>"
        );
      })
      .join("");

    box.innerHTML =
      '<div class="stack">' +
      userCard +
      '<div id="keys-summary-slot"></div>' +
      '<div class="table-wrap"><table class="table keys-table"><thead><tr>' +
      "<th>" + window.t("table.key") + "</th><th>" + window.t("keys.table.status") + "</th><th class='num'>" +
      window.t("keys.table.limit-in") + "</th><th class='num'>" + window.t("keys.table.limit-out") + "</th>" +
      "<th>" + window.t("keys.table.spent-in") + "</th><th>" + window.t("keys.table.spent-out") +
      "</th><th class='num'>" + window.t("keys.table.left") + "</th>" +
      "<th>" + window.t("keys.table.created") + "</th></tr></thead><tbody>" +
      (rows || "") + "</tbody></table>" +
      (keys.length === 0
        ? emptyHtml(window.t("portal.keys.empty-title"),
            window.t("portal.keys.empty-text"), "ico-keys")
        : "") +
      "</div>" +
      playgroundHtml(keys) +
      '<p class="muted" style="margin:0;font-size:var(--fs-small)">' +
      window.t("portal.keys.note") + "</p>" +
      "</div>";

    wirePlayground(box, keys);
    loadSummary();  /* the preview card fills its slot async */
  }

  /* ================= Summary preview card ============================= */

  async function loadSummary() {
    const slot = $("#keys-summary-slot");
    if (!slot) return;
    let data;
    try {
      data = await PORTAL.api("/portal/summary");
    } catch (e) {
      return; /* toasted already; the page works without the card */
    }
    if (!slot.isConnected) return;  /* the page re-rendered meanwhile */

    const limits = data.limits || [];
    const frozenIds = data.frozen_keys || [];

    const limitBars = limits.length
      ? limits.map((l) => {
          const pct = l.limit > 0
            ? Math.min(100, Math.round((l.spent / l.limit) * 100)) : 100;
          const cls = pct >= 90 ? " danger" : pct >= 70 ? " warn" : "";
          return (
            '<div class="pg-limit-row">' +
            '<span class="pg-limit-label">' + UI.esc(l.label || l.key_id) +
            ' <span class="muted">· ' + UI.esc(l.side) + "</span></span>" +
            '<div class="progress" title="' + UI.esc(UI.fmtInt(l.spent) + " / " +
              UI.fmtInt(l.limit) + " (" + pct + "%)") + '">' +
            '<div class="progress-track">' +
            '<div class="progress-fill' + cls + '" style="width:' + pct + '%"></div></div>' +
            '<div class="progress-label"><span>' + UI.fmtCompact(l.spent) +
            "</span><span>" + UI.fmtCompact(l.limit) + " · " + pct + "%</span></div></div></div>"
          );
        }).join("")
      : '<p class="muted" style="margin:0">' +
        window.t("portal.summary.no-limits") + "</p>";

    const frozenHtml = frozenIds.length
      ? '<div class="pg-frozen-note" role="note">' +
        '<i class="ico ico-clock ico-sm" aria-hidden="true"></i>' +
        "<span>" + window.t("portal.summary.frozen", { n: frozenIds.length }) +
        "</span></div>"
      : "";

    slot.innerHTML =
      '<div class="card summary-card"><div class="card-head">' +
      '<h2 class="card-title">' + window.t("portal.summary.title") + "</h2>" +
      '<span class="card-hint">' + window.t("portal.summary.limits-hint") + "</span></div>" +
      '<div class="pg-month">' +
      window.t("portal.summary.month",
        { in: UI.fmtInt(data.month.tokens_in), out: UI.fmtInt(data.month.tokens_out) }) +
      "</div>" +
      '<h3 class="pg-sub-title">' + window.t("portal.summary.limits-title") + "</h3>" +
      limitBars + frozenHtml + "</div>";

    /* the plaque jumps to the first frozen row and highlights it */
    const note = slot.querySelector(".pg-frozen-note");
    if (note) {
      note.style.cursor = "pointer";
      note.setAttribute("tabindex", "0");
      note.setAttribute("role", "link");
      note.title = window.t("portal.summary.frozen-hint");
      const jump = () => {
        const row = document.getElementById("key-row-" + frozenIds[0]);
        if (!row) return;
        row.scrollIntoView({ block: "center", behavior: "smooth" });
        row.classList.add("row-flash");
        setTimeout(() => row.classList.remove("row-flash"), 1600);
      };
      note.addEventListener("click", jump);
      note.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); jump(); }
      });
    }
  }

  /* ================= Playground ============================= */

  /* the model pool: models allowed on the user's ACTIVE keys */
  function playgroundModels(keys) {
    const pool = new Set();
    (keys || []).forEach((k) => {
      if (k.status !== "active") return;
      if (Array.isArray(k.allowed_models) && k.allowed_models.length) {
        k.allowed_models.forEach((m) => pool.add(m));
      }
    });
    return Array.from(pool).sort();
  }

  function playgroundHtml(keys) {
    const models = playgroundModels(keys);
    return (
      '<div class="card pg-card' + (pgState.open ? " open" : "") + '">' +
      '<button class="pg-head" id="pg-toggle" type="button"' +
      ' aria-expanded="' + (pgState.open ? "true" : "false") + '">' +
      '<span class="pg-head-text"><span class="pg-head-title">' + window.t("portal.pg.title") + "</span>" +
      '<span class="pg-head-hint">' + window.t("portal.pg.hint") + "</span></span>" +
      '<i class="ico ico-chevron" aria-hidden="true"></i></button>' +
      '<div class="pg-body">' +
      '<div class="pg-controls">' +
      '<span class="filter-label">' + window.t("portal.pg.model") + "</span>" +
      '<span id="pg-model-slot"></span>' +
      "</div>" +
      (models.length === 0
        ? '<p class="muted" style="margin:6px 0 0">' + window.t("portal.pg.no-models") + "</p>"
        : "") +
      '<label class="field-label" for="pg-prompt" style="display:block;margin:12px 0 6px">' +
      window.t("portal.pg.prompt") + "</label>" +
      '<textarea class="input pg-prompt" id="pg-prompt" rows="3" maxlength="2000"' +
      (models.length === 0 ? " disabled" : "") + "></textarea>" +
      '<div class="pg-actions">' +
      '<button class="btn btn-primary" id="pg-send" type="button"' +
      (models.length === 0 ? " disabled" : "") + ">" + window.t("portal.pg.send") + "</button>" +
      '<span class="pg-note muted">' + window.t("portal.pg.note") + "</span></div>" +
      '<div class="pg-result" id="pg-result" hidden></div>' +
      "</div></div>"
    );
  }

  function wirePlayground(box, keys) {
    const models = playgroundModels(keys);
    const toggle = box.querySelector("#pg-toggle");
    const card = toggle ? toggle.closest(".pg-card") : null;
    if (toggle && card) {
      toggle.addEventListener("click", () => {
        pgState.open = !pgState.open;
        card.classList.toggle("open", pgState.open);
        toggle.setAttribute("aria-expanded", String(pgState.open));
      });
    }
    if (!models.length) return;

    if (!pgState.model || models.indexOf(pgState.model) === -1) {
      pgState.model = models[0];
    }
    const modelSlot = box.querySelector("#pg-model-slot");
    if (modelSlot) {
      modelSlot.appendChild(UI.dropdown({
        items: models.map((m) => ({ value: m, label: m })),
        value: pgState.model,
        onChange: (v) => { pgState.model = v; },
      }));
    }

    const sendBtn = box.querySelector("#pg-send");
    const promptEl = box.querySelector("#pg-prompt");
    const resultEl = box.querySelector("#pg-result");
    if (!sendBtn || !promptEl) return;
    sendBtn.addEventListener("click", async () => {
      if (pgState.busy) return;
      const prompt = promptEl.value.trim();
      if (!prompt) { promptEl.focus(); return; }
      pgState.busy = true;
      sendBtn.disabled = true;
      sendBtn.textContent = window.t("portal.pg.sending");
      resultEl.hidden = false;
      resultEl.innerHTML =
        '<div class="pg-answer muted">' + UI.esc(window.t("portal.pg.sending")) + "</div>";
      try {
        const data = await PORTAL.api("/portal/playground", {
          method: "POST",
          body: { model: pgState.model, prompt: prompt },
        });
        resultEl.innerHTML =
          '<div class="pg-answer-label">' + window.t("portal.pg.answer") +
          ' <span class="muted mono">' + UI.esc(data.model) + "</span></div>" +
          '<div class="pg-answer">' +
          UI.esc(data.text || window.t("portal.pg.empty-answer")) + "</div>" +
          '<div class="pg-spent muted">' + window.t("portal.pg.spent",
            { in: UI.fmtInt(data.tokens.in), out: UI.fmtInt(data.tokens.out),
              mask: data.key_mask }) + "</div>";
        /* the key's spent counters moved — refresh keys + summary */
        PORTAL.state.keys = null;
        try { await PORTAL.ensureKeys(); } catch (e) { /* 401 leaves */ }
        loadSummary();
      } catch (e) {
        if (e.code === "playground_rate_limited") {
          resultEl.innerHTML =
            '<div class="pg-answer muted">' + UI.esc(window.t("portal.pg.rate")) + "</div>";
        } else {
          resultEl.hidden = true;  /* the toast already said it */
        }
      } finally {
        pgState.busy = false;
        sendBtn.disabled = false;
        sendBtn.textContent = window.t("portal.pg.send");
      }
    });
  }

  /* ================= My usage ================= */

  const usageState = { days: 14, keyId: "", offset: 0 };

  /* local date N days back as YYYY-MM-DD (the server filters by day) */
  function dateFromDaysBack(daysBack) {
    const d = new Date();
    d.setDate(d.getDate() - (daysBack - 1));
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return d.getFullYear() + "-" + m + "-" + day;
  }

  async function renderUsage() {
    const box = $("#usage-content");
    box.innerHTML = "";
    box.appendChild(UI.skeleton(6));

    let keys;
    try {
      keys = await PORTAL.ensureKeys();
    } catch (e) {
      return; /* 401/403 already left for login; API errors toasted */
    }

    const params = new URLSearchParams();
    params.set("from", dateFromDaysBack(usageState.days));
    params.set("group_by", "day");
    params.set("limit", String(PAGE_SIZE));
    params.set("offset", String(usageState.offset));
    if (usageState.keyId) params.set("key_id", usageState.keyId);

    let data;
    try {
      data = await PORTAL.api("/portal/usage?" + params.toString());
    } catch (e) {
      return;
    }

    const facts = data.items;
    const daily = (data.days || []).map((d) =>
      ({ day: d.date, in: d.tokens_in, out: d.tokens_out }));
    const totals = data.totals;

    /* key filter: ONLY the user's own keys — that is the whole pool */
    const keyItems = [{ value: "", label: window.t("portal.usage.all-keys") }].concat(
      keys.map((k) => ({ value: k.id, label: k.label }))
    );

    const pages = Math.max(Math.ceil(data.total / PAGE_SIZE), 1);
    if (usageState.offset >= data.total && usageState.offset > 0) {
      usageState.offset = (pages - 1) * PAGE_SIZE;
      return renderUsage();
    }

    const hasData = data.total > 0;

    const trs = facts
      .map((f) => (
        "<tr><td class='nowrap muted'>" + UI.fmtDateTime(f.created_at) + "</td>" +
        "<td>" + UI.esc(f.key_label || "—") + "</td>" +
        "<td class='mono'>" + UI.esc(f.model) + "</td>" +
        "<td class='num'>" + UI.fmtInt(f.tokens_in) + "</td>" +
        "<td class='num'>" + UI.fmtInt(f.tokens_out) + "</td>" +
        "<td class='num dim'>" + UI.fmtInt(f.cache_read) + "</td></tr>"
      ))
      .join("");

    const pagerHtml =
      '<div class="pager"><span class="pager-info">' + window.t("usage.pager-info", {
        total: data.total,
        page: pages === 0 ? 0 : Math.floor(usageState.offset / PAGE_SIZE) + 1,
        pages: pages }) +
      "</span><div class='pager-btns'>" +
      '<button class="pager-btn" data-pg="prev" type="button"' +
      (usageState.offset === 0 ? " disabled" : "") + ">" + window.t("usage.pager-prev") + "</button>" +
      '<button class="pager-btn" data-pg="next" type="button"' +
      (usageState.offset + PAGE_SIZE >= data.total ? " disabled" : "") + ">" + window.t("usage.pager-next") + "</button>" +
      "</div></div>";

    box.innerHTML =
      '<div class="usage-panel">' +
      '<div class="filter-bar" id="usage-filters"></div>' +
      '<div class="card chart-card"><div class="card-head"><h2 class="card-title">' + window.t("usage.chart") + "</h2>" +
      '<div class="legend"><span><span class="swatch in"></span>' + window.t("dash.in") + "</span><span><span class='swatch out'></span>" +
      window.t("dash.out") + "</span></div>" +
      '<span class="card-hint">' + window.t("portal.usage.chart-hint") + "</span></div>" +
      '<div class="chart-box" id="usage-chart">' +
      (hasData ? "" : emptyHtml(window.t("portal.usage.empty-chart-title"),
        window.t("portal.usage.empty-chart-text"))) +
      "</div></div>" +
      '<div class="card" style="padding:0"><div class="card-head" style="padding:var(--pad-card) var(--pad-card) 0">' +
      '<h2 class="card-title">' + window.t("usage.facts") + "</h2>" +
      '<span class="card-hint">' + window.t("portal.usage.facts-hint") + "</span></div>" +
      '<div class="table-wrap" style="border:0;border-radius:0"><table class="table"><thead><tr>' +
      "<th>" + window.t("table.time") + "</th><th>" + window.t("table.key") + "</th><th>" + window.t("table.model") +
      "</th><th class='num'>" + window.t("table.in") + "</th><th class='num'>" + window.t("table.out") + "</th>" +
      "<th class='num'>" + window.t("usage.table.cache-read") + "</th></tr></thead><tbody>" +
      (trs || "") + "</tbody>" +
      (hasData
        ? "<tfoot><tr><td colspan='3'>" + window.t("portal.usage.total", { n: UI.fmtInt(totals.requests) }) + "</td>" +
          "<td class='num'>" + UI.fmtInt(totals.tokens_in) +
          "</td><td class='num'>" + UI.fmtInt(totals.tokens_out) +
          "</td><td class='num'>" + UI.fmtInt(totals.cache_read) + "</td></tr></tfoot>"
        : "") +
      "</table>" +
      (hasData ? "" : emptyHtml(window.t("portal.usage.empty-title"),
        window.t("portal.usage.empty-text"))) +
      pagerHtml + "</div></div></div>";

    /* filters: period presets + own keys only */
    const fbar = box.querySelector("#usage-filters");
    const mk = (labelText, control) => {
      fbar.appendChild(UI.html("<span class='filter-label'>" + labelText + "</span>"));
      fbar.appendChild(control);
    };
    mk(window.t("usage.filter.period"), UI.dropdown({
      items: [
        { value: "7", label: window.t("usage.filter.days", { n: 7 }) },
        { value: "14", label: window.t("usage.filter.days", { n: 14 }) },
        { value: "30", label: window.t("usage.filter.days", { n: 30 }) },
        { value: "90", label: window.t("usage.filter.days", { n: 90 }) },
      ],
      value: String(usageState.days),
      onChange: (v) => { usageState.days = Number(v); usageState.offset = 0; renderUsage(); },
    }));
    mk(window.t("usage.filter.key"), UI.dropdown({
      items: keyItems, value: usageState.keyId,
      onChange: (v) => { usageState.keyId = v; usageState.offset = 0; renderUsage(); },
    }));

    /* Export: action dropdown on the same dropdown CSS as
       the admin Usage page — the CURRENT filters travel with the
       request; the server welds the user ownership filter on top */
    const exportQuery = { from: dateFromDaysBack(usageState.days) };
    if (usageState.keyId) exportQuery.key_id = usageState.keyId;
    const exportMenu = UI.html(
      '<div class="dropdown export-dd">' +
      '<button class="btn btn-secondary" type="button" aria-haspopup="listbox">' +
      window.t("portal.usage.export") +
      '<i class="ico ico-chevron ico-sm" aria-hidden="true"></i></button>' +
      '<div class="dropdown-menu" role="listbox">' +
      '<button class="dropdown-item" data-fmt="csv" type="button" role="option">' +
      '<i class="ico ico-check" aria-hidden="true"></i><span>' + window.t("portal.usage.export.csv") + "</span></button>" +
      '<button class="dropdown-item" data-fmt="json" type="button" role="option">' +
      '<i class="ico ico-check" aria-hidden="true"></i><span>' + window.t("portal.usage.export.json") + "</span></button>" +
      "</div></div>");
    const exportBtn = exportMenu.querySelector("button.btn");
    exportBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const wasOpen = exportMenu.classList.contains("open");
      document.querySelectorAll(".dropdown.open")
        .forEach((d) => d.classList.remove("open"));
      if (!wasOpen) exportMenu.classList.add("open");
    });
    exportMenu.querySelectorAll("[data-fmt]").forEach((item) =>
      item.addEventListener("click", () => {
        exportMenu.classList.remove("open");
        const fmt = item.dataset.fmt;
        /* preflight for the toast: same filters, 1-row page (the
           ownership filter is server-side, `total` is already ours) */
        const probeQuery = Object.assign({ limit: "1" }, exportQuery);
        PORTAL.api("/portal/usage?" + new URLSearchParams(probeQuery).toString())
          .then((probe) => {
            UI.toast(window.t("portal.usage.export.started",
              { rows: probe.total, fmt: fmt.toUpperCase() }), "info");
          })
          .catch(() => { /* best-effort toast only */ });
        window.location = "/portal/usage/export?" +
          new URLSearchParams(Object.assign({ format: fmt },
                                            exportQuery)).toString();
      })
    );
    fbar.appendChild(UI.html("<span class='filter-spacer'></span>"));
    fbar.appendChild(exportMenu);

    if (daily.length > 0) CHART.render($("#usage-chart"), daily);

    box.querySelectorAll("[data-pg]").forEach((btn) =>
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        usageState.offset += btn.dataset.pg === "next" ? PAGE_SIZE : -PAGE_SIZE;
        renderUsage();
      })
    );
  }

  /* ================= Help (the portal user documentation) ============================ */

  function renderHelp() {
    const box = $("#help-content");

    box.innerHTML =
      '<div class="help-grid">' +

      '<div class="card"><div class="card-head">' +
      '<i class="ico ico-book ico-lg" style="color:var(--accent)" aria-hidden="true"></i>' +
      '<h2 class="card-title">' + window.t("help.what-title") + "</h2></div>" +
      '<p class="about-p">' + window.t("help.what-p1") + "</p>" +
      '<p class="about-p">' + window.t("help.what-p2") + "</p></div>" +

      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("help.using-title") + "</h2></div>" +
      '<p class="about-p">' + window.t("help.using-p1") + "</p>" +
      '<code class="about-code-block">' + UI.esc(window.t("help.using-code")) + "</code>" +
      '<p class="about-p" style="margin-top:10px">' + window.t("help.using-p2") + "</p></div>" +

      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("help.statuses-title") + "</h2></div>" +
      "<ul class='about-list'>" +
      "<li>" + window.t("help.statuses.active") + "</li>" +
      "<li>" + window.t("help.statuses.frozen") + "</li>" +
      "<li>" + window.t("help.statuses.revoked") + "</li>" +
      "<li>" + window.t("help.statuses.archived") + "</li>" +
      "</ul></div>" +

      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("help.limits-title") + "</h2></div>" +
      '<p class="about-p">' + window.t("help.limits-p1") + "</p>" +
      '<p class="about-p">' + window.t("help.limits-p2") + "</p></div>" +

      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("help.export-title") + "</h2></div>" +
      '<p class="about-p">' + window.t("help.export-p1") + "</p></div>" +

      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("help.pg-title") + "</h2></div>" +
      '<p class="about-p">' + window.t("help.pg-p1") + "</p>" +
      '<p class="about-p">' + window.t("help.pg-p2") + "</p></div>" +

      '<div class="card" style="grid-column:1/-1"><div class="card-head">' +
      '<i class="ico ico-warn ico-lg" style="color:var(--warning)" aria-hidden="true"></i>' +
      '<h2 class="card-title">' + window.t("help.need-title") + "</h2></div>" +
      '<p class="about-p">' + window.t("help.need-p1") + "</p>" +
      '<p class="about-p muted">' + window.t("help.need-p2") + "</p></div>" +

      "</div>";
  }

  return { renderKeys, renderUsage, renderHelp };
})();
