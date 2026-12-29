/* ============================================================
   myapi UI — shared client utilities: settings store (accent,
   density), formatters, toasts, modals, custom dropdowns,
   clipboard, skeletons. Adapted from the approved mock.
   No native alert/confirm/prompt/dropdown anywhere.
   ============================================================ */

window.UI = (function () {
  "use strict";

  /* --- settings store --------------------------------------------------- */
  /* The full mock set is here: the Settings page
     edits all six values and they persist in localStorage. */

  const DEFAULTS = {
    accent: "green",        /* green | amber | violet */
    density: "comfortable", /* comfortable | compact */
    pageSize: 10,           /* table page size */
    numberFormat: "comma",  /* comma | space | compact */
    dateFormat: "iso",      /* iso | us | human */
    chartMode: "stacked",   /* stacked | lines */
  };

  const STORAGE_KEY = "myapi-ui-settings";
  let settings = Object.assign({}, DEFAULTS);
  const listeners = [];

  function load() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (raw) settings = Object.assign({}, DEFAULTS, JSON.parse(raw));
    } catch (e) {
      /* storage may be unavailable — defaults are fine */
    }
  }

  function save() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(settings));
    } catch (e) {
      /* ignore: UI still works without persistence */
    }
  }

  function apply() {
    const root = document.documentElement;
    root.dataset.accent = settings.accent;
    root.dataset.density = settings.density;
  }

  function setSetting(name, value) {
    if (settings[name] === value) return;
    settings[name] = value;
    save();
    apply();
    listeners.forEach((fn) => fn(name, value));
  }

  function onChange(fn) {
    listeners.push(fn);
  }

  function resetSettings() {
    settings = Object.assign({}, DEFAULTS);
    save();
    apply();
    listeners.forEach((fn) => fn("*", null));
  }

  /* --- formatters (respect number/date settings) --------------------------- */

  function fmtInt(n) {
    if (n === null || n === undefined) return "—";
    if (settings.numberFormat === "compact") {
      if (n >= 1000000) return (n / 1000000).toFixed(1).replace(/\.0$/, "") + "M";
      if (n >= 1000) return (n / 1000).toFixed(1).replace(/\.0$/, "") + "k";
      return String(n);
    }
    if (settings.numberFormat === "space") {
      return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, "\u00A0");
    }
    return Number(n).toLocaleString("en-US");
  }

  function fmtDate(ts) {
    if (!ts) return "—";
    const d = new Date(ts);
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
      "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    if (settings.dateFormat === "us") return (m + "/" + day + "/" + y);
    if (settings.dateFormat === "human") return months[d.getMonth()] + " " + day + ", " + y;
    return y + "-" + m + "-" + day;
  }

  function fmtDateTime(ts) {
    if (!ts) return "—";
    const d = new Date(ts);
    const hm = String(d.getHours()).padStart(2, "0") + ":" +
      String(d.getMinutes()).padStart(2, "0");
    return fmtDate(ts) + " " + hm;
  }

  /* always-compact number form ("175.7k") for dense cells
     (Keys spent bars) regardless of the user number-format setting. */
  function fmtCompact(n) {
    if (n === null || n === undefined) return "—";
    if (n >= 1000000) return (n / 1000000).toFixed(1).replace(/\.0$/, "") + "M";
    if (n >= 1000) return (n / 1000).toFixed(1).replace(/\.0$/, "") + "k";
    return String(n);
  }

  /* short MM-DD cell date; the full ISO string goes to the
     caller (rendered as the title tooltip). */
  function fmtShortDate(ts) {
    if (!ts) return "—";
    const d = new Date(ts);
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return m + "-" + day;
  }

  /* --- tiny DOM helpers ---------------------------------------------------- */

  function esc(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function html(str) {
    const t = document.createElement("template");
    t.innerHTML = str.trim();
    return t.content.firstElementChild;
  }

  /* --- toasts ---------------------------------------------------------------- */

  const TOAST_ICONS = { success: "ico-check", info: "ico-book", warn: "ico-warn", danger: "ico-ban" };

  function toast(message, kind) {
    kind = kind || "success";
    const root = document.getElementById("toast-root");
    const node = html(
      '<div class="toast ' + kind + '" role="status">' +
      '<i class="ico ' + (TOAST_ICONS[kind] || TOAST_ICONS.info) + '" aria-hidden="true"></i>' +
      "<div>" + esc(message) + "</div>" +
      '<button type="button" class="toast-close" aria-label="Close">×</button></div>'
    );
    const dismiss = () => {
      if (!node.isConnected || node.classList.contains("leaving")) return;
      node.classList.add("leaving");
      setTimeout(() => node.remove(), 240);
    };
    node.querySelector(".toast-close").addEventListener("click", dismiss);
    root.appendChild(node);
    setTimeout(dismiss, 4200);
  }

  /* --- modal framework ---------------------------------------------------------- */

  let activeModal = null;

  function closeModal() {
    const root = document.getElementById("modal-root");
    root.classList.remove("open");
    root.innerHTML = "";
    activeModal = null;
  }

  function openModal(opts) {
    const root = document.getElementById("modal-root");
    root.innerHTML = "";
    const modal = html(
      '<div class="modal">' +
      '<div class="modal-head"><h2 class="modal-title">' + esc(opts.title) + "</h2>" +
      '<button class="icon-btn modal-close" type="button" aria-label="Close">' +
      '<i class="ico ico-x" aria-hidden="true"></i></button></div>' +
      '<div class="modal-body"></div>' +
      '<div class="modal-foot"></div></div>'
    );
    const body = modal.querySelector(".modal-body");
    const foot = modal.querySelector(".modal-foot");
    if (typeof opts.body === "string") body.innerHTML = opts.body;
    else if (opts.body) body.appendChild(opts.body);

    (opts.buttons || []).forEach((b) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn " + (b.kind || "btn-secondary");
      btn.textContent = b.label;
      btn.addEventListener("click", () => {
        if (b.onClick) b.onClick(modal);
        else closeModal();
      });
      foot.appendChild(btn);
    });
    if (!foot.children.length) foot.style.display = "none";

    modal.querySelector(".modal-close").addEventListener("click", closeModal);
    root.appendChild(modal);
    root.classList.add("open");
    activeModal = modal;
    const focusable = modal.querySelector("input, button.btn-primary, button");
    if (focusable) focusable.focus();
    return modal;
  }

  function confirm(opts) {
    openModal({
      title: opts.title,
      body: '<p class="modal-text">' + esc(opts.message) + "</p>",
      buttons: [
        { label: window.t ? window.t("common.cancel") : "Cancel" },
        {
          label: opts.confirmLabel ||
            (window.t ? window.t("common.confirm") : "Confirm"),
          kind: opts.danger ? "btn-danger btn-secondary" : "btn-primary",
          onClick: () => {
            closeModal();
            if (opts.onConfirm) opts.onConfirm();
          },
        },
      ],
    });
  }

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (activeModal) closeModal();
      closeAllDropdowns();
    }
  });

  /* --- custom dropdown ------------------------------------------------------------ */

  function closeAllDropdowns() {
    document.querySelectorAll(".dropdown.open").forEach((d) => d.classList.remove("open"));
  }

  document.addEventListener("click", (e) => {
    if (!e.target.closest(".dropdown")) closeAllDropdowns();
  });

  function dropdown(opts) {
    const root = html(
      '<div class="dropdown">' +
      '<button class="dropdown-btn" type="button" aria-haspopup="listbox">' +
      '<span class="dropdown-value"></span>' +
      '<i class="ico ico-chevron ico-sm" aria-hidden="true"></i></button>' +
      '<div class="dropdown-menu" role="listbox"></div></div>'
    );
    const btn = root.querySelector(".dropdown-btn");
    const valueEl = root.querySelector(".dropdown-value");
    const menu = root.querySelector(".dropdown-menu");
    let value = opts.value;

    function render() {
      menu.innerHTML = "";
      opts.items.forEach((it) => {
        const item = html(
          '<button class="dropdown-item' + (it.value === value ? " selected" : "") +
          '" type="button" role="option">' +
          '<i class="ico ico-check" aria-hidden="true"></i>' +
          "<span>" + esc(it.label) + "</span></button>"
        );
        item.addEventListener("click", () => {
          value = it.value;
          valueEl.textContent = it.label;
          root.classList.remove("open");
          render();
          if (opts.onChange) opts.onChange(it.value);
        });
        menu.appendChild(item);
      });
      const current = opts.items.find((it) => it.value === value);
      valueEl.textContent = current ? current.label : "";
    }

    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const wasOpen = root.classList.contains("open");
      closeAllDropdowns();
      if (!wasOpen) root.classList.add("open");
    });

    render();
    return root;
  }

  /* --- clipboard ---------------------------------------------------------------- */

  function copyText(text, toastMsg) {
    const done = () => toast(toastMsg ||
      (window.t ? window.t("common.copied") : "Copied to clipboard"));
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, () => fallbackCopy(text, done));
    } else {
      fallbackCopy(text, done);
    }
  }

  function fallbackCopy(text, done) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      done();
    } catch (e) {
      toast(window.t ? window.t("common.copy-failed")
        : "Copy failed — select the text manually", "warn");
    }
    ta.remove();
  }

  /* --- skeletons ------------------------------------------------------------------ */

  function skeleton(rows) {
    const box = html('<div class="skeleton-card"></div>');
    const count = rows || 6;
    for (let i = 0; i < count; i++) {
      const line = html('<div class="sk sk-row"></div>');
      line.style.height = "38px";
      line.style.margin = "7px 0";
      if (i === 0) line.style.width = "45%";
      box.appendChild(line);
    }
    return box;
  }

  /* --- KPI count-up ---------------------------------------------------------
     Self-contained helper: pages opt in by pointing it at an element that
     holds a plain integer (as formatted by fmtInt's defaults). Animates
     0 -> value over 600ms ease-out, adds the .kpi-flash accent highlight
     while counting (styled in css/motion.css). No polling loops: one
     setTimeout chain, cancelled when the element leaves the DOM, and it
     renders instantly under prefers-reduced-motion.
     Opt-in without touching the page modules: a MutationObserver
     watches each page container and runs the count on .stat-value
     elements that appear with a plain-integer text (data-motion-counted
     marks a done element; re-renders reset it). */

  function countUp(el, value) {
    if (!el || !isFinite(value)) return;
    const target = Math.round(Number(value));
    const reduced = typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduced || target === 0) { el.textContent = fmtInt(target); return; }
    const t0 = performance.now();
    const DUR = 600;
    el.classList.add("kpi-flash");
    setTimeout(function step(now) {
      if (!el.isConnected) { el.classList.remove("kpi-flash"); return; }
      const k = Math.min((now - t0) / DUR, 1);
      const eased = 1 - Math.pow(1 - k, 3); /* ease-out cubic */
      el.textContent = fmtInt(Math.round(target * eased));
      if (k < 1) setTimeout(step, 33, performance.now());
      else setTimeout(() => el.classList.remove("kpi-flash"), 350);
    }, 33, performance.now());
  }

  /* auto-wiring: one observer for the whole document, created lazily on
     the first .content/.page section (both UIs render pages into those) */

  function _countPlainIntegers(root) {
    (root || document).querySelectorAll(".stat-value").forEach((el) => {
      if (el.dataset.motionCounted) return;
      const raw = (el.textContent || "").replace(/[\s,\u00A0]/g, "");
      if (!/^\d+$/.test(raw)) return; /* compound KPI cells stay as-is */
      el.dataset.motionCounted = "1";
      countUp(el, Number(raw));
    });
  }

  let _countTimer = 0;
  function _wireCountUpObserver() {
    if (typeof MutationObserver !== "function") return;
    /* observe every page section: renders happen in whichever section
       is active (dashboard, keys, usage, portal pages), not just the first */
    const targets = document.querySelectorAll(".content, main, body");
    const root = targets[targets.length - 1] || document.body;
    if (!root) return;
    const obs = new MutationObserver(() => {
      /* debounce: page renders rewrite big subtrees at once */
      if (_countTimer) clearTimeout(_countTimer);
      _countTimer = setTimeout(() => {
        _countTimer = 0;
        _countPlainIntegers();
        _staggerCharts();
      }, 60);
    });
    obs.observe(root, { childList: true, subtree: true });
  }

  /* --- chart stagger ------------------------------------------------------
     the grow/pop keyframes live in motion.css
     and this hook adds the inline animation-delay per day column
     (30ms steps by index of the data element among its svg siblings).
     Same MutationObserver as the KPI count: a chart (re)render inside
     .content/.page triggers it; reduced-motion skips (no delay needed
     when the gate kills the animation anyway). */

  function _staggerCharts(root) {
    const reduced = typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduced) return;
    (root || document).querySelectorAll("svg.chart").forEach((svg) => {
      let day = -1;
      svg.querySelectorAll("rect, circle, path").forEach((el) => {
        const cls = el.getAttribute("class") || "";
        if (!/chart-bar|chart-line/.test(cls)) return; /* skip grid/text */
        day += 1;
        el.style.animationDelay = Math.min(day * 30, 900) + "ms";
      });
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => {
      _countPlainIntegers(); _staggerCharts(); _wireCountUpObserver();
    });
  } else {
    _countPlainIntegers(); _staggerCharts(); _wireCountUpObserver();
  }

  load();
  apply();

  return {
    DEFAULTS,
    get settings() { return settings; },
    setSetting,
    resetSettings,
    onChange,
    fmtInt,
    fmtCompact,
    fmtDate,
    fmtShortDate,
    fmtDateTime,
    esc,
    html,
    toast,
    openModal,
    closeModal,
    confirm,
    dropdown,
    copyText,
    skeleton,
    countUp,
  };
})();
