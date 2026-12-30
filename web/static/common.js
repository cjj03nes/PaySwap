"use strict";
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
// t231u front-end hardening:
//   * every request has a timeout (AbortController): GET 25 s, POST 45 s -> code TIMEOUT instead of a page that waits forever;
//   * a GET that fails to load (network, timeout, busy, 5xx) is retried once after a short pause (loading errors);
//   * a POST carries an Idempotency-Key, so the server applies it at most once; a second identical POST while the first is still running is not sent
//     again: it shares the first one's answer (one in-flight copy per action: double clicks cannot double-record);
//   * a JSON answer that is not an object is treated as a bad response (nothing from it is rendered).
const API_TIMEOUT = {GET: 25000, POST: 45000};
const inflight = new Map();
function newRequestId() { try { return crypto.randomUUID().replace(/-/g, ""); } catch (e) { const a = new Uint8Array(16); crypto.getRandomValues(a); return Array.from(a, (b) => b.toString(16).padStart(2, "0")).join(""); } }
async function apiOnce(path, opt, ms) {
  const ctl = typeof AbortController !== "undefined" ? new AbortController() : null;
  const timer = ctl ? setTimeout(() => ctl.abort(), ms) : null;
  let r;
  try { r = await fetch(path, ctl ? Object.assign({}, opt, {signal: ctl.signal}) : opt); }
  catch (e) { const err = new Error(e && e.name === "AbortError" ? "no answer in time" : "server unreachable"); err.code = e && e.name === "AbortError" ? "TIMEOUT" : "NETWORK"; throw err; }
  finally { if (timer) clearTimeout(timer); }
  let j; try { j = await r.json(); } catch (e) { j = {error: {code: "BAD_RESPONSE", message: "HTTP " + r.status}}; }
  if (!j || typeof j !== "object" || Array.isArray(j)) { const err = new Error("HTTP " + r.status); err.data = {error: {code: "BAD_RESPONSE"}}; err.status = r.status; throw err; }
  if (!r.ok) { const err = new Error((j.error && j.error.message) || ("HTTP " + r.status)); err.data = j; err.status = r.status; throw err; }
  return j;
}
const RETRYABLE = (e) => ["NETWORK", "TIMEOUT", "BUSY", "BAD_RESPONSE"].includes(errCode(e)) || (e && e.status >= 500);
async function api(path, body) {
  if (body === undefined) {
    try { return await apiOnce(path, {}, API_TIMEOUT.GET); }
    catch (e) { if (!RETRYABLE(e)) throw e; await new Promise((ok) => setTimeout(ok, 1500)); return apiOnce(path, {}, API_TIMEOUT.GET); }
  }
  const text = JSON.stringify(body), key = path + "\n" + text;
  if (inflight.has(key)) return inflight.get(key);          // the same action is already on its way: share its answer, do not send it twice
  const opt = {method: "POST", headers: {"Content-Type": "application/json", "X-Encreaze": "live", "Idempotency-Key": newRequestId()}, body: text};
  const p = apiOnce(path, opt, API_TIMEOUT.POST).finally(() => inflight.delete(key));
  inflight.set(key, p);
  return p;
}
function fmtUsd(s) {
  if (s === null || s === undefined) return "n/a";
  const n = Number(s);
  if (!isFinite(n)) return esc(s);
  if (n !== 0 && Math.abs(n) < 0.01) return "$" + n.toPrecision(3);
  return "$" + n.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
}
function fmtPrice(s) {
  const n = Number(s); if (!isFinite(n)) return esc(s);
  if (n >= 1) return "$" + n.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 4});
  return "$" + n.toPrecision(4);
}
function fmtUnits(s) {
  const n = Number(s); if (!isFinite(n)) return esc(s);
  if (n === 0) return "0";
  return n.toLocaleString("en-US", {maximumFractionDigits: 9});
}

// Official token logos (t202u): files saved locally under /static/logos/ with their source URLs in /static/logos/manifest.json.
// Assets without a verified official logo get a neutral letter mark; nothing is drawn or invented.
let LOGOS = {};
async function loadLogos() {
  try { const m = await api("/static/logos/manifest.json"); LOGOS = {};
    for (const a of m.assets || []) if (a.status === "official" && /^\/static\/logos\/[A-Za-z0-9._-]+\.png$/.test(a.file || "")) LOGOS[a.symbol] = a.file;
  } catch (e) { LOGOS = {}; }
}
function logoHtml(sym, size) {
  const px = size || 28, f = LOGOS[sym];
  const szCls = "ico-" + ([22, 24, 28, 32, 36].includes(px) ? px : 28);
  if (f) return "<img class='logo " + szCls + "' src='" + esc(f) + "' alt='' width='" + px + "' height='" + px + "' loading='lazy'>";
  const letters = sym === "TOKENIZED-STOCKS" ? "STK" : String(sym || "?").slice(0, 3);
  return "<span class='ico " + szCls + "' title='no verified official logo'>" + esc(letters) + "</span>";
}
function selLogo(sel, resolve) {
  if (!sel) return;
  let el = document.getElementById(sel.id + "-logo");
  if (!el) { el = document.createElement("span"); el.id = sel.id + "-logo"; el.className = "sel-logo"; sel.parentNode.insertBefore(el, sel); sel.classList.add("with-logo");
    sel.addEventListener("change", () => selLogo(sel, resolve)); }
  const sym = resolve ? resolve(sel.value) : sel.value;
  el.innerHTML = sym ? logoHtml(sym, 22) : "";
}

// t222u: plain-language states (loading / preview / pending / confirmed / refused / unavailable) instead of raw errors. No tracking, no storage.
const FRIENDLY = {
  WALLET_EXISTS: "This account already has a wallet. Use your backup file to switch.",
  ADDRESS_TAKEN: "An address in this wallet is already registered elsewhere. Create a new wallet.",
  BAD_PROOF: "The ownership signature didn't check out. Nothing was saved.",
  PROOF_REQUIRED: "The ownership signature is missing. Nothing was saved.",
  CHALLENGE_EXPIRED: "The ownership check expired. Please try again.",
  BAD_ADDRESSES: "The wallet addresses didn't match what ENCREAZE expects. Nothing was saved.",
  UNKNOWN_FIELDS: "Only public addresses are accepted. Nothing was saved.",
  NO_WALLET: "Create your wallet in this browser first.",
  NETWORK: "Can't reach the ENCREAZE server right now. Check that it is running, then try again.",
  LOGIN_REQUIRED: "Please log in to do this.",
  INSUFFICIENT_BALANCE: "Not enough balance for this. Nothing was sent.",
  INSUFFICIENT_PAPER_BALANCE: "Not enough balance for this. Nothing was sent.",
  BAD_ADDRESS: "That address doesn't match this asset's network. Nothing was recorded.",
  SOURCE_FAILURE: "A live price or quote source didn't answer. Nothing was recorded. Try again in a minute.",
  REFUSED_OR_SOURCE_FAILURE: "This was refused, or a live price source didn't answer. Nothing was recorded.",
  BAD_REQUEST: "Some of the details aren't valid. Check the amount and fields.",
  BAD_JSON: "The request couldn't be read. Reload the page and try again.",
  TOO_LARGE: "That request is too large.",
  TOO_MANY_ATTEMPTS: "Too many attempts. Wait 15 minutes, then try again.",
  TOO_MANY_SIGNUPS: "Too many new accounts from this device. Wait 15 minutes, then try again.",
  TOO_MANY_APPROVALS: "This account has reached the paper approval limit.",
  SECRET_REFUSED: "That text looked like a seed phrase or private key, so it was refused and not stored.",
  SIGNATURE_NOT_ACCEPTED: "ENCREAZE never asks you to paste a signature or key. Nothing you typed was stored.",
  UNKNOWN_FUNCTION: "That action can't be approved here.",
  UNKNOWN_CONTRACT: "That paper contract doesn't exist.",
  NOT_TRANSFERABLE: "$pBOT can't be sent: it only exists as paper lots (buy, sell or swap instead).",
  NOT_RECEIVABLE: "$pBOT can't be received: buy or swap into it instead.",
  CATEGORY: "Tokenized Stocks is a category. Pick an individual stock.",
  BAD_CREDENTIALS: "That email and password don't match an account.",
  WEAK_PASSWORD: "Use a password with at least 10 characters.",
  INTERNAL: "Something went wrong on our side. It may not have finished: check Activity before trying again.",
  TIMEOUT: "No answer yet. The action may still finish: check Activity before trying again.",
  BAD_RESPONSE: "The server's answer couldn't be read. Nothing from it is shown. Reload the page.",
  IDEMPOTENCY_KEY_REUSED: "This request id was already used for a different action. Nothing was recorded.",
  DUPLICATE_IN_PROGRESS: "The same action is still being processed. It will only be applied once.",
  BAD_IDEMPOTENCY_KEY: "The request id was not valid. Reload the page and try again.",
  NOT_QUOTED: "No live quote for this pair right now. Nothing was recorded and no price was estimated.",
  ADDRESS_PROOFS_REQUIRED: "Every wallet address must be signed in this browser. Nothing was saved.",
  BAD_ADDRESS_PROOF: "An address signature didn't check out. Nothing was saved. Create the wallet again.",
  WRAPPED_ON_SOLANA_ONLY: "This send is for the Solana-wrapped token on Solana, so the recipient must be a Solana address. Native-chain sends are not made from ENCREAZE. Nothing was recorded.",
  OPERATOR_APPROVAL_REQUIRED: "Waiting for operator approval: positions over the approval threshold are approved by the site operator, not by the account that opened them.",
  RATE_LIMITED: "Too many requests. Wait a minute, then try again.",
  PAUSED: "Paper actions are paused by the operator right now. Nothing was recorded. You can still view prices and balances.",
  SIGNUP_PAUSED: "New sign-ups are paused right now. Please try again later.",
  BUSY: "The server is busy right now. Try again in a few seconds.",
  GUARDRAILS_REFUSED: "The paper guardrails refused this. Nothing was recorded.",
};
// t227u: the server's own text is shown under the title ONLY for codes whose message ENCREAZE writes itself (field checks, address rules, guardrail reasons).
// Codes that could carry upstream or internal text show the plain-language title only.
const SAFE_DETAIL = new Set(["WALLET_EXISTS", "ADDRESS_TAKEN", "BAD_ADDRESSES", "BAD_REQUEST", "BAD_ADDRESS", "WRAPPED_ON_SOLANA_ONLY", "GUARDRAILS_REFUSED", "SECRET_REFUSED", "NOT_TRANSFERABLE", "NOT_RECEIVABLE", "CATEGORY", "WEAK_PASSWORD", "INSUFFICIENT_PAPER_BALANCE"]);
function errCode(e) { return (e && e.data && e.data.error && e.data.error.code) || (e && e.code) || "UNKNOWN"; }
function friendly(e) {
  const code = errCode(e), msg = String((e && e.message) || "").slice(0, 420);
  const ex = (e && e.data && e.data.error) || {};
  // t231u: the server's fallback (what to do next) is ENCREAZE's own text; an unknown code never claims "nothing was recorded" when that isn't known
  return {code, title: FRIENDLY[code] || (ex.recorded === false ? "That didn't go through. Nothing was recorded." : "That didn't go through. Check Activity before trying again."),
          detail: SAFE_DETAIL.has(code) ? msg : "", fallback: typeof ex.fallback === "string" ? ex.fallback.slice(0, 300) : "", scenario: typeof ex.scenario_label === "string" ? ex.scenario_label : ""};
}
const STATE_LABEL = {loading: "Working", preview: "Preview", pending: "Waiting for your wallet signature", confirmed: "Confirmed on-chain", done: "Done", refused: "Refused", unavailable: "Unavailable", info: "Note"};
function setStatus(el, state, title, bodyHtml) {
  if (!el) return;
  el.className = "result st st-" + state;
  el.setAttribute("role", state === "refused" ? "alert" : "status");
  el.innerHTML = "<div class='st-head'><span class='st-dot' aria-hidden='true'></span><b>" + esc(STATE_LABEL[state] || state) + "</b>" + (title ? "<span class='st-title'>" + esc(title) + "</span>" : "") + "</div>" + (bodyHtml || "");
}
function setError(el, e, extraHtml) { const f = friendly(e); setStatus(el, f.code === "NETWORK" || /SOURCE|PAUSED|BUSY|RATE_LIMITED|TIMEOUT|BAD_RESPONSE|NOT_QUOTED|DUPLICATE_IN_PROGRESS/.test(f.code) ? "unavailable" : f.code === "OPERATOR_APPROVAL_REQUIRED" ? "pending" : "refused", f.title, (f.detail ? "<p class='small muted'>" + esc(f.detail) + "</p>" : "") + (f.fallback ? "<p class='small st-fallback'><b>What you can do:</b> " + esc(f.fallback) + "</p>" : "") + (extraHtml || "")); }
function fmtPct(s) { const n = Number(s); return isFinite(n) ? n.toLocaleString("en-US", {maximumFractionDigits: 2}) + "%" : esc(s); }
function fmtBps(s) { const n = Number(s); return isFinite(n) ? (n / 100).toLocaleString("en-US", {maximumFractionDigits: 2}) + "%" : esc(s); }
const PAPER_FEE_NOTE = "Network fee is quoted live before you sign. No gas sponsorship or paymaster exists.";
const LIVE_FEE_NOTE = PAPER_FEE_NOTE;
