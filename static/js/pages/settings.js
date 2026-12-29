/* ============================================================
   myapi UI — Settings page: the six settings from the
   mock (accent, fixed dark theme, density, table page size,
   number format, date format, chart mode) + Reset, and the
   About block — the built-in user documentation.
   Every change applies immediately and persists (localStorage).
   ============================================================ */

window.PAGES = window.PAGES || {};

(function () {
  "use strict";

  const UI = window.UI;

  let renderToken = 0; /* stale-render guard: only the latest render writes DOM */

  async function renderSettings() {
    const token = ++renderToken;
    const box = document.getElementById("settings-content");
    box.innerHTML = "";
    box.appendChild(UI.skeleton(5));

    let summary;
    try {
      summary = await window.API.api("/v1/stats/summary");
    } catch (e) {
      summary = null; /* About still renders; version line says offline */
    }
    if (token !== renderToken) return; /* a newer render owns the DOM now */

    const s = UI.settings;

    const accentOptions = ["green", "amber", "violet"]
      .map((a) => '<button class="accent-option' + (s.accent === a ? " active" : "") +
        '" data-accent-option="' + a + '" type="button" aria-label="' +
        UI.esc(window.t("settings.accent-option",
          { name: window.t("settings.accent-option-name." + a) })) + '"></button>')
      .join("");

    const version = summary
      ? document.getElementById("sidebar-version").textContent.replace("myapi ", "")
      : window.t("settings.offline");

    box.innerHTML =
      '<div class="settings-grid">' +

      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("settings.appearance") + "</h2></div>" +
      '<div class="setting-row"><div class="setting-info"><div class="setting-name">' + window.t("settings.accent") + "</div>" +
      '<div class="setting-desc">' + window.t("settings.accent-hint") + "</div></div>" +
      '<div class="setting-control"><div class="accent-options">' + accentOptions + "</div></div></div>" +
      '<div class="setting-row"><div class="setting-info"><div class="setting-name">' + window.t("settings.theme") + "</div>" +
      '<div class="setting-desc">' + window.t("settings.theme-hint") + "</div></div>" +
      '<div class="setting-control"><span class="chip"><span class="dot"></span>' + window.t("settings.theme-chip") + "</span></div></div>" +
      '<div class="setting-row"><div class="setting-info"><div class="setting-name">' + window.t("settings.density") + "</div>" +
      '<div class="setting-desc">' + window.t("settings.density-hint") + "</div></div>" +
      '<div class="setting-control" id="set-density"></div></div></div>' +

      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("settings.data") + "</h2></div>" +
      '<div class="setting-row"><div class="setting-info"><div class="setting-name">' + window.t("settings.pagesize") + "</div>" +
      '<div class="setting-desc">' + window.t("settings.pagesize-hint") + "</div></div>" +
      '<div class="setting-control" id="set-pagesize"></div></div>' +
      '<div class="setting-row"><div class="setting-info"><div class="setting-name">' + window.t("settings.numfmt") + "</div>" +
      '<div class="setting-desc">' + window.t("settings.numfmt-hint") + "</div></div>" +
      '<div class="setting-control" id="set-numfmt"></div></div>' +
      '<div class="setting-row"><div class="setting-info"><div class="setting-name">' + window.t("settings.datefmt") + "</div>" +
      '<div class="setting-desc">' + window.t("settings.datefmt-hint") + "</div></div>" +
      '<div class="setting-control" id="set-datefmt"></div></div>' +
      '<div class="setting-row"><div class="setting-info"><div class="setting-name">' + window.t("settings.chartmode") + "</div>" +
      '<div class="setting-desc">' + window.t("settings.chartmode-hint") + "</div></div>" +
      '<div class="setting-control" id="set-chartmode"></div></div></div>' +

      /* Language: the admin flag for the optional Russian
         localization; ru|en switchers exist only while this is on */
      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("settings.language") + "</h2></div>" +
      '<div class="setting-row"><div class="setting-info"><div class="setting-name">' +
      window.t("settings.language-toggle") + "</div>" +
      '<div class="setting-desc">' + window.t("settings.language-hint") + "</div></div>" +
      '<div class="setting-control" id="set-language"></div></div></div>' +

      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("settings.reset-title") + "</h2></div>" +
      '<div class="setting-row"><div class="setting-info"><div class="setting-name">' + window.t("settings.reset-name") + "</div>" +
      '<div class="setting-desc">' + window.t("settings.reset-hint") + "</div></div>" +
      '<div class="setting-control"><button class="btn btn-secondary btn-danger" id="set-reset" type="button">' +
      window.t("settings.reset") + "</button></div></div></div>" +

      /* Operations: version plate + Upgrade +
         graceful Restart; content is filled by mountOpsSection()
         after the shell renders */
      '<div class="card" id="ops-card"><div class="card-head"><h2 class="card-title">' +
      window.t("ops.title") + "</h2></div>" +
      /* Stacked row layout: title+description run the
         full card width, a thin divider sits under the text, and the
         version badge + Upgrade/Restart go BELOW the line (previously
         the right-hand .setting-control column squeezed the text into
         a narrow strip of ~18 short lines) */
      '<div class="setting-row setting-row-stack"><div class="setting-info"><div class="setting-name">' +
      window.t("ops.version-title") + "</div>" +
      '<div class="setting-desc">' + window.t("ops.restart-hint") + "</div></div>" +
      '<div class="setting-control ops-controls" id="ops-controls"></div></div>' +
      '<div class="ops-status muted" id="ops-status" hidden></div></div>' +

      '<div class="card about-card"><div class="card-head">' +
      '<i class="ico ico-book ico-lg" style="color:var(--accent)" aria-hidden="true"></i>' +
      '<h2 class="card-title">' + window.t("about.title") + "</h2>" +
      '<span class="card-hint">' + UI.esc(version) + "</span></div>" +
      '<p class="about-p">' + window.t("about.p1") + "</p>" +
      '<p class="about-p">' + window.t("about.howto") + "</p>" +
      "<ul class='about-list'>" +
      "<li>" + window.t("about.howto.1") + "</li>" +
      "<li>" + window.t("about.howto.2") + "</li>" +
      "<li>" + window.t("about.howto.3") + "</li>" +
      "<li>" + window.t("about.howto.4") + "</li>" +
      "<li>" + window.t("about.howto.5") + "</li>" +
      "</ul>" +
      '<p class="about-p">' + window.t("about.endpoint") + "</p>" +
      '<p class="about-p">' + window.t("about.providers") + "</p>" +
      '<p class="about-p">' + window.t("about.models") + "</p>" +
      '<p class="about-p">' + window.t("about.export") + "</p>" +
      '<p class="about-p">' + window.t("about.lang-hint") + "</p>" +
      '<p class="about-p">' + window.t("about.ops") + "</p>" +
      "</div></div>";

    document.getElementById("set-density").appendChild(UI.dropdown({
      items: [
        { value: "comfortable", label: window.t("settings.density.comfortable") },
        { value: "compact", label: window.t("settings.density.compact") },
      ],
      value: s.density,
      onChange: (v) => UI.setSetting("density", v),
    }));
    document.getElementById("set-pagesize").appendChild(UI.dropdown({
      items: [
        { value: "10", label: window.t("settings.pagesize.rows", { n: 10 }) },
        { value: "25", label: window.t("settings.pagesize.rows", { n: 25 }) },
        { value: "50", label: window.t("settings.pagesize.rows", { n: 50 }) },
      ],
      value: String(s.pageSize),
      onChange: (v) => UI.setSetting("pageSize", Number(v)),
    }));
    document.getElementById("set-numfmt").appendChild(UI.dropdown({
      items: [
        { value: "comma", label: "1,234,567" },
        { value: "space", label: "1 234 567" },
        { value: "compact", label: window.t("settings.numfmt.compact") },
      ],
      value: s.numberFormat,
      onChange: (v) => UI.setSetting("numberFormat", v),
    }));
    document.getElementById("set-datefmt").appendChild(UI.dropdown({
      items: [
        { value: "iso", label: "2026-11-12" },
        { value: "us", label: "11/12/2026" },
        { value: "human", label: window.t("settings.datefmt.human") },
      ],
      value: s.dateFormat,
      onChange: (v) => UI.setSetting("dateFormat", v),
    }));
    document.getElementById("set-chartmode").appendChild(UI.dropdown({
      items: [
        { value: "stacked", label: window.t("settings.chartmode.stacked") },
        { value: "lines", label: window.t("settings.chartmode.lines") },
      ],
      value: s.chartMode,
      onChange: (v) => UI.setSetting("chartMode", v),
    }));

    /* Language toggle: PATCH /v1/settings/i18n; the flag is
       cached in I18N so the switcher mounts/unmounts without reload */
    let i18nEnabled = window.I18N.enabled;
    const langSlot = document.getElementById("set-language");
    const langSwitch = UI.html(
      /* label, not span: the visible .switch-track paints OVER the
         hidden input (absolute, inset:0), so a real mouse click on the
         track never reaches the input — a wrapping label routes the
         click to the checkbox (keyboard already worked) */
      '<label class="switch"><input type="checkbox" id="set-lang-on" role="switch"' +
      (i18nEnabled ? " checked" : "") + '><span class="switch-track"></span></label>'
    );
    langSlot.appendChild(langSwitch);
    langSwitch.querySelector("#set-lang-on").addEventListener("change", async (e) => {
      const wanted = e.target.checked;
      e.target.disabled = true;
      try {
        const data = await window.API.api("/v1/settings/i18n",
          { method: "PATCH", body: { enabled: wanted } });
        i18nEnabled = data.enabled;
        window.I18N.setEnabled(i18nEnabled);
        if (!i18nEnabled) window.I18N.setLang("en");
        window.I18N.mountSwitcherInto(document.getElementById("lang-slot"));
        window.I18N.applyStaticTexts();
        UI.toast(window.t(i18nEnabled
          ? "settings.language-toast-on" : "settings.language-toast-off"));
        renderSettings(); /* the Language card hint may change language too */
        window.APP.goTo("settings"); /* refresh topbar texts in place */
      } catch (err) {
        e.target.checked = i18nEnabled; /* revert on failure */
      }
      e.target.disabled = false;
    });

    box.querySelectorAll(".accent-option").forEach((btn) =>
      btn.addEventListener("click", () => UI.setSetting("accent", btn.dataset.accentOption))
    );

    document.getElementById("set-reset").addEventListener("click", () =>
      UI.confirm({
        title: window.t("settings.reset-confirm-title"),
        message: window.t("settings.reset-confirm-text"),
        confirmLabel: window.t("settings.reset-confirm-label"),
        danger: true,
        onConfirm: () => {
          UI.resetSettings();
          UI.toast(window.t("settings.toast-reset"));
          renderSettings();
        },
      })
    );

    mountOpsSection();
  }

  /* ── Operations section ────────────────────────────────────────
     Version plate (green up-to-date / red upgrade available /
     grey unknown-offline), Upgrade with a soft pulsing border
     (reduced-motion → static red border, handled in CSS), the
     upgrade status line with polling, and the graceful Restart
     with an active-users confirm and a /health reconnect poller. */

  function opsPlate(data) {
    if (!data || data.latest === null || data.latest === undefined) {
      return '<span class="chip chip-archived ops-plate" id="ops-plate">' +
        '<span class="dot"></span>' + UI.esc(
          (data ? data.current + " · " : "") + window.t("ops.unknown")) +
        "</span>";
    }
    if (data.up_to_date) {
      return '<span class="chip chip-active ops-plate" id="ops-plate">' +
        '<span class="dot"></span>' + UI.esc(data.current) + " — " +
        UI.esc(window.t("ops.up-to-date")) + "</span>";
    }
    return '<span class="chip chip-revoked ops-plate" id="ops-plate">' +
      '<span class="dot"></span>' + UI.esc(data.current) + " → " +
      UI.esc(window.t("ops.available", { latest: data.latest })) + "</span>";
  }

  /* in a Docker deployment the plate is joined by a quiet Docker
     badge; the Upgrade button works when the upgrade block says the
     in-place plan is supported (the image ships .git on purpose). */
  function opsDockerBadge(data) {
    if (!data || data.deploy_mode !== "docker") return "";
    return '<span class="chip chip-disabled" id="ops-docker-badge">' +
      '<span class="dot"></span>' + UI.esc(window.t("ops.docker-badge")) +
      "</span>";
  }

  function opsUpgradeButton(data) {
    /* supported: docker reads the upgrade block from the version
       payload; host keeps the classic flag (false = no .git repo —
       nothing to upgrade in place) */
    const supported = !data ? false
      : (data.upgrade ? data.upgrade.supported === true
        : data.upgrade_supported !== false);
    const can = supported && data && data.latest !== null &&
      data.latest !== undefined && data.up_to_date === false;
    return '<button class="btn btn-danger ops-upgrade" id="ops-upgrade" type="button"' +
      (can ? "" : " disabled") + ">" +
      UI.esc(window.t("ops.upgrade")) + "</button>";
  }

  function opsStatusLine(text) {
    const line = document.getElementById("ops-status");
    if (!line) return;
    line.hidden = !text;
    line.textContent = text || "";
  }

  /* the honest rebuild answer: infrastructure files changed under the
     target tag, so the container cannot checkout in place — show the
     files and hand the operator the host-side rebuild command */
  function renderRebuildBlock(details) {
    const slot = document.getElementById("ops-extra");
    if (!slot) return;
    const files = Array.isArray(details.infra_files)
      ? details.infra_files : [];
    const cmd = details.rebuild_command || "";
    slot.innerHTML =
      '<p class="muted" style="margin:8px 0 4px;font-size:var(--fs-small)">' +
      UI.esc(window.t("ops.rebuild-note")) + "</p>" +
      '<ul class="about-list" style="margin:0 0 8px">' +
      files.map((f) => "<li>" + UI.esc(f) + "</li>").join("") +
      "</ul>" +
      '<button class="btn btn-secondary" id="ops-copy-rebuild" type="button">' +
      UI.esc(window.t("ops.copy-rebuild")) + "</button>";
    const btn = slot.querySelector("#ops-copy-rebuild");
    if (btn) btn.addEventListener("click", () => UI.copyText(cmd));
  }

  function pollUpgradeStatus() {
    const timer = setInterval(async () => {
      let data = null;
      try {
        data = await window.API.api("/v1/ops/upgrade/status");
      } catch (e) {
        return; /* server restarting: the reconnect poller takes over */
      }
      if (!data) return;
      if (data.state === "running") {
        opsStatusLine(window.t("ops.upgrade-running") +
          (data.target ? " → " + data.target : ""));
      } else if (data.state === "failed") {
        opsStatusLine(window.t("ops.upgrade-failed") +
          (data.log && data.log.length
            ? " · " + data.log[data.log.length - 1] : ""));
        clearInterval(timer);
      } else if (data.state === "done") {
        opsStatusLine(window.t("ops.upgrade-done"));
        clearInterval(timer);
        waitForServerReturn();
      }
    }, 1000);
  }

  function waitForServerReturn() {
    opsStatusLine(window.t("ops.reconnecting"));
    const started = Date.now();
    const timer = setInterval(() => {
      fetch("/health", { method: "GET" })
        .then((r) => (r.ok ? r.json() : null))
        .then((payload) => {
          if (!payload || payload.status !== "ok") return;
          clearInterval(timer);
          opsStatusLine(window.t("ops.reconnected"));
          setTimeout(() => renderSettings(), 600); /* fresh version plate */
        })
        .catch(() => { /* still down: keep polling */ });
      if (Date.now() - started > 120000) clearInterval(timer);
    }, 1000);
  }

  function opsConfirmRestart(activeUsers) {
    UI.confirm({
      title: window.t("ops.restart-confirm-title"),
      message: window.t("ops.restart-confirm-text", { n: activeUsers }),
      confirmLabel: window.t("ops.restart"),
      danger: true,
      onConfirm: async () => {
        try {
          await window.API.api("/v1/ops/restart", { method: "POST", body: {} });
        } catch (e) { /* the server may drop the answer mid-restart */ }
        waitForServerReturn();
      },
    });
  }

  async function mountOpsSection() {
    const slot = document.getElementById("ops-controls");
    if (!slot) return;
    slot.innerHTML = UI.esc(window.t("common.checking"));

    let data = null;
    try {
      data = await window.API.api("/v1/ops/version");
    } catch (e) { /* offline: the grey unknown plate renders */ }

    if (!slot.isConnected) return; /* the page re-rendered meanwhile */
    /* Docker deployments: the upgrade verdict comes live from the
       version payload. When the plan is supported (the image ships
       .git), the Upgrade button works exactly like on a host — tags
       are fetched and checked out inside the container, then the
       server restarts gracefully; a rebuild refusal renders the
       changed files with a copyable command. Without .git the honest
       rebuild hint stays. The Restart button is unchanged (drain +
       exec works in the container). Host installs render exactly as
       before. */
    const docker = data && data.deploy_mode === "docker";
    const dockerUnsupported = docker && data.upgrade &&
      data.upgrade.supported === false;
    const dockerHint = dockerUnsupported
      ? '<p class="muted" style="margin:8px 0 0;font-size:var(--fs-small)">' +
        window.t("ops.docker-upgrade-hint") + "</p>"
      : "";
    slot.innerHTML =
      '<div class="ops-buttons">' + opsPlate(data) + opsDockerBadge(data) +
      opsUpgradeButton(data) +
      '<button class="btn btn-secondary" id="ops-restart" type="button">' +
      UI.esc(window.t("ops.restart")) + "</button></div>" + dockerHint +
      '<div id="ops-extra"></div>';

    const upgradeBtn = document.getElementById("ops-upgrade");
    if (upgradeBtn && !upgradeBtn.disabled) {
      upgradeBtn.addEventListener("click", async () => {
        upgradeBtn.disabled = true;
        try {
          await window.API.api("/v1/ops/upgrade",
            { method: "POST", body: {} });
          opsStatusLine(window.t("ops.upgrade-running"));
          pollUpgradeStatus();
        } catch (err) {
          if (err && err.code === "upgrade_needs_rebuild") {
            const details = (err.payload && err.payload.error &&
              err.payload.error.details) || {};
            renderRebuildBlock(details);
          } else if (err && err.code === "upgrade_busy") {
            opsStatusLine(window.t("ops.upgrade-busy"));
          } else {
            opsStatusLine(window.t("ops.upgrade-failed"));
          }
          upgradeBtn.disabled = false;
        }
      });
    }

    const restartBtn = document.getElementById("ops-restart");
    if (restartBtn) restartBtn.addEventListener("click",
      async () => {
        /* the count comes from GET /v1/users (active accounts) —
           null-tolerant; the confirm text spells out what it is */
        let active = 0;
        try {
          const users = await window.API.api("/v1/users");
          active = (users && users.items)
            ? users.items.filter((u) => u.status === "active").length : 0;
        } catch (e) { active = 0; }
        opsConfirmRestart(active);
      });
  }

  window.PAGES.renderSettings = renderSettings;
})();
