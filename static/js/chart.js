/* ============================================================
   myapi UI — usage chart, own SVG rendering. Transferred from
   the approved mock (chart.js) with field adaptation: it consumes
   {day, in, out} daily entries produced from /v1/usage group_by=day.
   No external libraries. Modes: stacked bars / two lines.
   Hover behavior follows a proven tooltip technique: a single
   mousemove listener, column index
   from pointer X, tooltip gliding via rAF lerp (translate3d), one
   dashed hover line moved by a CSS transform transition.
   ============================================================ */

window.CHART = (function () {
  "use strict";

  const H_DESKTOP = 320;
  const H_MOBILE = 200; /*: compact chart below 768px */
  const M = { top: 14, right: 14, bottom: 28, left: 56 };

  function isMobileViewport() {
    return typeof window.matchMedia === "function" &&
      window.matchMedia("(max-width: 767px)").matches;
  }

  /* hover feel (same recipe as the platform chart tips) */
  const GLIDE_FACTOR = 0.28;
  const EDGE_GAP = 8;
  const CURSOR_GAP = 14;

  function niceMax(v) {
    if (v <= 0) return 1000;
    const pow = Math.pow(10, Math.floor(Math.log10(v)));
    const n = v / pow;
    const step = n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10;
    return step * pow;
  }

  function render(container, daily, mode) {
    const H = isMobileViewport() ? H_MOBILE : H_DESKTOP;
    const width = Math.max(container.clientWidth - 2, 320);
    const plotW = width - M.left - M.right;
    const plotH = H - M.top - M.bottom;
    const colW = plotW / daily.length;
    const yMax = niceMax(Math.max(...daily.map((d) => d.in + d.out), 1));
    const y = (v) => M.top + plotH - (v / yMax) * plotH;
    const x = (i) => M.left + (daily.length === 1 ? plotW / 2 : (i / (daily.length - 1)) * plotW);
    const fmt = window.UI.fmtInt;
    const fdate = window.UI.fmtDate;

    let inner = "";

    /* grid + y labels */
    const ticks = 4;
    for (let t = 0; t <= ticks; t++) {
      const v = (yMax / ticks) * t;
      const gy = y(v);
      inner += '<line class="chart-grid-line" x1="' + M.left + '" y1="' + gy +
        '" x2="' + (width - M.right) + '" y2="' + gy + '"></line>';
      inner += '<text class="chart-axis-text" x="' + (M.left - 8) + '" y="' + (gy + 3) +
        '" text-anchor="end">' + fmt(v) + "</text>";
    }

    /* x labels: ~6 evenly spaced dates; edge labels anchor inward.
       Mobile: thinner ticks — every 3rd day, max 4 labels */
    const mobile = isMobileViewport();
    const xTicks = Math.min(mobile ? 4 : 6, daily.length);
    for (let t = 0; t < xTicks; t++) {
      const i = mobile
        ? Math.min(t * 3, daily.length - 1)
        : Math.round((t / Math.max(xTicks - 1, 1)) * (daily.length - 1));
      const first = i === 0;
      const last = i === daily.length - 1;
      const lx = first ? M.left + 2 : last ? width - M.right - 2 : x(i);
      const anchor = first ? "start" : last ? "end" : "middle";
      inner += '<text class="chart-axis-text" x="' + lx + '" y="' + (H - 8) +
        '" text-anchor="' + anchor + '">' + fdate(daily[i].day) + "</text>";
    }

    if (mode === "lines") {
      const path = (getVal) => daily
        .map((d, i) => (i === 0 ? "M" : "L") + x(i).toFixed(1) + " " + y(getVal(d)).toFixed(1))
        .join(" ");
      inner += '<path class="chart-line line-in" d="' + path((d) => d.in) + '"></path>';
      inner += '<path class="chart-line line-out" d="' + path((d) => d.out) + '"></path>';
      daily.forEach((d, i) => {
        inner += '<circle cx="' + x(i) + '" cy="' + y(d.in) + '" r="2.5" class="chart-bar-in"></circle>';
        inner += '<circle cx="' + x(i) + '" cy="' + y(d.out) + '" r="2.5" class="chart-bar-out"></circle>';
      });
    } else {
      const barW = Math.min(26, Math.max(colW * 0.55, 3));
      daily.forEach((d, i) => {
        const bx = x(i) - barW / 2;
        const hIn = (d.in / yMax) * plotH;
        const hOut = (d.out / yMax) * plotH;
        if (hIn > 0) {
          inner += '<rect class="chart-bar-in" x="' + bx.toFixed(1) + '" y="' + (M.top + plotH - hIn).toFixed(1) +
            '" width="' + barW.toFixed(1) + '" height="' + hIn.toFixed(1) + '" rx="2"></rect>';
        }
        if (hOut > 0) {
          inner += '<rect class="chart-bar-out" x="' + bx.toFixed(1) + '" y="' + (M.top + plotH - hIn - hOut).toFixed(1) +
            '" width="' + barW.toFixed(1) + '" height="' + hOut.toFixed(1) + '" rx="2"></rect>';
        }
      });
    }

    container.innerHTML =
      '<svg class="chart" viewBox="0 0 ' + width + " " + H + '" width="' + width +
      '" height="' + H + '" role="img" aria-label="' +
      (window.t ? window.t("usage.chart") : "Daily token usage") + '">' + inner + "</svg>" +
      /* dashed hover line: a single element gliding via transform transition */
      '<div class="chart-hoverline" aria-hidden="true" style="top:' + M.top +
      "px; height:" + plotH + 'px"></div>' +
      '<div class="chart-tip" hidden><div class="t-date"></div>' +
      '<div class="t-row"><span class="sw in"></span> in <span class="v"></span></div>' +
      '<div class="t-row"><span class="sw out"></span> out <span class="v"></span></div></div>';

    /* --- hover wiring: platform-style glide, no jump ---------------------- */

    const hoverline = container.querySelector(".chart-hoverline");
    const tip = container.querySelector(".chart-tip");
    const tDate = tip.querySelector(".t-date");
    const tIn = tip.querySelectorAll(".t-row .v")[0];
    const tOut = tip.querySelectorAll(".t-row .v")[1];

    let activeIndex = -1;
    const glide = { raf: 0, x: null, y: null, targetX: 0, targetY: 0 };

    function glideStep() {
      glide.raf = 0;
      if (glide.x === null) {
        glide.x = glide.targetX;
        glide.y = glide.targetY;
      }
      glide.x += (glide.targetX - glide.x) * GLIDE_FACTOR;
      glide.y += (glide.targetY - glide.y) * GLIDE_FACTOR;
      tip.style.transform = "translate3d(" + glide.x.toFixed(2) + "px, " +
        glide.y.toFixed(2) + "px, 0)";
      if (Math.abs(glide.targetX - glide.x) > 0.5 ||
          Math.abs(glide.targetY - glide.y) > 0.5) {
        glide.raf = requestAnimationFrame(glideStep);
      }
    }

    function glideTo(left, top) {
      glide.targetX = left;
      glide.targetY = top;
      if (!glide.raf) glide.raf = requestAnimationFrame(glideStep);
    }

    function stopGlide() {
      if (glide.raf) {
        cancelAnimationFrame(glide.raf);
        glide.raf = 0;
      }
      glide.x = null;
      glide.y = null;
    }

    function indexFromPointer(clientX) {
      const rect = container.getBoundingClientRect();
      const relX = clientX - rect.left;
      const idx = Math.floor((relX - M.left) / colW);
      return Math.max(0, Math.min(daily.length - 1, idx));
    }

    function positionTip(clientX, clientY) {
      const rect = container.getBoundingClientRect();
      const tipWidth = tip.offsetWidth;
      const tipHeight = tip.offsetHeight;
      const boxWidth = rect.width;
      let left = clientX - rect.left + CURSOR_GAP;
      if (left + tipWidth > boxWidth - EDGE_GAP) {
        left = clientX - rect.left - CURSOR_GAP - tipWidth;
      }
      left = Math.max(EDGE_GAP, Math.min(boxWidth - tipWidth - EDGE_GAP, left));
      let top = clientY - rect.top - tipHeight / 2;
      top = Math.max(EDGE_GAP, Math.min(rect.height - tipHeight - EDGE_GAP, top));
      glideTo(left, top);
    }

    function showTip(clientX, clientY) {
      const index = indexFromPointer(clientX);
      if (activeIndex !== index) {
        const d = daily[index];
        tDate.textContent = fdate(d.day);
        tIn.textContent = fmt(d.in);
        tOut.textContent = fmt(d.out);
        activeIndex = index;
      }
      if (tip.hidden) {
        tip.classList.remove("is-in");
        void tip.offsetWidth; /* restart the appear animation */
        tip.hidden = false;
        tip.classList.add("is-in");
      }
      positionTip(clientX, clientY);
      hoverline.style.transform = "translateX(" +
        (M.left + (index + 0.5) * colW).toFixed(2) + "px)";
      hoverline.classList.add("is-on");
    }

    function hideTip() {
      stopGlide();
      tip.classList.remove("is-in");
      tip.hidden = true;
      hoverline.classList.remove("is-on");
      activeIndex = -1;
    }

    container.onmousemove = (e) => showTip(e.clientX, e.clientY);
    container.onmouseleave = hideTip;
  }

  return { render };
})();
