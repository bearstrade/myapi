/* ============================================================
   myapi user portal — portal API helper.
   The admin UI talks to /v1/* with window.API; the portal talks
   ONLY to /portal/* with this helper: same envelope parsing and
   toasts, but the session lives in an HttpOnly cookie the JS
   never reads — fetch just carries it same-origin.
   401 (no/expired session) and 403 user_disabled both leave for
   login.html; login.html itself posts with a raw fetch so a bad
   password shows inline instead of bouncing.
   ============================================================ */

window.PORTAL = (function () {
  "use strict";

  /* signed-in identity, filled by main.js at boot */
  const state = { me: null, keys: null };

  function leaveForLogin(reason) {
    /* reason=disabled lets the login page explain WHY the session
       ended (admin disabled the account) — 401 just goes back. */
    const url = reason ? "login.html?reason=" + reason : "login.html";
    window.location.replace(url);
  }

  async function api(path, opts) {
    opts = opts || {};
    const init = {
      method: opts.method || "GET",
      headers: {},
      credentials: "same-origin", /* cookie session — */
    };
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
    /* session ended (expired cookie, disabled or deleted account):
       the server answers 401 unauthorized / 403 user_disabled —
       either way the portal is over, go back to the login page. */
    if (response.status === 401) {
      leaveForLogin("");
      const error = new Error("portal session required");
      error.code = "unauthorized";
      error.status = 401;
      throw error;
    }
    let payload = null;
    try {
      payload = await response.json();
    } catch (e) {
      payload = null; /* non-JSON answer (proxy/html) */
    }
    if (payload && payload.ok === false && payload.error &&
        payload.error.code === "user_disabled") {
      leaveForLogin("disabled");
      const error = new Error(payload.error.message || "user is disabled");
      error.code = "user_disabled";
      error.status = 403;
      throw error;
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

  /* own keys are needed by both My keys and the My usage key filter */
  async function ensureKeys() {
    if (!state.keys) {
      const data = await api("/portal/keys");
      state.keys = data.items;
    }
    return state.keys;
  }

  return { api, ensureKeys, state, leaveForLogin };
})();
