/* ============================================================
   myapi user portal — login page wiring.
   POST /portal/login with a raw fetch (NOT the PORTAL.api
   helper): a failed login must show the inline error here, not
   bounce. 401 invalid_credentials -> shake; 403 user_disabled ->
   the disabled-account notice; 429 login_rate_limited ->
   an honest temporary-lock message with the retry
   countdown, the password field is cleared; 200 -> the cookie is
   set by the server, straight to the portal. ?reason=disabled
   pre-explains why the previous session ended.
   ============================================================ */

(function () {
  "use strict";

  const I18N = window.I18N;

  const form = document.getElementById("login-form");
  const userInput = document.getElementById("login-user");
  const passInput = document.getElementById("login-pass");
  const passToggle = document.getElementById("login-pass-toggle");
  const errorBox = document.getElementById("login-error");
  const errorText = document.getElementById("login-error-text");
  const infoBox = document.getElementById("login-info");
  const infoText = document.getElementById("login-info-text");
  const submitBtn = document.getElementById("login-submit");

  /* Show/Hide for the password field — the label and the
     aria attributes come from the dictionary */
  function syncPassToggle() {
    if (!passToggle) return;
    const show = passInput.type === "password";
    const label = window.t(show ? "login.show-password" : "login.hide-password");
    passToggle.textContent = label;
    passToggle.setAttribute("aria-label", label);
    passToggle.setAttribute("title", label);
  }
  if (passToggle) passToggle.addEventListener("click", () => {
    passInput.type = passInput.type === "password" ? "text" : "password";
    syncPassToggle();
    passInput.focus();
  });

  /* i18n: the same server flag gates the switcher here;
     static texts retranslate instantly on a language change */
  fetch("/v1/i18n", { method: "GET" })
    .then((r) => (r.ok ? r.json() : null))
    .then((payload) => {
      I18N.setEnabled(Boolean(payload && payload.data && payload.data.enabled));
      I18N.mountSwitcherInto(document.getElementById("lang-slot"));
      I18N.applyStaticTexts();
      errorText.textContent = window.t("login.error-invalid");
      infoText.textContent = window.t("login.info-disabled");
      userInput.placeholder = window.t("login.username-ph");
      passInput.placeholder = window.t("login.password-ph");
      syncPassToggle();
    })
    .catch(() => { /* flag stays off — EN-only */ });
  I18N.onChange(() => {
    I18N.applyStaticTexts();
    errorText.textContent = window.t("login.error-invalid");
    infoText.textContent = window.t("login.info-disabled");
    userInput.placeholder = window.t("login.username-ph");
    passInput.placeholder = window.t("login.password-ph");
    syncPassToggle();
  });

  /* the admin disabled this account mid-session — say so up front */
  const params = new URLSearchParams(window.location.search);
  if (params.get("reason") === "disabled") {
    infoBox.classList.add("show");
  }

  function showError(message) {
    infoBox.classList.remove("show");
    errorText.textContent = message || window.t("login.error-invalid");
    errorBox.classList.remove("show");
    void errorBox.offsetWidth; /* restart the shake animation */
    errorBox.classList.add("show");
  }

  /* seconds until the temporary login lock lifts —
     (error.details.retry_after); the Retry-After header is the
     fallback, 60 s is the honest default when neither is parseable */
  function retrySeconds(response, payload) {
    let sec = payload && payload.error && payload.error.details
      ? Number(payload.error.details.retry_after) : NaN;
    if (!Number.isFinite(sec) || sec <= 0) {
      sec = Number(response.headers.get("Retry-After"));
    }
    if (!Number.isFinite(sec) || sec <= 0) sec = 60;
    return Math.round(sec);
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const user = userInput.value.trim();
    const pass = passInput.value;

    errorBox.classList.remove("show");
    submitBtn.disabled = true;

    let response;
    try {
      response = await fetch("/portal/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ username: user, password: pass }),
      });
    } catch (err) {
      submitBtn.disabled = false;
      showError(window.t("login.error-reach"));
      return;
    }

    let payload = null;
    try {
      payload = await response.json();
    } catch (err) {
      payload = null;
    }

    if (response.ok && payload && payload.ok === true) {
      window.location.replace("index.html");
      return;
    }

    submitBtn.disabled = false;
    const code = (payload && payload.error && payload.error.code) || "";
    if (response.status === 429 || code === "login_rate_limited") {
      /* honest temporary-lock message instead of the lying
         "Invalid username or password"; clear the password and put
         the focus back for the retry */
      showError(window.t("login.error-rate-limit",
        { sec: retrySeconds(response, payload) }));
      passInput.value = "";
      passInput.focus();
    } else if (response.status === 403 || code === "user_disabled") {
      infoBox.classList.add("show");
      passInput.value = "";
    } else {
      /* uniform 401 for unknown user AND bad password — no username
         probing; network/HTTP oddities get the same text */
      showError(window.t("login.error-invalid"));
      passInput.focus();
      passInput.select();
    }
  });

  userInput.focus();
})();
