"use strict";
// t222u: first-time sign-in polish. Clear steps, inline checks before sending, a visible progress state (t228u: no wallet is created on the server; the
// owner creates the wallet in their own browser after logging in), and plain-language errors. Nothing typed is stored, logged or tracked in the browser.
(function () {
  const f = document.getElementById("auth-form"), res = document.getElementById("auth-res"), btn = f.querySelector("button[type=submit]");
  const kind = f.dataset.kind;
  const next = new URLSearchParams(location.search).get("next");
  const why = document.getElementById("auth-why");
  if (why && next) { why.hidden = false; }
  function dest() {
    try { if (next && /^\/[^\/\\]/.test(next)) { const u = new URL(next, location.origin); if (u.origin === location.origin) return u.pathname + u.search + u.hash; } } catch (e) { /* fall through */ }
    return "/dashboard";
  }
  function busy(on, label) { btn.disabled = on; btn.textContent = on ? label : (kind === "signup" ? "Create account" : "Log in"); f.setAttribute("aria-busy", on ? "true" : "false"); }
  let timer = null;
  function progress(steps) {
    let i = 0; const t0 = Date.now();
    const tick = () => { const s = Math.round((Date.now() - t0) / 1000); setStatus(res, "loading", steps[Math.min(i, steps.length - 1)], "<p class='small muted'>" + s + " s · please keep this page open.</p>"); };
    tick(); timer = setInterval(() => { if ((Date.now() - t0) > 8000 * (i + 1)) i++; tick(); }, 1000);
  }
  function stop() { if (timer) clearInterval(timer); timer = null; }
  f.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const email = document.getElementById("email").value.trim(), pwEl = document.getElementById("password"), pw = pwEl.value, p2 = document.getElementById("password2");
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) return setStatus(res, "refused", "Enter a valid email address.");
    if (kind === "signup") {
      if (pw.length < 10) return setStatus(res, "refused", "Use a password with at least 10 characters.");
      if (pw !== p2.value) return setStatus(res, "refused", "The two passwords don't match.");
    } else if (!pw) return setStatus(res, "refused", "Enter your password.");
    try {
      if (kind === "signup") {
        busy(true, "Creating account…");
        progress(["Step 1 of 2: creating your account…", "Step 1 of 2: still creating your account…"]);
        await api("/api/auth/signup", {email, password: pw});
        stop();
      }
      busy(true, "Logging in…");
      setStatus(res, "loading", kind === "signup" ? "Step 2 of 2: logging you in…" : "Logging in…");
      await api("/api/auth/login", {email, password: pw});
      setStatus(res, "confirmed", "Logged in as " + email + ". Opening your dashboard…");
      location.href = dest();
    } catch (e) {
      stop(); busy(false);
      if (kind === "signup" && errCode(e) === "BAD_CREDENTIALS") setStatus(res, "refused", "We couldn't log you in with that password.", "<p class='small muted'>If this email already had an account, log in with its existing password instead. <a href='/login'>Go to log in</a></p>");
      else setError(res, e);
    } finally { pwEl.value = ""; if (p2) p2.value = ""; }
  });
})();
