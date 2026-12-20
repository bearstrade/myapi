/* ============================================================
   myapi UI — Usage page: filter bar (period preset or
   from/to date inputs inside a styled wrapper, key/provider/model
   custom dropdowns), SVG chart per day (stack/lines from
   Settings) over /v1/usage group_by=day, facts table with
   server-side pagination and a totals footer over the filtered
   set. Chart days come as-is: no zero-filled gaps (pinned).
   ============================================================ */

window.PAGES = window.PAGES || {};

(function () {
  "use strict";

  const UI = window.UI;
  const CHART = window.CHART;

  const usageFilter = { from: "", to: "", keyId: "", providerId: "", model: "", days: 14 };
  let usagePage = 0;
  let providersCache = [];
  let renderToken = 0; /* stale-render guard: only the latest render writes DOM */
  let defaultApplied = false; /* apply the default preset once on first entry */
  let customDates = false; /* true only after a MANUAL from/to edit (wins over the preset) */

  function isoDaysAgo(days) {
    const d = new Date();
    d.setUTCDate(d.getUTCDate() - days);
    return d.toISOString().slice(0, 10);
  }

  function emptyHtml(title, text, icon) {
    return '<div class="empty"><i class="ico ' + (icon || "ico-usage") +
      '" aria-hidden="true"></i><div class="empty-title">' + UI.esc(title) +
      "</div><p class='empty-text'>" + UI.esc(text) + "</p></div>";
  }

  function queryFromFilter() {
    const query = { group_by: "day", limit: String(UI.settings.pageSize),
                    offset: String(usagePage * UI.settings.pageSize) };
    if (usageFilter.from) query.from = usageFilter.from;
    if (usageFilter.to) query.to = usageFilter.to;
    if (usageFilter.keyId) query.key_id = usageFilter.keyId;
    if (usageFilter.providerId) query.provider_id = usageFilter.providerId;
    if (usageFilter.model) query.model = usageFilter.model;
    return query;
  }

  /* Export: download the CURRENT filtered set as CSV/JSON.
     window.location navigation is chosen over fetch+blob: the server
     sets Content-Disposition: attachment, so the browser saves the
     file while the page stays intact. The row count for the toast
     comes from a HEAD-less preflight — we reuse the SAME filters in a
     tiny /v1/usage?limit=1 call and read `total` (simpler than range
     requests; one extra lightweight request). */
  function exportQuery() {
    const query = {};
    if (usageFilter.from) query.from = usageFilter.from;
    if (usageFilter.to) query.to = usageFilter.to;
    if (usageFilter.keyId) query.key_id = usageFilter.keyId;
    if (usageFilter.providerId) query.provider_id = usageFilter.providerId;
    if (usageFilter.model) query.model = usageFilter.model;
    return query;
  }

  async function runExport(fmt) {
    let rows = null;
    try {
      /* preflight for the toast: same filters, 1-row page */
      const probe = await window.API.api(
        "/v1/usage?" + new URLSearchParams(
          Object.assign({ limit: "1" }, exportQuery())).toString());
      rows = probe.total;
    } catch (e) {
      /* preflight is best-effort: the download itself still runs */
    }
    window.location = "/v1/usage/export?" +
      new URLSearchParams(Object.assign({ format: fmt },
                                        exportQuery())).toString();
    if (rows !== null) {
      UI.toast(window.t("usage.export.started",
        { rows: rows, fmt: fmt.toUpperCase() }));
    }
  }

  async function renderUsage() {
    const token = ++renderToken;
    if (!defaultApplied) {
      /* first entry: the default 14-day preset applies immediately —
         from=today-13, to=today go into the inputs and the query;
         any manual from/to edit keeps priority over the preset */
      defaultApplied = true;
      usageFilter.from = isoDaysAgo(usageFilter.days - 1);
      usageFilter.to = isoDaysAgo(0);
    }
    const box = document.getElementById("usage-content");
    box.innerHTML = "";
    box.appendChild(UI.skeleton(7));

    let data, keys, providers;
    try {
      const results = await Promise.all([
        window.API.api("/v1/usage?" + new URLSearchParams(queryFromFilter()).toString()),
        window.API.api("/v1/keys"),
        window.API.api("/v1/providers"),
      ]);
      data = results[0];
      keys = results[1].items;
      providers = results[2].items;
    } catch (e) {
      if (token !== renderToken) return;
      box.innerHTML = emptyHtml(window.t("usage.fail-title"),
        window.t("usage.fail-text"));
      return;
    }
    if (token !== renderToken) return; /* a newer render owns the DOM now */
    providersCache = providers;

    const days = (data.days || []).map((d) => ({
      day: d.date, in: d.tokens_in, out: d.tokens_out }));
    const totals = data.totals;
    const hasData = data.total > 0;

    const pageSize = UI.settings.pageSize;
    const pages = Math.max(Math.ceil(data.total / pageSize), 1);
    if (usagePage >= pages) usagePage = pages - 1;

    const trs = data.items.map((f) =>
      "<tr><td class='nowrap muted'>" + UI.fmtDateTime(f.created_at) + "</td>" +
      "<td>" + UI.esc(f.key_label || "—") + "</td>" +
      "<td class='dim'>" + UI.esc(f.provider_name || "—") + "</td>" +
      "<td class='mono'>" + UI.esc(f.model) + "</td>" +
      "<td class='num'>" + UI.fmtInt(f.tokens_in) + "</td>" +
      "<td class='num'>" + UI.fmtInt(f.tokens_out) + "</td>" +
      "<td class='num dim'>" + UI.fmtInt(f.cache_read) + "</td></tr>"
    ).join("");

    const pagerHtml =
      '<div class="pager"><span class="pager-info">' + window.t("usage.pager-info",
        { total: data.total, page: usagePage + 1, pages: pages }) +
      "</span><div class='pager-btns'>" +
      '<button class="pager-btn" data-pg="prev" type="button"' +
      (usagePage === 0 ? " disabled" : "") + ">" + window.t("usage.pager-prev") + "</button>" +
      '<button class="pager-btn" data-pg="next" type="button"' +
      (usagePage >= pages - 1 ? " disabled" : "") + ">" + window.t("usage.pager-next") + "</button>" +
      "</div></div>";

    box.innerHTML =
      '<div class="usage-panel">' +
      '<div class="filter-bar" id="usage-filters"></div>' +
      '<div class="card chart-card"><div class="card-head"><h2 class="card-title">' +
      window.t("usage.chart") + "</h2>" +
      '<div class="legend"><span><span class="swatch in"></span>' + window.t("dash.in") + "</span>" +
      "<span><span class='swatch out'></span>" + window.t("dash.out") + "</span></div>" +
      '<span class="card-hint">' + window.t("usage.chart-mode", {
        mode: window.t(UI.settings.chartMode === "lines"
          ? "usage.chart-mode.lines" : "usage.chart-mode.stacked") }) +
      "</span></div>" +
      '<div class="chart-box" id="usage-chart">' +
      (hasData ? "" : emptyHtml(window.t("usage.chart-empty-title"),
        window.t("usage.chart-empty-text"))) +
      "</div></div>" +
      '<div class="card" style="padding:0"><div class="card-head" style="padding:var(--pad-card) var(--pad-card) 0">' +
      '<h2 class="card-title">' + window.t("usage.facts") + "</h2>" +
      '<span class="card-hint">' + window.t("usage.facts-hint") + "</span></div>" +
      '<div class="table-wrap" style="border:0;border-radius:0"><table class="table"><thead><tr>' +
      "<th>" + window.t("table.time") + "</th><th>" + window.t("table.key") + "</th><th>" +
      window.t("table.provider") + "</th><th>" + window.t("table.model") + "</th><th class='num'>" +
      window.t("table.in") + "</th>" +
      "<th class='num'>" + window.t("table.out") + "</th><th class='num'>" +
      window.t("usage.table.cache-read") + "</th></tr></thead><tbody>" +
      (trs || "") + "</tbody>" +
      (hasData
        ? "<tfoot><tr><td colspan='4'>" + window.t("usage.total") + "</td><td class='num'>" +
          UI.fmtInt(totals.tokens_in) +
          "</td><td class='num'>" + UI.fmtInt(totals.tokens_out) + "</td><td class='num'>" +
          UI.fmtInt(totals.cache_read) + "</td></tr></tfoot>"
        : "") +
      "</table>" +
      (hasData ? "" : emptyHtml(window.t("usage.facts-empty-title"),
        window.t("usage.facts-empty-text"))) +
      pagerHtml + "</div></div></div>";

    buildFilterBar(box.querySelector("#usage-filters"), keys);

    if (hasData && days.length) {
      CHART.render(document.getElementById("usage-chart"), days,
        UI.settings.chartMode);
    }

    box.querySelectorAll("[data-pg]").forEach((btn) =>
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        usagePage += btn.dataset.pg === "next" ? 1 : -1;
        renderUsage();
      })
    );
  }

  function buildFilterBar(fbar, keys) {
    const mk = (labelText, control) => {
      fbar.appendChild(UI.html("<span class='filter-label'>" + labelText + "</span>"));
      fbar.appendChild(control);
    };

    /* period preset: sets the from/to window (server-side filter);
       the label shows the preset unless the user typed dates manually */
    const periodValue = (customDates && (usageFilter.from || usageFilter.to))
      ? "custom" : String(usageFilter.days);
    mk(window.t("usage.filter.period"), UI.dropdown({
      items: [
        { value: "7", label: window.t("usage.filter.days", { n: 7 }) },
        { value: "14", label: window.t("usage.filter.days", { n: 14 }) },
        { value: "30", label: window.t("usage.filter.days", { n: 30 }) },
        { value: "90", label: window.t("usage.filter.days", { n: 90 }) },
        { value: "custom", label: window.t("usage.filter.custom") },
      ],
      value: periodValue,
      onChange: (v) => {
        usagePage = 0;
        if (v === "custom") return; /* user edits the date inputs next */
        customDates = false;
        usageFilter.days = Number(v);
        usageFilter.from = isoDaysAgo(Number(v) - 1);
        usageFilter.to = isoDaysAgo(0);
        renderUsage();
      },
    }));

    /* from/to: native date inputs inside a styled wrapper;
       one single root element — UI.html returns only the first child */
    const dates = UI.html(
      "<span class='date-group'>" +
      "<span class='date-wrap'><input class='input input-mono' type='date' id='uf-from' value='" + UI.esc(usageFilter.from) + "'></span>" +
      "<span class='filter-label'>" + window.t("usage.filter.to") + "</span>" +
      "<span class='date-wrap'><input class='input input-mono' type='date' id='uf-to' value='" + UI.esc(usageFilter.to) + "'></span>" +
      "</span>");
    fbar.appendChild(dates);
    dates.querySelector("#uf-from").addEventListener("change", (e) => {
      usageFilter.from = e.target.value || "";
      customDates = true;
      usagePage = 0;
      renderUsage();
    });
    dates.querySelector("#uf-to").addEventListener("change", (e) => {
      usageFilter.to = e.target.value || "";
      customDates = true;
      usagePage = 0;
      renderUsage();
    });

    const keyItems = [{ value: "", label: window.t("usage.filter.all-keys") }].concat(
      keys.map((k) => ({ value: k.id, label: k.label })));
    mk(window.t("usage.filter.key"), UI.dropdown({
      items: keyItems, value: usageFilter.keyId,
      onChange: (v) => { usageFilter.keyId = v; usagePage = 0; renderUsage(); },
    }));

    const providerItems = [{ value: "", label: window.t("usage.filter.all-providers") }].concat(
      providersCache.map((p) => ({ value: p.id, label: p.name })));
    mk(window.t("usage.filter.provider"), UI.dropdown({
      items: providerItems, value: usageFilter.providerId,
      onChange: (v) => {
        usageFilter.providerId = v;
        if (usageFilter.model && !modelPool().some((m) => m === usageFilter.model)) {
          usageFilter.model = "";
        }
        usagePage = 0;
        renderUsage();
      },
    }));

    const modelItems = [{ value: "", label: window.t("usage.filter.all-models") }].concat(
      Array.from(new Set(modelPool())).map((m) => ({ value: m, label: m })));
    mk(window.t("usage.filter.model"), UI.dropdown({
      items: modelItems, value: usageFilter.model,
      onChange: (v) => { usageFilter.model = v; usagePage = 0; renderUsage(); },
    }));

    /* Export: action dropdown (not a value picker) on the
       existing dropdown CSS — a secondary button + a menu with two
       actions; each click downloads with the CURRENT filters */
    const exportMenu = UI.html(
      '<div class="dropdown export-dd">' +
      '<button class="btn btn-secondary" type="button" aria-haspopup="listbox">' +
      window.t("usage.export") +
      '<i class="ico ico-chevron ico-sm" aria-hidden="true"></i></button>' +
      '<div class="dropdown-menu" role="listbox">' +
      '<button class="dropdown-item" data-fmt="csv" type="button" role="option">' +
      '<i class="ico ico-check" aria-hidden="true"></i><span>' + window.t("usage.export.csv") + "</span></button>" +
      '<button class="dropdown-item" data-fmt="json" type="button" role="option">' +
      '<i class="ico ico-check" aria-hidden="true"></i><span>' + window.t("usage.export.json") + "</span></button>" +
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
        runExport(item.dataset.fmt);
      })
    );
    fbar.appendChild(UI.html("<span class='filter-spacer'></span>"));
    fbar.appendChild(exportMenu);
  }

  function modelPool() {
    /* the pool follows the allowed-models contour — the
       filter offers what can actually be used going forward */
    const selected = providersCache.find((p) => p.id === usageFilter.providerId);
    const pool = selected ? (selected.allowed_models || [])
      : providersCache.flatMap((p) => p.allowed_models || []);
    return Array.from(new Set(pool));
  }

  window.PAGES.renderUsage = renderUsage;
})();
