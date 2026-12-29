/* ============================================================
   myapi UI — Dashboard page: live stat cards
   from /v1/stats/summary, recent facts from /v1/usage, key-limit
   progress from /v1/keys, Nodes widget (per-provider pulse dots:
   green reachable / red unreachable / gray never tested, latency
   from the shared last-Test cache, sequential "Check all" with a
   spinner, active users from /v1/users, a restart button) and
   KPI cards (keys at ≥75% of their limits + a
   top-5 users spend breakdown, hbar pattern). Skeletons while
   loading, honest empty states.
   ============================================================ */

window.PAGES = window.PAGES || {};
window.NODES = window.NODES || {};

(function () {
  "use strict";

  const UI = window.UI;
  let renderToken = 0; /* stale-render guard: only the latest render writes DOM */

  function pctOf(spent, limit) {
    if (limit === null || limit === undefined || limit <= 0) return 0;
    return Math.min(Math.round((spent / limit) * 100), 999);
  }

  function progressHtml(spent, limit) {
    if (limit === null || limit === undefined) {
      return '<span class="muted">' + window.t("common.no-limit") + "</span>";
    }
    const pct = pctOf(spent, limit);
    const cls = pct >= 100 ? " danger" : pct >= 75 ? " warn" : "";
    return '<div class="progress"><div class="progress-track">' +
      '<div class="progress-fill' + cls + '" style="width:' +
      Math.min(pct, 100) + '%"></div></div>' +
      '<div class="progress-label"><span>' + UI.fmtInt(spent) + "</span><span>" +
      UI.fmtInt(limit) + " · " + pct + "%</span></div></div>";
  }

  function emptyHtml(title, text) {
    return '<div class="empty"><i class="ico ico-usage" aria-hidden="true"></i>' +
      '<div class="empty-title">' + UI.esc(title) + "</div>" +
      '<p class="empty-text">' + UI.esc(text) + "</p></div>";
  }

  function statCard(label, value, sub) {
    return '<div class="card stat-card"><div class="stat-label">' +
      UI.esc(label) + '</div><div class="stat-value">' + value + "</div>" +
      (sub ? '<div class="stat-sub">' + sub + "</div>" : "") + "</div>";
  }

  async function renderDashboard() {
    const token = ++renderToken;
    const box = document.getElementById("dash-content");
    box.innerHTML = "";
    box.appendChild(UI.skeleton(7));

    let summary, usageData, keys, providers, users;
    try {
      const results = await Promise.all([
        window.API.api("/v1/stats/summary"),
        window.API.api("/v1/usage?limit=10"),
        window.API.api("/v1/keys"),
        window.API.api("/v1/providers"),
        window.API.api("/v1/users"),
      ]);
      summary = results[0];
      usageData = results[1];
      keys = results[2].items;
      providers = results[3].items;
      users = (results[4] && results[4].items) || [];
    } catch (e) {
      if (token !== renderToken) return;
      box.innerHTML = emptyHtml(window.t("dash.fail-title"),
        window.t("common.loading-retry"));
      return;
    }
    if (token !== renderToken) return; /* a newer render owns the DOM now */

    const in30 = summary.days30.tokens_in;
    const out30 = summary.days30.tokens_out;

    const recentRows = usageData.items.map((f) =>
      "<tr><td class='nowrap muted'>" + UI.fmtDateTime(f.created_at) + "</td>" +
      "<td>" + UI.esc(f.key_label || "—") + "</td>" +
      "<td class='dim'>" + UI.esc(f.provider_name || "—") + "</td>" +
      "<td class='mono'>" + UI.esc(f.model) + "</td>" +
      "<td class='num'>" + UI.fmtInt(f.tokens_in) + "</td>" +
      "<td class='num'>" + UI.fmtInt(f.tokens_out) + "</td></tr>"
    ).join("");

    const activeKeys = keys.filter((k) => k.status === "active");
    const limitRows = activeKeys
      .map((k) => ({ k, pct: pctOf(k.spent_out, k.limit_out) }))
      .sort((a, b) => b.pct - a.pct)
      .slice(0, 5)
      .map(({ k }) => (
        '<div class="key-limit-row"><div class="top"><span class="kname">' +
        UI.esc(k.label) + '</span><span class="kpct">' + window.t("dash.in") + " " +
        pctOf(k.spent_in, k.limit_in) + "% · " + window.t("dash.out") + " " +
        pctOf(k.spent_out, k.limit_out) + "%</span></div>" +
        progressHtml(k.spent_in, k.limit_in) +
        progressHtml(k.spent_out, k.limit_out) + "</div>"
      )).join("");

    /* Nodes rows — pulse dot by the shared last-Test
       cache (window.NODES.latency, filled by the Providers page
       Test buttons and by Check all below): green reachable,
       red unreachable, gray never tested; latency on the right */
    const providerRows = providers.map((p) => {
      const mark = window.NODES.latency[p.id];
      const dotCls = !mark ? " gray" : mark.reachable ? " ok" : " down";
      const latencyTxt = !mark
        ? window.t("dash.no-ping")
        : mark.reachable
          ? window.t("providers.test.ok", { ms: UI.fmtInt(mark.latency_ms) })
          : window.t("providers.test.unreachable");
      return (
        '<div class="provider-status-row" data-node="' + UI.esc(p.id) + '"><span class="name">' + UI.esc(p.name) + "</span>" +
        (p.enabled
          ? '<span class="chip chip-up"><span class="dot"></span>' + window.t("common.enabled") + "</span>"
          : '<span class="chip chip-disabled">' + window.t("common.disabled") + "</span>") +
        '<span class="pulse-dot' + dotCls + '" aria-hidden="true"><span class="pulse-core"></span></span>' +
        '<span class="latency">' + latencyTxt + "</span></div>"
      );
    }).join("");

    /* Active users — online count from the
       5-minute last-seen window in /v1/stats/summary, plus the
       active/disabled split from /v1/users */
    const activeCount = users.filter((u) => u.status === "active").length;
    const activeUsers = users.length || (summary.users_online || 0)
      ? '<div class="nodes-users"><span class="nodes-users-count">' +
          UI.fmtInt(summary.users_online || 0) + "</span>" +
          '<span class="nodes-users-line">' + window.t("nodes.users-line", {
            active: UI.fmtInt(activeCount),
            disabled: UI.fmtInt(users.length - activeCount),
          }) + '</span><span class="nodes-users-note">' +
          window.t("nodes.users-note") + "</span></div>"
      : "";

    const nodesWidget =
      '<div class="card nodes-card"><div class="card-head"><h2 class="card-title">' +
      window.t("nodes.title") + '</h2><span class="card-hint">' + window.t("nodes.hint") + "</span>" +
      '<span class="card-head-actions"><button class="btn btn-sm btn-secondary" id="nodes-check-all" type="button">' +
      window.t("nodes.check-all") + "</button>" +
      '<button class="btn btn-sm btn-secondary is-disabled" id="nodes-restart" type="button" disabled title="' +
      UI.esc(window.t("nodes.restart-soon")) + '" data-i18n-title="nodes.restart-soon">' +
      window.t("nodes.restart") + "</button></span></div>" +
      '<div class="provider-status" id="nodes-list">' +
      (providers.length ? providerRows
        : '<p class="muted" style="margin:0;font-size:var(--fs-small)">' +
          window.t("nodes.no-providers") + "</p>") +
      "</div>" +
      activeUsers + "</div>";

    /* KPI — active keys at >=75% of either limit */
    const nearLimit = activeKeys.filter((k) =>
      pctOf(k.spent_in, k.limit_in) >= 75 || pctOf(k.spent_out, k.limit_out) >= 75);
    const kpiCard =
      '<div class="card kpi-card"><div class="card-head"><h2 class="card-title">' +
      window.t("kpi.keys-title") + '</h2><span class="card-hint">' +
      window.t("kpi.keys-hint") + "</span></div>" +
      '<div class="kpi-value' + (nearLimit.length ? " is-warn" : "") + '">' +
      nearLimit.length + "</div>" +
      '<p class="kpi-text">' + (nearLimit.length
        ? window.t("kpi.keys-value", { n: nearLimit.length, total: activeKeys.length })
        : window.t("kpi.keys-none")) + "</p>" +
      (nearLimit.length
        ? '<div class="kpi-list">' + nearLimit.slice(0, 5).map((k) =>
            '<div class="kpi-list-row"><span class="kname">' + UI.esc(k.label) + "</span>" +
            '<span class="kpct">in ' + pctOf(k.spent_in, k.limit_in) +
            "% · out " + pctOf(k.spent_out, k.limit_out) + "%</span></div>"
          ).join("") + "</div>"
        : "") +
      "</div>";

    /* top-5 users by tokens out over 30 days — the hbar
       pattern (donor: platform charts.js hbar), per-user spend is
       summed from key rows of /v1/keys */
    const userById = {};
    users.forEach((u) => { userById[u.id] = u; });
    const spendByUser = {};
    keys.forEach((k) => {
      const bucket = k.user_id || "";
      spendByUser[bucket] = (spendByUser[bucket] || 0) + (k.spent_out || 0);
    });
    const topUsers = Object.keys(spendByUser)
      .filter((id) => spendByUser[id] > 0)
      .sort((a, b) => spendByUser[b] - spendByUser[a])
      .slice(0, 5);
    const maxSpend = topUsers.length ? spendByUser[topUsers[0]] : 1;
    const topUsersBlock = topUsers.length
      ? '<div class="kpi-hbar">' + topUsers.map((id) =>
          '<div class="kpi-hbar-row"><span class="kpi-hbar-label">' +
          UI.esc(id ? ((userById[id] && userById[id].username) || id) : window.t("kpi.unassigned")) +
          '</span><span class="kpi-hbar-track"><span class="kpi-hbar-fill" style="width:' +
          Math.max(2, Math.round((spendByUser[id] / maxSpend) * 100)) +
          '%"></span></span><span class="kpi-hbar-value">' +
          UI.fmtInt(spendByUser[id]) + "</span></div>"
        ).join("") + "</div>"
      : '<p class="muted" style="margin:0;font-size:var(--fs-small)">' +
        window.t("kpi.top-users-empty") + "</p>";
    const topUsersCard =
      '<div class="card kpi-card"><div class="card-head"><h2 class="card-title">' +
      window.t("kpi.top-users") + '</h2><span class="card-hint">' +
      window.t("kpi.top-users-hint") + "</span></div>" + topUsersBlock + "</div>";

    const recentTable = usageData.items.length
      ? '<div class="table-wrap" style="border:0"><table class="table"><thead><tr>' +
        "<th>" + window.t("table.time") + "</th><th>" + window.t("table.key") + "</th><th>" +
        window.t("table.provider") + "</th><th>" + window.t("table.model") + "</th>" +
        "<th class='num'>" + window.t("table.in") + "</th><th class='num'>" +
        window.t("table.out") + "</th></tr></thead><tbody>" +
        recentRows + "</tbody></table></div>"
      : emptyHtml(window.t("dash.recent-empty-title"),
          window.t("dash.recent-empty-text"));

    box.innerHTML =
      '<div class="stack">' +
      '<div class="stat-grid">' +
      statCard(window.t("dash.stat.tokens-today"),
        UI.fmtInt(summary.today.tokens_in + summary.today.tokens_out),
        '<span class="in">' + window.t("dash.in") + " " + UI.fmtInt(summary.today.tokens_in) +
        "</span> · <span class='out'>" + window.t("dash.out") + " " +
        UI.fmtInt(summary.today.tokens_out) + "</span>") +
      statCard(window.t("dash.stat.tokens-7d"),
        UI.fmtInt(summary.days7.tokens_in + summary.days7.tokens_out),
        '<span class="in">' + window.t("dash.in") + " " + UI.fmtInt(summary.days7.tokens_in) +
        "</span> · <span class='out'>" + window.t("dash.out") + " " +
        UI.fmtInt(summary.days7.tokens_out) + "</span>") +
      statCard(window.t("dash.stat.requests-today"), UI.fmtInt(summary.today.requests),
        window.t("dash.stat.requests-sub")) +
      statCard(window.t("dash.stat.active-keys"), UI.fmtInt(summary.keys.active),
        window.t("dash.stat.active-keys-sub", { total: UI.fmtInt(summary.keys.total) })) +
      "</div>" +

      '<div class="dash-grid">' +
      '<div class="stack">' +
      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("dash.recent") + "</h2>" +
      '<span class="card-hint">' + window.t("dash.recent-hint", { n: usageData.items.length }) + "</span></div>" +
      recentTable + "</div>" +
      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("dash.key-limits") + "</h2>" +
      '<span class="card-hint">' + window.t("dash.key-limits-hint") + "</span></div>" +
      '<div class="key-limits">' + (limitRows ||
        '<p class="muted" style="margin:0;font-size:var(--fs-small)">' +
        window.t("dash.key-limits-empty") + "</p>") +
      "</div></div></div>" +

      '<div class="stack">' +
      nodesWidget +
      kpiCard +
      topUsersCard +
      '<div class="card"><div class="card-head"><h2 class="card-title">' + window.t("dash.cache") + "</h2>" +
      '<span class="card-hint">' + window.t("dash.cache-hint") + "</span></div>" +
      '<div class="stat-value" style="margin:0">' + UI.fmtInt(summary.cache_read_30d) + "</div>" +
      '<p class="muted" style="margin:8px 0 0;font-size:var(--fs-small)">' +
      window.t("dash.cache-text", { in: UI.fmtInt(in30), out: UI.fmtInt(out30) }) +
      "</p></div>" +
      "</div></div></div>";

    bindNodes(box, providers);
  }

  /* Check all — sequential POST /test per provider with
     a spinner on the button and per-row pulse updates; each answer
     lands in the shared window.NODES.latency cache */
  function bindNodes(box, providers) {
    const btn = box.querySelector("#nodes-check-all");
    if (!btn) return;
    btn.addEventListener("click", async () => {
      if (btn.disabled) return;
      btn.disabled = true;
      const label = btn.textContent;
      let ok = 0;
      let down = 0;
      try {
        for (const p of providers) {
          btn.textContent = window.t("nodes.checking", { name: p.name });
          try {
            const data = await window.API.api(
              "/v1/providers/" + p.id + "/test", { method: "POST" });
            window.NODES.latency[p.id] = {
              reachable: !!data.reachable,
              latency_ms: data.latency_ms || 0,
            };
            if (data.reachable) ok += 1; else down += 1;
          } catch (e) {
            window.NODES.latency[p.id] = { reachable: false, latency_ms: 0 };
            down += 1;
          }
          updateNodeRow(box, p);
        }
        UI.toast(window.t("nodes.check-done",
          { n: providers.length, ok: ok, down: down }),
          down ? "warn" : "ok");
      } finally {
        btn.disabled = false;
        btn.textContent = label;
      }
    });
  }

  /* redraw one provider row after a test answer (pulse + latency) */
  function updateNodeRow(box, p) {
    const row = box.querySelector('#nodes-list [data-node="' + UI.esc(p.id) + '"]');
    if (!row) return;
    const mark = window.NODES.latency[p.id];
    const dot = row.querySelector(".pulse-dot");
    if (dot) {
      dot.classList.toggle("gray", !mark);
      dot.classList.toggle("ok", !!mark && mark.reachable);
      dot.classList.toggle("down", !!mark && !mark.reachable);
    }
    const latency = row.querySelector(".latency");
    if (latency && mark) {
      latency.textContent = mark.reachable
        ? window.t("providers.test.ok", { ms: UI.fmtInt(mark.latency_ms) })
        : window.t("providers.test.unreachable");
    }
  }

  window.PAGES.renderDashboard = renderDashboard;
})();
