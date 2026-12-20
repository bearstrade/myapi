/* ============================================================
   myapi UI — app shell: api() helper (fetch + envelope parsing,
   errors -> toast with code+message), hash routing, topbar
   health status (live /health poll), accent quick-switch.
   All UI data goes through api() — no bare fetch elsewhere.
   ============================================================ */

window.API = (function () {
  "use strict";

  async function api(path, opts) {
    opts = opts || {};
    const init = { method: opts.method || "GET", headers: {} };
    if (opts.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(opts.body);
    }
    let response;
    try {
      response = await fetch(path, init);
    } catch (e) {
      const message = window.t
        ? window.t("common.network-error")
        : "Network error: the myapi server is unreachable";
      window.UI.toast(message, "danger");
      const error = new Error(message);
      error.code = "network_error";
      error.status = 0;
      throw error;
    }
    let payload = null;
    try {
      payload = await response.json();
    } catch (e) {
      payload = null; /* non-JSON answer (proxy/html) */
    }
    if (!response.ok || !payload || payload.ok !== true) {
      const err = (payload && payload.error) || {};
      const message = (err.code ? err.code + ": " : "") +
        (err.message || "HTTP " + response.status);
      window.UI.toast(message, "danger");
      const error = new Error(message);
      error.code = err.code || "http_" + response.status;
      error.status = response.status;
      error.payload = payload;
      throw error;
    }
    return payload.data;
  }

  return { api };
})();

window.APP = (function () {
  "use strict";

  const UI = window.UI;
  const PAGES = window.PAGES;
  const I18N = window.I18N;

  const PAGES_META = {
    dashboard: { titleKey: "page.dashboard.title", subKey: "page.dashboard.sub",
      render: function () { return PAGES.renderDashboard(); } },
    keys:      { titleKey: "page.keys.title", subKey: "page.keys.sub",
      render: function () { return PAGES.renderKeys(); } },
    providers: { titleKey: "page.providers.title", subKey: "page.providers.sub",
      render: function () { return PAGES.renderProviders(); } },
    usage:     { titleKey: "page.usage.title", subKey: "page.usage.sub",
      render: function () { return PAGES.renderUsage(); } },
    users:     { titleKey: "page.users.title", subKey: "page.users.sub",
      render: function () { return PAGES.renderUsers(); } },
    settings:  { titleKey: "page.settings.title", subKey: "page.settings.sub",
      render: function () { return PAGES.renderSettings(); } },
  };

  let currentPage = "";
  let healthTimer = null;

  function renderCurrent() {
    const meta = PAGES_META[currentPage];
    if (meta && meta.render) meta.render();
  }

  function goTo(pageId) {
    if (!PAGES_META[pageId]) return;
    currentPage = pageId;

    try {
      history.replaceState(null, "", "#" + pageId);
    } catch (e) {
      /* routing still works without the hash update */
    }

    document.querySelectorAll(".nav-item").forEach((btn) =>
      btn.classList.toggle("active", btn.dataset.page === pageId)
    );
    document.querySelectorAll(".page").forEach((section) =>
      section.classList.toggle("active", section.id === "page-" + pageId)
    );

    const meta = PAGES_META[pageId];
    document.getElementById("topbar-title").textContent = window.t(meta.titleKey);
    document.getElementById("topbar-sub").textContent = window.t(meta.subKey);
    if (meta.render) meta.render();
  }

  /* --- health status (topbar dot) ---------------------------------- */
  /* /health answers its own bare shape (accepted in 002), not the
     envelope — poll it with a plain fetch, never via api(). */

  function pollHealth() {
    const dot = document.getElementById("health-dot");
    const label = document.getElementById("health-label");
    const version = document.getElementById("sidebar-version");
    fetch("/health", { method: "GET" })
      .then((r) => (r.ok ? r.json() : null))
      .then((payload) => {
        if (payload && payload.status === "ok") {
          dot.className = "health-dot ok";
          label.textContent = window.t("health.ok", { version: payload.version });
          if (version) version.textContent = "myapi v" + payload.version;
        } else {
          dot.className = "health-dot down";
          label.textContent = window.t("health.degraded");
        }
      })
      .catch(() => {
        dot.className = "health-dot down";
        label.textContent = window.t("health.down");
      });
  }

  function syncAccentDots() {
    document.querySelectorAll(".accent-dot").forEach((dot) =>
      dot.classList.toggle("active",
        dot.dataset.accentOption === UI.settings.accent)
    );
  }

  /* --- mobile burger nav: body.nav-open slides the sidebar
     in over a scrim; nav click / scrim click / Escape closes it ------ */

  function closeNav() {
    document.body.classList.remove("nav-open");
    const burger = document.getElementById("nav-burger");
    if (burger) burger.setAttribute("aria-expanded", "false");
  }

  /* --- collapsible sidebar: desktop icon toggle ---------------------
     html.sidebar-collapsed narrows the rail to 56px (widgets.css);
     the state persists in localStorage["myapi-sidebar"] and survives
     page switches / reloads. <768 keeps the burger overlay. */

  const SIDEBAR_LS_KEY = "myapi-sidebar";

  function applySidebar(collapsed) {
    document.documentElement.classList.toggle("sidebar-collapsed", collapsed);
    const btn = document.getElementById("sidebar-toggle");
    if (btn) {
      btn.setAttribute("aria-expanded", String(!collapsed));
      btn.setAttribute("title",
        window.t(collapsed ? "sidebar.expand" : "sidebar.collapse"));
      btn.dataset.i18nTitle = collapsed ? "sidebar.expand" : "sidebar.collapse";
    }
  }

  function initSidebarToggle() {
    const btn = document.getElementById("sidebar-toggle");
    if (!btn) return;
    let collapsed = false;
    try {
      collapsed = localStorage.getItem(SIDEBAR_LS_KEY) === "collapsed";
    } catch (e) { /* private mode: state just does not persist */ }
    applySidebar(collapsed);
    btn.addEventListener("click", () => {
      collapsed = !collapsed;
      applySidebar(collapsed);
      try {
        localStorage.setItem(SIDEBAR_LS_KEY,
          collapsed ? "collapsed" : "expanded");
      } catch (e) { /* non-persistent storage is fine */ }
    });
  }

  function initBurgerNav() {
    const burger = document.getElementById("nav-burger");
    const scrim = document.getElementById("nav-scrim");
    if (!burger || !scrim) return;
    burger.addEventListener("click", () => {
      const open = document.body.classList.toggle("nav-open");
      burger.setAttribute("aria-expanded", String(open));
    });
    scrim.addEventListener("click", closeNav);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeNav();
    });
    document.querySelectorAll(".nav-item").forEach((btn) =>
      btn.addEventListener("click", closeNav)
    );
    /* leaving the mobile range (rotate to landscape / widen) drops the overlay */
    window.matchMedia("(min-width: 768px)").addEventListener("change", (e) => {
      if (e.matches) closeNav();
    });
  }

  function init() {
    document.querySelectorAll(".nav-item").forEach((btn) =>
      btn.addEventListener("click", () => goTo(btn.dataset.page))
    );

    initBurgerNav();
    initSidebarToggle();

    document.querySelectorAll(".accent-dot").forEach((dot) =>
      dot.addEventListener("click", () => {
        UI.setSetting("accent", dot.dataset.accentOption);
        syncAccentDots();
        UI.toast(window.t("accent.switched", { accent: UI.settings.accent }));
      })
    );

    window.addEventListener("hashchange", () => {
      const initial = (location.hash || "").replace("#", "");
      if (PAGES_META[initial]) goTo(initial);
    });

    if (PAGES.bindKeys) PAGES.bindKeys();
    if (PAGES.bindUsers) PAGES.bindUsers();
    if (PAGES.bindProviders) PAGES.bindProviders();

    /* settings changes re-render the current page (accent is pure CSS) */
    UI.onChange((name) => {
      if (name === "accent") return;
      renderCurrent();
    });

    /* i18n: read the server flag once at boot; while on,
       mount the ru|en switcher next to the health dot. A language
       change re-renders the current page instantly and retranslates
       the static shell parts (nav, page heads, sidebar note). */
    window.API.api("/v1/i18n").then((data) => {
      I18N.setEnabled(data.enabled);
      I18N.mountSwitcherInto(document.getElementById("lang-slot"));
      I18N.applyStaticTexts();
      goTo(currentPage || "dashboard");
    }).catch(() => { /* flag stays off — EN-only, no switcher */ });

    I18N.onChange(() => {
      I18N.applyStaticTexts();
      renderCurrent();
      const meta = PAGES_META[currentPage];
      if (meta) {
        document.getElementById("topbar-title").textContent = window.t(meta.titleKey);
        document.getElementById("topbar-sub").textContent = window.t(meta.subKey);
      }
    });

    /* mobile: re-render on resized viewport so the chart and
       its axis labels adapt to the new width */
    let resizeTimer = null;
    window.addEventListener("resize", () => {
      if (resizeTimer) clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => renderCurrent(), 220);
    });

    pollHealth();
    if (healthTimer) clearInterval(healthTimer);
    healthTimer = setInterval(pollHealth, 10000);

    const initial = (location.hash || "").replace("#", "");
    goTo(PAGES_META[initial] ? initial : "dashboard");
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  return { goTo, pollHealth };
})();
