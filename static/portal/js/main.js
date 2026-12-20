/* ============================================================
   myapi user portal — app shell: session bootstrap via
   /portal/me (HttpOnly cookie — JS never reads it), navigation,
   topbar identity, sign out. No accent switcher and no settings:
   the accent is pinned green; portal pages are read-only.
   ============================================================ */

(function () {
  "use strict";

  const UI = window.UI;
  const PAGES = window.PPORTAL_PAGES;
  const PORTAL = window.PORTAL;

  const PAGES_META = {
    keys:  { titleKey: "portal.page.keys.title",  subKey: "portal.page.keys.sub",  skeleton: false, render: PAGES.renderKeys },
    usage: { titleKey: "portal.page.usage.title", subKey: "portal.page.usage.sub", skeleton: true,  render: PAGES.renderUsage },
    help:  { titleKey: "portal.page.help.title",  subKey: "portal.page.help.sub",  skeleton: false, render: PAGES.renderHelp },
  };

  const visited = {};
  let currentPage = "keys";
  let skeletonTimer = null;

  /* the portal has no Settings and no accent switcher: the accent
     is fixed green regardless of what the admin UI stored locally */
  document.documentElement.dataset.accent = "green";

  function renderCurrent() {
    PAGES_META[currentPage].render();
  }

  function showSkeleton(pageId) {
    const box = document.querySelector("#" + pageId + "-content");
    if (box) {
      box.innerHTML = "";
      box.appendChild(UI.skeleton(7));
    }
  }

  function goTo(pageId, skipHash) {
    if (!PAGES_META[pageId]) return;
    currentPage = pageId;

    if (!skipHash) {
      try {
        history.replaceState(null, "", "#" + pageId);
      } catch (e) {
        /* routing still works without the hash update */
      }
    }

    document.querySelectorAll(".nav-item").forEach((btn) =>
      btn.classList.toggle("active", btn.dataset.page === pageId)
    );
    document.querySelectorAll(".page").forEach((sec) =>
      sec.classList.toggle("active", sec.id === "page-" + pageId)
    );

    const meta = PAGES_META[pageId];
    document.getElementById("topbar-title").textContent = window.t(meta.titleKey);
    document.getElementById("topbar-sub").textContent = window.t(meta.subKey);

    if (skeletonTimer) {
      clearTimeout(skeletonTimer);
      skeletonTimer = null;
    }

    if (meta.skeleton && !visited[pageId]) {
      visited[pageId] = true;
      showSkeleton(pageId);
      skeletonTimer = setTimeout(() => {
        skeletonTimer = null;
        renderCurrent();
      }, 350);
    } else {
      visited[pageId] = true;
      renderCurrent();
    }
  }

  function fillIdentity(me) {
    const name = me.display_name || me.username || "User";
    document.getElementById("user-name").textContent = name;
    document.getElementById("user-avatar").textContent =
      name.charAt(0).toUpperCase();
  }

  /* --- mobile burger nav: body.nav-open slides the sidebar
     in over a scrim; nav click / scrim click / Escape closes it ------ */

  function closeNav() {
    document.body.classList.remove("nav-open");
    const burger = document.getElementById("nav-burger");
    if (burger) burger.setAttribute("aria-expanded", "false");
  }

  /* --- collapsible sidebar: portal twin of the admin
     toggle; the portal keeps its OWN localStorage key so the two UIs
     collapse independently -------------------------------------------- */

  const SIDEBAR_LS_KEY = "myapi-portal-sidebar";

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

  async function signOut() {
    try {
      await PORTAL.api("/portal/logout", { method: "POST" });
    } catch (e) {
      /* logout is idempotent server-side; any failure still leaves */
    }
    UI.toast(window.t("portal.toast-signedout"), "info");
    /* give the toast a beat, then leave for the login page */
    setTimeout(() => window.location.replace("login.html"), 350);
  }

  async function init() {
    /* session guard: /portal/me re-verifies the cookie SERVER-side;
       401 / 403 user_disabled make PORTAL.api leave for login.html */
    let me;
    try {
      me = await PORTAL.api("/portal/me");
    } catch (e) {
      return; /* redirected already */
    }
    PORTAL.state.me = me;

    /* own keys once per session: My keys renders them, My usage
       builds its key filter from them */
    try {
      await PORTAL.ensureKeys();
    } catch (e) {
      return;
    }

    fillIdentity(me);

    document.querySelectorAll(".nav-item").forEach((btn) =>
      btn.addEventListener("click", () => goTo(btn.dataset.page))
    );

    initBurgerNav();
    initSidebarToggle();

    document.getElementById("btn-signout").addEventListener("click", signOut);

    /* i18n: same server flag as the admin UI — while on,
       mount the ru|en switcher next to Sign out; a change re-renders
       the current page and the static shell immediately */
    try {
      const flag = await PORTAL.api("/v1/i18n");
      window.I18N.setEnabled(flag.enabled);
    } catch (e) { /* flag stays off — EN-only, no switcher */ }
    window.I18N.mountSwitcherInto(document.getElementById("lang-slot"));
    window.I18N.applyStaticTexts();
    document.getElementById("btn-signout").title = window.t("portal.signout-title");

    window.I18N.onChange(() => {
      window.I18N.applyStaticTexts();
      renderCurrent();
      const meta = PAGES_META[currentPage];
      if (meta) {
        document.getElementById("topbar-title").textContent = window.t(meta.titleKey);
        document.getElementById("topbar-sub").textContent = window.t(meta.subKey);
      }
    });

    let resizeTimer = null;
    window.addEventListener("resize", () => {
      if (resizeTimer) clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => renderCurrent(), 220);
    });

    /* deep link support: index.html#usage opens the My usage page */
    const initial = (window.location.hash || "").replace("#", "");
    goTo(PAGES_META[initial] ? initial : "keys", true);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => { init(); });
  } else {
    init();
  }
})();
