"""t231u UI/UX scenarios. Behaviour of the real browser files (web/static/common.js, dashboard.js) is run in Node with a fake fetch / DOM, plus
static checks of the simplified pages. Proves: request timeouts, one retry for loading errors, one in-flight copy per action (no double submit),
Idempotency-Key on every POST, plain titles + the server's fallback on errors, no false "nothing was recorded", stale live data marked stale,
buttons disabled while an action runs, and no unescaped server text in the error UI."""
import json
import re
import subprocess
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web"
COMMON = (WEB / "static" / "common.js").read_text()
DASH = (WEB / "static" / "dashboard.js").read_text()

HARNESS = r"""
const fs = require('node:fs'), vm = require('node:vm');
const calls = [];
let mode = process.argv[2];
function resp(status, obj) { return { ok: status < 400, status, json: async () => obj }; }
const ctx = { console, setTimeout, clearTimeout, AbortController, TextEncoder, crypto: require('node:crypto').webcrypto, URL,
  document: { getElementById: () => null, createElement: () => ({}), }, location: { hash: '' }, Promise,
  fetch: (path, opt) => {
    calls.push({ path, method: (opt && opt.method) || 'GET', headers: (opt && opt.headers) || {} });
    if (mode === 'dedupe') return new Promise((ok) => setTimeout(() => ok(resp(200, { recorded: true })), 80));
    if (mode === 'timeout') return new Promise((ok, no) => { opt.signal.addEventListener('abort', () => { const e = new Error('aborted'); e.name = 'AbortError'; no(e); }); });
    if (mode === 'retry') return calls.length === 1 ? Promise.reject(new TypeError('net')) : Promise.resolve(resp(200, { ok: 1 }));
    if (mode === 'error') return Promise.resolve(resp(422, { error: { code: 'NEW_CODE_X', message: '<img src=x onerror=alert(1)>', scenario_label: 'Send', fallback: 'Check <b>Activity</b> first.' } }));
    if (mode === 'error_known') return Promise.resolve(resp(422, { error: { code: 'SOME_CODE', message: 'm', recorded: false, fallback: 'f' } }));
    if (mode === 'nonobject') return Promise.resolve(resp(200, [1, 2]));
    return Promise.resolve(resp(200, {}));
  } };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + ';this.api=api;this.friendly=friendly;this.setError=setError;this.API_TIMEOUT=API_TIMEOUT;', ctx);
(async () => {
  const out = { mode };
  if (mode === 'dedupe') {
    const [a, b] = await Promise.all([ctx.api('/api/send', { units: '1' }), ctx.api('/api/send', { units: '1' })]);
    await ctx.api('/api/send', { units: '1' });
    out.posts = calls.length; out.same = a === b; out.keys = calls.map((c) => c.headers['Idempotency-Key']);
  } else if (mode === 'timeout') {
    ctx.API_TIMEOUT.POST = 60;
    try { await ctx.api('/api/send', { units: '1' }); } catch (e) { out.code = e.code; out.title = ctx.friendly(e).title; }
  } else if (mode === 'retry') {
    out.body = await ctx.api('/api/overview'); out.gets = calls.length;
  } else if (mode === 'error' || mode === 'error_known') {
    try { await ctx.api('/api/send', { units: '1' }); } catch (e) {
      const el = { setAttribute() {}, className: '', innerHTML: '' }; ctx.setError(el, e); out.html = el.innerHTML; out.f = ctx.friendly(e); }
  } else if (mode === 'nonobject') {
    try { await ctx.api('/api/overview'); out.threw = false; } catch (e) { out.threw = true; out.code = e.data && e.data.error && e.data.error.code; }
  }
  process.stdout.write(JSON.stringify(out));
})();
"""


def node(mode):
    p = subprocess.run(["node", "-e", HARNESS, str(WEB / "static" / "common.js"), mode], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr[-500:]
    return json.loads(p.stdout)


def test_double_click_sends_one_post_with_an_idempotency_key():
    d = node("dedupe")
    assert d["posts"] == 2 and d["same"] is True                     # two simultaneous identical clicks = one request; a later click = a new one
    assert all(re.fullmatch(r"[0-9a-f]{32}", k) for k in d["keys"]) and d["keys"][0] != d["keys"][1]


def test_front_end_delay_times_out_with_a_plain_honest_message():
    d = node("timeout")
    assert d["code"] == "TIMEOUT" and "may still finish" in d["title"] and "Activity" in d["title"]


def test_loading_error_is_retried_once():
    d = node("retry")
    assert d["gets"] == 2 and d["body"] == {"ok": 1}


def test_error_ui_shows_fallback_escaped_and_never_claims_nothing_recorded_when_unknown():
    d = node("error")
    assert "<img" not in d["html"] and "&lt;b&gt;Activity" in d["html"] and "What you can do" in d["html"]
    assert d["f"]["title"] == "That didn't go through. Check Activity before trying again."
    k = node("error_known")
    assert k["f"]["title"] == "That didn't go through. Nothing was recorded." and k["f"]["fallback"] == "f"


def test_a_non_object_answer_is_not_rendered():
    d = node("nonobject")
    assert d["threw"] is True and d["code"] == "BAD_RESPONSE"


def test_dashboard_live_refresh_has_no_overlap_out_of_order_or_silent_staleness():
    assert "OV_BUSY" in DASH and "if (OV_BUSY || document.hidden) return staleCheck();" in DASH
    assert "if (my < OV_APPLIED) return false;" in DASH                       # an older answer never replaces a newer one
    assert "Stale: live update failed" in DASH and "150000" in DASH
    assert "btn.disabled = true" in DASH and 'run(el, path, body, null, b)' in DASH and '$("rc-record"));' in DASH


def test_friendly_titles_cover_the_new_codes_and_internal_is_honest():
    for code in ("TIMEOUT", "BAD_RESPONSE", "IDEMPOTENCY_KEY_REUSED", "DUPLICATE_IN_PROGRESS", "NOT_QUOTED", "ADDRESS_PROOFS_REQUIRED", "BAD_ADDRESS_PROOF"):
        assert f"  {code}:" in COMMON, code
    assert 'INTERNAL: "Something went wrong on our side. Nothing was recorded."' not in COMMON


def test_simplified_pages_keep_real_time_focus_and_accessibility_basics():
    idx = (WEB / "index.html").read_text()
    dash = (WEB / "dashboard.html").read_text()
    assert "/api/overview" not in idx and "price" not in idx.lower()            # logged-out landing shows no prices (read-only mode stays removed)
    for page in ("index.html", "login.html", "signup.html", "dashboard.html"):
        h = (WEB / page).read_text()
        assert '<html lang="en"' in h and 'name="viewport"' in h, page
    assert 'id="live-status"' in dash and 'id="prices-card"' in dash and 'id="more-tools"' in dash
    assert dash.index('id="live-status"') < dash.index('id="more-tools"')       # live data first, other tools folded below
    for s in re.findall(r'src="(/static/[\w.-]+\.js)"', dash):
        assert (WEB / s.lstrip("/")).is_file(), s
