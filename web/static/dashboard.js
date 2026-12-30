"use strict";
let OV = null;

// t286u: this account's generated public receiving addresses (GET /api/account/addresses). Public addresses only.
let ACCT_ADDRS = null;
const RECV_CHAIN_LABEL = {bitcoin: "Bitcoin", solana: "Solana", ethereum: "Ethereum", base: "Base", arbitrum: "Arbitrum", polygon: "Polygon", bnb: "BNB Chain", avalanche: "Avalanche", optimism: "Optimism", cronos: "Cronos", "ethereum-classic": "Ethereum Classic", hyperliquid: "Hyperliquid", robinhood: "Robinhood Chain", stellar: "Stellar", pi: "Pi Network", xrpl: "XRPL", litecoin: "Litecoin", dogecoin: "Dogecoin", tron: "Tron", "bitcoin-cash": "Bitcoin Cash", zcash: "Zcash"};
function recvEntries(sym) {
  if (!ACCT_ADDRS || !ACCT_ADDRS.assets) return [];
  const A = ACCT_ADDRS.assets;
  if (sym === "USDC") return [["USDC-SPL", "Solana (SPL)"], ["USDC-ERC20", "Ethereum (ERC-20)"], ["USDC-Stellar", "Stellar"]].filter(([k]) => A[k] && A[k].address).map(([k, label]) => ({label, chain: A[k].chain, address: A[k].address}));
  if (sym === "USDT") return [["USDT-SPL", "Solana (SPL)"], ["USDT-ERC20", "Ethereum (ERC-20)"], ["USDT-TRC20", "Tron (TRC-20)"]].filter(([k]) => A[k] && A[k].address).map(([k, label]) => ({label, chain: A[k].chain, address: A[k].address}));
  const it = A[sym];
  if (!it || !it.address) return [];
  return [{label: RECV_CHAIN_LABEL[it.chain] || it.chain, chain: it.chain, address: it.address}];
}
function recvInline(a) {
  if (a.category || a.fiat) return "";
  const e = recvEntries(a.symbol);
  if (!e.length) return "";
  return "<div class='recv-inline'>" + e.map((g) => "<div class='recv-line'>" + (e.length > 1 ? "<span class='small muted'>" + esc(g.label) + "</span> " : "") + "<span class='recv-addr'>" + esc(g.address) + "</span> <button type='button' class='btn sm ghost recv-copy' data-copy='" + esc(g.address) + "'>Copy</button></div>").join("") + "</div>";
}
function recvCell(a) {
  if (a.category || a.fiat) return "<td class='recv-cell'><span class='recv-none muted'>—</span></td>";
  const e = recvEntries(a.symbol);
  if (!e.length) return "<td class='recv-cell'><span class='recv-none muted'>" + (ACCT_ADDRS ? "No address generated for this chain" : "Unavailable") + "</span></td>";
  const first = e[0];
  const more = e.length > 1 ? " <span class='small muted'>+" + (e.length - 1) + " more chains</span>" : "";
  return "<td class='recv-cell'><span class='recv-addr' data-recv-chain='" + esc(first.label) + "'>" + esc(first.address) + "</span>" + more +
    " <button type='button' class='btn sm ghost recv-copy' data-copy='" + esc(first.address) + "'>Copy</button></td>";
}
function copyText(btn) {
  const val = btn.getAttribute("data-copy") || "";
  if (!val || !navigator.clipboard || typeof navigator.clipboard.writeText !== "function") return;
  navigator.clipboard.writeText(val).then(() => { const prev = btn.textContent; btn.textContent = "Copied"; setTimeout(() => { btn.textContent = prev; }, 1400); }).catch(() => {});
}
function bindCopyButtons(root) {
  root.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", (ev) => { ev.stopPropagation(); copyText(b); }));
}
function renderGeneratedWallet() {
  const tb = $("pw-generated-rows"); if (!tb) return;
  if (!ACCT_ADDRS || !ACCT_ADDRS.chains) { tb.innerHTML = "<tr><td colspan='3' class='muted'>Receiving addresses unavailable.</td></tr>"; return; }
  const order = ["bitcoin", "solana", "ethereum", "base", "arbitrum", "polygon", "bnb", "avalanche", "optimism", "cronos", "ethereum-classic", "hyperliquid", "robinhood", "stellar", "pi", "xrpl", "litecoin", "dogecoin", "tron", "bitcoin-cash", "zcash"];
  tb.innerHTML = order.filter((c) => ACCT_ADDRS.chains[c]).map((c) => "<tr><td>" + esc(RECV_CHAIN_LABEL[c] || c) + "</td><td><span class='recv-addr'>" + esc(ACCT_ADDRS.chains[c]) + "</span></td><td><button type='button' class='btn sm ghost recv-copy' data-copy='" + esc(ACCT_ADDRS.chains[c]) + "'>Copy</button></td></tr>").join("");
  bindCopyButtons(tb);
}
const $ = (id) => document.getElementById(id);
function show(el, obj, ok) { setStatus(el, ok ? "info" : "refused", "", "<pre class='plain'>" + esc(typeof obj === "string" ? obj : JSON.stringify(obj, null, 1)) + "</pre>"); }
// t222u: results are shown as plain-language states with formatted numbers (no raw JSON / exception text); ghostSign = PAPER approval record
const LABELS = {event: "Event", asset: "Asset", units: "Amount", to_address: "To", in_asset: "From", in_units: "From amount", out_asset: "To", out_units: "You get", pay_asset: "Pay with",
  pay_amount: "Pay amount", pay_usd: "Pay (USD)", price_usd: "Price", lot: "Lot", pbot_units: "$pBOT units", received: "Received", usd_delivered_to_target_leg: "Delivered (USD)", rule_applied: "Rule",
  product: "Product", asset_in: "Deposit asset", amount_in: "Deposit amount", usdc_principal: "Principal (USDC)", stored_as: "Stored as", backing_token: "Backing", backing_units: "Backing units",
  backing_price_usd: "Backing price", returned_usdc: "Returned (USDC)", shortfall_usd: "Shortfall", reserve_topup_usd: "Reserve top-up", interest_usd: "Interest", fee_usd: "Fee",
  protection_status: "Protection", status: "Status", id: "Position", seq: "Ledger record", path: "Route", refused: "Refused", reason: "Reason", note: "Note"};
const UNIT_KEYS = new Set(["units", "in_units", "out_units", "pay_amount", "backing_units", "pbot_units", "usdc_principal", "returned_usdc", "amount_in"]);
function fmtVal(k, v) {
  if (v === null || v === undefined || v === "") return "";
  if (typeof v === "object") { const t = Array.isArray(v) ? v.map((x) => typeof x === "object" ? Object.values(x).join(" ") : x).join(" → ") : Object.entries(v).map(([a, b]) => a.replace(/_/g, " ") + " " + (typeof b === "object" ? JSON.stringify(b) : b)).join(" · "); return esc(t.slice(0, 220)); }
  if (/_usd$/.test(k) || k === "fee_usd") return fmtUsd(v);
  if (UNIT_KEYS.has(k)) return esc(fmtUnits(v));
  if (k === "to_address") return "<span class='mono'>" + esc(v) + "</span>";
  return esc(String(v).slice(0, 220));
}
function summaryHtml(r) {
  const rows = [];
  for (const k of Object.keys(LABELS)) if (r[k] !== undefined && r[k] !== null && r[k] !== "" && typeof r[k] !== "boolean") rows.push([LABELS[k], fmtVal(k, r[k])]);
  if (r.quote) { const q = r.quote; rows.push(["Quote", esc((q.source || "") + (q.out_units ? " · " + fmtUnits(q.out_units) + " out" : ""))]);
    if (q.price_impact_pct !== undefined) rows.push(["Price impact", fmtPct(q.price_impact_pct)]); if (q.slippage_bps !== undefined) rows.push(["Max slippage", fmtBps(q.slippage_bps)]);
    if (q.route) rows.push(["Venue route", fmtVal("route", q.route)]); }
  rows.push(["Network fee", esc((r.fees && (r.fees.network_fee_usd || r.fees.network_fee)) || LIVE_FEE_NOTE)]);
  if (r.confirmation) rows.push(["Confirm", esc("Amount " + (r.confirmation.amount || r.units || r.in_units || "") + " · destination " + (r.confirmation.destination || r.to_address || ""))]);
  if (r.signature || r.hash) rows.push(["Signature", "<span class='mono'>" + esc(r.signature || r.hash) + "</span>" + (r.explorer ? " · <a href='" + esc(r.explorer) + "' target='_blank' rel='noopener'>explorer</a>" : "")]);
  else rows.push(["On-chain", r.dry_run ? "Preview only. Nothing is signed until you approve in your wallet." : "Waiting for your wallet signature."]);
  // t236u: the regular swap shows the same live display as the cross-chain quote (route, gas, liquidity; unavailable when a source gives none)
  const extra = r.checks && window.XCHAIN_UI ? window.XCHAIN_UI.checksHtml(r) : "";
  if (r.fees && r.fees.network_estimate_usd) rows.push(["Live network estimate", "$" + esc(r.fees.network_estimate_usd)]);
  return "<div class='kv small'>" + rows.map(([a, b]) => "<div>" + esc(a) + "</div><div>" + b + "</div>").join("") + "</div>" + extra;
}
// t236u: a DEX-quoted swap executes only the live quote that was shown (Preview), for the same inputs, within its time window
function quoteSig(body) { const b = Object.assign({}, body); delete b.dry_run; delete b.quote_id; return JSON.stringify(b); }
function needsShownQuote(path, body) { return path === "/api/swap" && body.source && body.source.startsWith("wallet:") && body.to !== "pBOT"; }
const GS_FN = {"/api/send": "send", "/api/swap": "swap", "/api/receive": "receive", "/api/farm/deposit": "farm_deposit", "/api/stake/deposit": "stake_deposit", "/api/protection/enable": "protection_enable",
  "/api/optimizer/deposit": "optimizer_deposit", "/api/optimizer/use": "optimizer_use", "/api/interop/route": "interop_route"};
function gsAmount(path, body, r) { return r.units || r.in_units || r.pay_amount || r.amount_in || r.usdc_principal || body.units || (body.allocations && body.allocations[0] && body.allocations[0].amount_usd) || r.fee_usd || ""; }
function gsAsset(body, r) { const s = body.asset || (body.source && body.source.startsWith("wallet:") ? body.source.slice(7) : "") || r.asset || r.in_asset || r.pay_asset || ""; return s; }
async function ghostApproveAndRecord(el, path, body, after) {
  const real = Object.assign({}, body); delete real.dry_run;
  if (needsShownQuote(path, real) && el.dataset.quoteId) { real.quote_id = el.dataset.quoteId; delete el.dataset.quoteId; }
  setStatus(el, "loading", "Waiting for your wallet to sign the confirmation, then the live action…");
  let g;
  try { g = await api("/api/ghostsign", {function: GS_FN[path], amount: String(el.dataset.gsAmount), asset: el.dataset.gsAsset || undefined}); }
  catch (e) { return setError(el, e); }
  try {
    let r = await api(path, real);
    if (r.status === "awaiting_signature") {
      const signed = await signLiveTransaction(r);
      r = await api(path, {intent_id: r.intent_id, signed_tx: signed, quote_id: real.quote_id});
    }
    setStatus(el, "confirmed", "Signed in your wallet and submitted on-chain.",
      "<div class='kv small'><div>ghostSign</div><div>record #" + esc(g.seq) + " · " + esc(g.function_label) + " · " + esc(fmtUnits(g.amount)) + (g.asset ? " " + esc(g.asset) : "") + "<br><span class='mono small muted'>" + esc(String(g.signature || "").slice(0, 34)) + "…</span> <span class='small muted'>(wallet signature)</span></div></div>" + summaryHtml(r));
    await refresh(); renderGhost(); if (after) after(); }
  catch (e) { setError(el, e, "<p class='small muted'>Your ghostSign approval #" + esc(g.seq) + " was recorded, but the action itself was refused, so nothing else changed.</p>"); renderGhost(); }
}
async function signLiveTransaction(r) {
  const chain = r.chain || (r.confirmation && r.confirmation.chain) || "solana";
  if (chain === "solana") {
    const provider = (window.phantom && window.phantom.solana) || window.solana;
    if (!provider || !provider.signTransaction) throw Object.assign(new Error("Connect Phantom or Solflare to sign this transaction."), {data: {error: {code: "WALLET_REQUIRED"}}});
    const raw = Uint8Array.from(atob(r.unsigned_tx_b64), (c) => c.charCodeAt(0));
    const tx = { serialize: () => raw };
    const signed = await provider.signTransaction(tx);
    const bytes = signed.serialize ? signed.serialize() : signed;
    let s = ""; for (const b of bytes) s += String.fromCharCode(b); return btoa(s);
  }
  if (chain === "ethereum" && window.ethereum && r.tx_params) {
    return await window.ethereum.request({method: "eth_sendTransaction", params: [r.tx_params]});
  }
  throw Object.assign(new Error("Connect a wallet for " + chain + " to sign this transaction."), {data: {error: {code: "WALLET_REQUIRED"}}});
}
async function run(el, path, body, after, btn) {
  if (!body.dry_run && needsShownQuote(path, body)) {
    if (!el.dataset.quoteId || el.dataset.quoteSig !== quoteSig(body) || Date.now() > Number(el.dataset.quoteUntil || 0)) {
      return setStatus(el, "refused", "Preview the live quote first.", "<p class='small muted'>Route, gas and liquidity are shown before anything executes. A preview is valid for 90 seconds.</p>"); }
    body.quote_id = el.dataset.quoteId; delete el.dataset.quoteId;
  }
  if (btn) { if (btn.disabled) return; btn.disabled = true; btn.setAttribute("aria-busy", "true"); }   // t231u: no second click while the first runs
  try { return await runInner(el, path, body, after); } finally { if (btn) { btn.disabled = false; btn.removeAttribute("aria-busy"); } }
}
async function runInner(el, path, body, after) {
  setStatus(el, "loading", body.dry_run ? "Getting a preview from live sources… this can take a few seconds." : "Recording… live sources can take a few seconds.");
  try { const r = await api(path, body);
    if (body.dry_run) {
      if (r.quote_id) { el.dataset.quoteId = r.quote_id; el.dataset.quoteSig = quoteSig(body); el.dataset.quoteUntil = String(Date.now() + (Number(r.expires_in_s) || 90) * 1000 - 3000); }
      const fn = GS_FN[path], amt = gsAmount(path, body, r);
      const gs = fn && amt && Number(amt) > 0 ? "<div class='actions'><button class='btn sm' data-gs-go>Confirm amount, fees and destination, then sign</button></div><p class='small muted'>Check the amount, fees and destination. Your browser wallet signs the transaction. ENCREAZE never holds your keys.</p>" : "";
      setStatus(el, "preview", "Nothing is sent yet. Check the amount, fees and destination.", summaryHtml(r) + gs);
      const b = el.querySelector("[data-gs-go]");
      if (b) { el.dataset.gsAmount = String(amt); el.dataset.gsAsset = gsAsset(body, r);
        b.onclick = () => { setStatus(el, "pending", "Sign " + fmtUnits(amt) + (el.dataset.gsAsset ? " " + el.dataset.gsAsset : "") + " for " + fn.replace(/_/g, " ") + "?",
          summaryHtml(r) + "<div class='actions'><button class='btn sm' data-gs-yes>Sign in wallet</button><button class='btn sm ghost' data-gs-no>Cancel</button></div>");
          el.querySelector("[data-gs-yes]").onclick = () => ghostApproveAndRecord(el, path, body, after);
          el.querySelector("[data-gs-no]").onclick = () => setStatus(el, "info", "Cancelled. Nothing was sent."); }; }
    } else { setStatus(el, "confirmed", r.explorer ? "Confirmed on-chain." : "Submitted.", summaryHtml(r)); await refresh(); if (after) after(); }
  } catch (e) { setError(el, e, e.data && e.data.error && e.data.error.quote ? summaryHtml({quote: e.data.error.quote}) : ""); }
}
function optionList(sel, items, keep) { const v = sel.value; sel.innerHTML = items.map(([val, txt]) => "<option value='" + esc(val) + "'>" + esc(txt) + "</option>").join(""); if (keep && [...sel.options].some((o) => o.value === v)) sel.value = v; }
function renderBalance() {
  const b = OV.balance; $("total").textContent = fmtUsd(b.total_usd);
  $("denom").textContent = "";
  const br = b.breakdown; $("breakdown").innerHTML = [["Connected wallets (on-chain)", br.onchain_usd], ["Deposits & swaps (paper)", br.wallet_usd], ["$pBOT engine lots", br.token_engine_lots_usd], ["Farm & stake principal", br.farm_stake_principal_usd]].map(([k, v]) => "<div class='chip'><span class='muted'>" + k + "</span><b>" + fmtUsd(v) + "</b></div>").join("");
  $("incomplete").innerHTML = (b.incomplete.length ? "<div class='warn'>Not counted, price source failed: " + b.incomplete.map((x) => esc(x.symbol + " " + x.amount + " (" + x.reason + ")")).join("; ") + "</div>" : "") +
    ((b.onchain_unavailable || []).length ? "<div class='warn'>Not counted, chain could not be read: " + b.onchain_unavailable.map((x) => esc(x.chain + " " + x.address.slice(0, 6) + "… (" + x.reason + ")")).join("; ") + "</div>" : "");
  const oc = (b.onchain || []).filter((x) => x.status === "ok");
  $("basis").textContent = b.priced_at ? "Prices as of " + new Date(b.priced_at).toLocaleTimeString() : "";
}
function priceCell(p) {
  if (p.status === "ok") return fmtPrice(p.usd) + (p.measured === false ? " *" : "");
  if (p.status === "category") return "<span class='muted'>n/a (category)</span>";
  return "<span class='err-t' title='" + esc(p.reason || "") + "'>unavailable</span>";
}
// t239u: [Categories] on the supported assets: Cryptocurrencies, Stocks, Fiat ("" = all)
let ASSET_CAT = "";
function renderCategories() {
  const el = $("asset-categories"); if (!el) return;
  const cats = OV.categories || [];
  const total = OV.assets.length;
  el.innerHTML = "<span class='small muted align-center'>[Categories]</span>" + [["", "All", total]].concat(cats.map((c) => [c.category, c.category, c.count])).map(([k, label, n]) =>
    "<button type='button' class='chip cat-chip" + (ASSET_CAT === k ? " is-active" : "") + "' role='tab' aria-selected='" + (ASSET_CAT === k) + "' data-cat='" + esc(k) + "'><b>" + esc(label) + "</b>" + esc(n) + " assets</button>").join("");
  el.querySelectorAll(".cat-chip").forEach((b) => b.addEventListener("click", () => { ASSET_CAT = b.dataset.cat; renderCategories(); renderAssets(); }));
  const fiat = cats.find((c) => c.category === "Fiat");
  if ($("asset-categories-note")) $("asset-categories-note").textContent = fiat ? "Fiat: foreign currencies from Frankfurter (https://frankfurter.dev), USD is the base. Base rate = USDDenomination / USD = USD value of 1 unit = 1 / Frankfurter rate (units per 1 USD). Fiat is listed and priced, with default principal protection quotes; it is not a wallet or swap asset." : "";
}
function renderAssets() {
  renderCategories();
  const kids = OV.assets.filter((a) => a.parent);
  const rows = [];
  for (const a of OV.assets) { if (a.parent) continue; rows.push(a); if (a.category) rows.push(...kids.filter((k) => k.parent === a.symbol)); }
  const shown = ASSET_CAT ? rows.filter((a) => a.asset_category === ASSET_CAT) : rows;
  $("assets").innerHTML = shown.map((a) => {
    const p = a.price || {};
    const bal = a.category ? "<span class='muted'>n/a</span>" : a.balance_usd === null ? "<span class='err-t'>price unavailable</span>" : fmtUsd(a.balance_usd);
    const sym = a.symbol === "pBOT" ? "$pBOT" : a.category ? "—" : "$" + a.symbol;
    const num = a.sub_order || a.order, indent = a.parent ? " class='pl-26'" : "";
    const flag = a.mint_verified === false ? " <span class='err-t small'>(mint unverified)</span>" : "";
    const sep = "";
    return sep + "<tr class='asset" + (a.parent ? " sub" : "") + "' data-sym='" + esc(a.symbol) + "'><td class='muted'>" + esc(num) + "</td><td class='asset-name" + (a.parent ? " pl-26" : "") + "'>" + logoHtml(a.symbol) + esc(a.name) + flag + recvInline(a) + (a.category ? " <span class='small muted'>(" + kids.length + " individual stocks below)</span>" : "") + "</td><td class='sym'>" + esc(sym) +
      "</td><td class='small muted'>" + esc(a.native_chain || (a.category ? "various" : a.fiat ? "fiat (no chain)" : "")) + "</td><td class='num'>" + (a.category ? "—" : fmtUnits(a.amount)) + "</td><td class='num'>" + bal + "</td><td class='num'>" + priceCell(p) + "</td>" + recvCell(a) + "</tr>";
  }).join("");
  document.querySelectorAll("tr.asset").forEach((tr) => tr.addEventListener("click", () => { location.hash = "asset=" + tr.dataset.sym; }));
  bindCopyButtons($("assets"));
}
function renderForms() {
  const all = OV.assets.filter((a) => !a.category && !a.fiat).map((a) => [a.symbol, (a.symbol === "pBOT" ? "$pBOT" : a.symbol) + " · " + a.name]);
  optionList($("rc-asset"), all, true);
  const wal = OV.assets.filter((a) => a.symbol !== "pBOT" && !a.category && !a.fiat).map((a) => [a.symbol, a.symbol + " (wallet " + fmtUnits(a.wallet_units) + ")"]);
  optionList($("sd-asset"), wal, true);
  sendNet();
  const from = wal.map(([s, t]) => ["wallet:" + s, t]).concat(OV.lots.map((l) => ["lot:" + l.lot, "lot " + l.lot + " · " + fmtUnits(l.units) + " " + l.asset]));
  optionList($("sw-from"), from, true); optionList($("sw-to"), all, true);
  for (const kind of ["farm", "stake"]) { const s = $(kind + "-asset"); if (s) optionList(s, wal, true); }
  const fromSym = (v) => v.startsWith("wallet:") ? v.slice(7) : v.startsWith("lot:") ? ((OV.lots.find((l) => "lot:" + l.lot === v) || {}).asset || "") : v;
  for (const id of ["rc-asset", "sd-asset", "sw-to", "farm-asset", "stake-asset"]) selLogo($(id));
  selLogo($("sw-from"), fromSym);
  renderReceive();
}
async function renderReceive() {
  try { const r = await api("/api/receive/" + encodeURIComponent($("rc-asset").value));
    const gen = recvEntries($("rc-asset").value);
    const extra = $("rc-extra"); if (extra) extra.innerHTML = "";
    if (!r.address && gen.length) {
      $("rc-addr").textContent = gen[0].address;
      $("rc-label").textContent = "Receiving address — " + $("rc-asset").value + " on " + gen[0].label;
      $("rc-path").textContent = "";
      $("rc-chain-box").style.display = "none";
      if (extra && gen.length > 1) extra.innerHTML = gen.slice(1).map((g) => "<div class='recv-line'><span class='small muted'>" + esc(g.label) + "</span><span class='recv-addr'>" + esc(g.address) + "</span><button type='button' class='btn sm ghost recv-copy' data-copy='" + esc(g.address) + "'>Copy</button></div>").join("");
      if (extra) bindCopyButtons(extra);
      $("rc-note").textContent = "Account receiving address generated when this account was created.";
      return;
    }
    if (!r.address && !gen.length && ACCT_ADDRS) {
      $("rc-addr").textContent = "No receiving address is generated for this asset's chain.";
    } else {
    $("rc-addr").textContent = r.address || (r.wallet_status === "not_created" ? "Create your wallet first (Your wallet, above). You hold the keys." : "No receive address on file for this chain");
    }
    $("rc-label").textContent = r.asset_address ? "Asset address — this account's own " + r.symbol + " address on " + r.network + " (receivable address)" :
      (r.personal && r.address ? "Receivable address — this account's own personal address" : "Receivable address");
    $("rc-path").textContent = r.asset_path ? "derivation path " + r.asset_path : "";
    $("rc-chain-box").style.display = r.chain_address ? "" : "none";
    if (r.chain_address) { $("rc-chain-label").textContent = "Chain address — this account's " + r.network + " address"; $("rc-chain").textContent = r.chain_address; $("rc-chain-path").textContent = "derivation path " + r.chain_path; }
    $("rc-note").textContent = (r.network ? r.network + " · " : "") + r.note + (r.connected_wallet ? " · Your connected Solana wallet: " + r.connected_wallet.address : "") + (r.native && r.native.connected_wallet ? " · Your connected " + r.native.chain + " wallet: " + r.native.connected_wallet : ""); }
  catch (e) { $("rc-addr").textContent = friendly(e).title; }
}
function farmPane(kind) {
  const label = kind === "farm" ? "Farm" : "Stake";
  $("pane-" + kind).innerHTML = "<div class='row2'><div><label>Deposit asset</label><select id='" + kind + "-asset'></select></div><div><label>Amount</label><input id='" + kind + "-units' inputmode='decimal' placeholder='0.0'></div></div>" +
    "<label>Backing</label><select id='" + kind + "-backing'><option value=''>automatic (USYC first, then USDY)</option><option value='usyc'>USYC</option><option value='usdy'>USDY</option></select>" +
    "<div class='actions'><button class='btn sm ghost' data-run='" + kind + "' data-dry='1'>Preview</button><button class='btn sm' data-run='" + kind + "'>Record " + label.toLowerCase() + " deposit (paper)</button></div>" +
    "<p class='small muted' id='" + kind + "-split'></p><div class='result' id='" + kind + "-res'></div><h3>Positions</h3><div id='" + kind + "-pos' class='small muted'>Loading…</div>";
}
async function renderFarm() {
  try { const f = await api("/api/farm");
    for (const kind of ["farm", "stake"]) {
      $(kind + "-split").textContent = "Stored as " + f.stored_as + ". Interest: " + f.split[kind] + ".";
      const ps = f.positions.filter((p) => p.product === kind);
      $(kind + "-pos").innerHTML = ps.length ? "<table><thead><tr><th>ID</th><th>Deposit</th><th class='num'>Principal</th><th>Backing</th><th>Status</th><th></th></tr></thead><tbody>" + ps.map((p) =>
        "<tr><td class='mono'>" + esc(p.id) + "</td><td>" + esc(p.deposit) + "</td><td class='num'>" + fmtUsd(p.principal_usdc) + "</td><td>" + esc(p.backing_units + " " + p.backing_token) + "</td><td>" + esc(p.status + (p.approved ? "" : " (waiting for operator approval)")) + "</td><td>" +
        (p.status === "open" ? (p.approved ? "<button class='btn sm ghost' data-farm='accrue' data-id='" + esc(p.id) + "'>Accrue</button> <button class='btn sm ghost' data-farm='withdraw' data-id='" + esc(p.id) + "'>Withdraw</button>" : "<span class='small muted' title='Positions over the approval threshold are approved by the site operator, not by the account that opened them'>Waiting for operator approval</span>") : "") + "</td></tr>").join("") + "</tbody></table>" : "No " + kind + " positions in the site ledger.";
    }
    document.querySelectorAll("[data-farm]").forEach((b) => b.addEventListener("click", () => { const kind = f.positions.find((p) => p.id === b.dataset.id).product; run($(kind + "-res"), "/api/farm/" + b.dataset.farm, {id: b.dataset.id}); }));
  } catch (e) { for (const k of ["farm", "stake"]) $(k + "-pos").textContent = friendly(e).title; }
}
function collect(kind, dry) {
  if (kind === "send") return ["/api/send", {asset: $("sd-asset").value, units: $("sd-units").value, to: $("sd-to").value.trim(), memo: $("sd-memo").value, dry_run: dry}, $("sd-res")];
  if (kind === "swap") { const b = {source: $("sw-from").value, to: $("sw-to").value, dry_run: dry, principal_protection: $("sw-protect").checked}; if ($("sw-units").value) b.units = $("sw-units").value; if ($("sw-backing").value) b.backing = $("sw-backing").value; return ["/api/swap", b, $("sw-res")]; }
  const b = {asset: $(kind + "-asset").value, units: $(kind + "-units").value, dry_run: dry}; if ($(kind + "-backing").value) b.backing = $(kind + "-backing").value;
  return ["/api/" + kind + "/deposit", b, $(kind + "-res")];
}
function kv(obj) { return "<div class='kv'>" + Object.entries(obj).map(([k, v]) => "<div>" + esc(k) + "</div><div>" + v + "</div>").join("") + "</div>"; }
async function renderEco() {
  if (!$("eco-token")) return;   // t229u: ecosystem panels removed from the simple dashboard (data stays in the API)
  const [tok, prot, opt, res, eco, act] = await Promise.allSettled([api("/api/token"), api("/api/protection"), api("/api/optimizer"), api("/api/reserves"), api("/api/ecosystem"), api("/api/activity")]);
  if (tok.status === "fulfilled") { const t = tok.value;
    $("eco-token").innerHTML = "<h2>$pBOT token</h2>" + kv({Name: esc(t.name), Symbol: esc(t.symbol), "Max supply": esc(fmtUnits(t.max_supply)), Decimals: esc(t.decimals), Price: t.price.status === "ok" ? fmtPrice(t.price.usd) + " <span class='small muted'>(paper rule, not a market price)</span>" : "<span class='err-t'>" + esc(t.price.reason) + "</span>",
      "Circulating (site ledger)": esc(fmtUnits(t.circulating_pbot_all_partners)), "Your lots": esc(t.your_lots.length), Operations: esc(t.operations.join(", ")), Status: "not launched · paper only"}) +
      "<p class='small muted'>Buy: Swap tab, SOL/USDC → $pBOT. Sell / swap: Swap tab, from a lot.</p>";
  } else $("eco-token").innerHTML = "<h2>$pBOT token</h2><p class='err-t'>" + esc(friendly(tok.reason).title) + "</p>";
  if (prot.status === "fulfilled") { const p = prot.value;
    $("eco-protection").innerHTML = "<h2>Principal protection</h2>" + kv({Status: p.protection_enabled ? "<span class='ok-t'>ENABLED</span> (since seq " + esc(p.since_seq) + ")" : "not enabled", Fee: "$" + esc(p.fee_usd) + " once per holder → reserves", "Held (ring-fenced)": fmtUsd(p.holder_held_usd), "Counted in bet pool": fmtUsd(p.holder_still_counted_in_bet_pool_usd), Backings: "USDY · USYC · OUSG · USDC"}) +
      (p.protection_enabled ? "" : "<div class='actions'><select id='pp-pay' class='w-auto'><option>USDC</option><option>SOL</option></select><button class='btn sm ghost' id='pp-prev'>Preview</button><button class='btn sm' id='pp-go'>Enable ($20)</button></div>") +
      (p.lots.length ? "<h3>Lots</h3><table><tbody>" + p.lots.map((l) => "<tr><td class='mono'>" + esc(l.lot) + "</td><td>" + esc(fmtUnits(l.units) + " " + l.asset) + "</td><td>" + (l.principal_protected ? "protected" : "no backing") + "</td><td><button class='btn sm ghost' data-lot='" + esc(l.lot) + "'>Interest</button></td></tr>").join("") + "</tbody></table>" : "<p class='small muted'>No lots yet.</p>") +
      "<div class='actions'><button class='btn sm ghost' id='pp-backings'>Load live backing prices</button></div><div class='result' id='pp-res'></div>";
    if ($("pp-go")) { $("pp-prev").onclick = () => run($("pp-res"), "/api/protection/enable", {pay_asset: $("pp-pay").value, dry_run: true}); $("pp-go").onclick = () => run($("pp-res"), "/api/protection/enable", {pay_asset: $("pp-pay").value}); }
    document.querySelectorAll("[data-lot]").forEach((b) => b.onclick = () => run($("pp-res"), "/api/protection/interest", {lot: b.dataset.lot, dry_run: true}));
    $("pp-backings").onclick = async () => { const el = $("pp-res"); el.className = "result ok"; el.textContent = "Loading…"; try { const d = await api("/api/protection/backings"); show(el, d.backings.map((b) => b.symbol + ": " + (b.price.status === "ok" ? "$" + b.price.usd + " · " + b.price.source : "SOURCE FAILED · " + b.price.reason) + (b.automatic_choice ? " · automatic" : " · only when named")).join("\n"), true); } catch (e) { show(el, e.message, false); } };
  } else $("eco-protection").innerHTML = "<h2>Principal protection</h2><p class='err-t'>" + esc(friendly(prot.reason).title) + "</p>";
  if (opt.status === "fulfilled") { const o = opt.value; const h = o.holders[0] || {held_protected_usd: "0", available_for_use_usd: "0", deployed_usd: "0"};
    const venues = Object.entries(OV.venues).filter(([k, v]) => v.usable).map(([k]) => k);
    $("eco-optimizer").innerHTML = "<h2>Prediction market optimizer</h2>" + kv({"Available for use": fmtUsd(h.available_for_use_usd), "Held (protected)": fmtUsd(h.held_protected_usd), Deployed: fmtUsd(h.deployed_usd),
      "Used by venue": Object.keys(o.used_by_venue_usd).length ? esc(Object.entries(o.used_by_venue_usd).map(([k, v]) => k + " $" + v).join(", ")) : "none"}) +
      "<h3>Deposit</h3><div class='row2'><select id='op-asset'>" + OV.pay_assets.map((a) => "<option>" + esc(a) + "</option>").join("") + "</select><input id='op-units' inputmode='decimal' placeholder='amount'></div><div class='actions'><button class='btn sm ghost' id='op-dep-prev'>Preview</button><button class='btn sm' id='op-dep'>Deposit</button></div>" +
      "<h3>Use funds</h3><div class='row2'><select id='op-purpose'>" + OV.purposes.map((p) => "<option>" + esc(p) + "</option>").join("") + "</select><select id='op-venue'>" + venues.map((v) => "<option>" + esc(v) + "</option>").join("") + "</select></div><input id='op-amt' inputmode='decimal' placeholder='amount USD' class='mt-8'>" +
      "<div class='actions'><button class='btn sm ghost' id='op-use-prev'>Preview</button><button class='btn sm' id='op-use'>Use funds</button></div><p class='small muted'>Polymarket is research only. Protected funds are never used for trading, betting or gambling.</p><div class='result' id='op-res'></div>";
    const dep = (dry) => run($("op-res"), "/api/optimizer/deposit", {asset: $("op-asset").value, units: $("op-units").value, dry_run: dry});
    const use = (dry) => run($("op-res"), "/api/optimizer/use", {purpose: $("op-purpose").value, allocations: [{venue: $("op-venue").value, amount_usd: $("op-amt").value}], dry_run: dry});
    $("op-dep-prev").onclick = () => dep(true); $("op-dep").onclick = () => dep(false); $("op-use-prev").onclick = () => use(true); $("op-use").onclick = () => use(false);
  } else $("eco-optimizer").innerHTML = "<h2>Prediction market optimizer</h2><p class='err-t'>" + esc(friendly(opt.reason).title) + "</p>";
  if (res.status === "fulfilled") { const r = res.value;
    $("eco-reserves").innerHTML = "<h2>Reserves &amp; interest</h2>" + kv({"Token-engine reserves": fmtUsd(r.token_engine_reserves.usd_form), "Farm/stake reserves": fmtUsd(r.farm_stake_reserves.available_usd), "Stored as": esc(r.stored_as)}) +
      "<h3>Interest allocation</h3><ul class='list small'>" + r.interest_rules.map((x) => "<li><b>" + esc(x.what) + "</b>: " + esc(x.split) + "</li>").join("") + "</ul><h3>Reserves assist</h3><ul class='list small'>" + r.assist.map((x) => "<li>" + esc(x) + "</li>").join("") + "</ul>" +
      "<p class='small muted'>Owner SOL: <span class='mono'>" + esc(r.addresses.owner_sol) + "</span><br>Desk USDC: <span class='mono'>" + esc(r.addresses.desk_usdc) + "</span></p><a class='btn sm gold' href='/api-docs'>ENCREAZE API</a>";
  } else $("eco-reserves").innerHTML = "<h2>Reserves &amp; interest</h2><p class='err-t'>" + esc(friendly(res.reason).title) + "</p>";
  if (eco.status === "fulfilled") { const e = eco.value;
    $("eco-ledgers").innerHTML = "<h2>Paper ledgers</h2><h3>ENCREAZE (this site)</h3><table><tbody>" + Object.entries(e.site_ledgers).map(([k, v]) => "<tr><td>" + esc(k) + "</td><td class='num'>" + v.records + " records</td><td>" + (v.chain_ok ? "<span class='ok-t'>chain ok</span>" : "<span class='err-t'>chain broken</span>") + "</td></tr>").join("") + "</tbody></table>" +
      "<h3>Existing systems</h3><table><tbody>" + e.existing_ledgers.map((v) => "<tr><td>" + esc(v.name) + "</td><td class='num'>" + esc(v.records) + " records</td><td>" + (v.chain_ok ? "<span class='ok-t'>chain ok</span>" : "<span class='err-t'>chain broken</span>") + "</td></tr>").join("") + "</tbody></table>";
  }
  if (act.status === "fulfilled") { const a = act.value.activity;
    $("activity").innerHTML = "<h2>Activity</h2>" + (a.length ? "<table><tbody>" + a.map((x) => "<tr><td class='small muted'>" + esc(new Date(x.ts).toLocaleString()) + "</td><td>" + esc(x.ledger) + " #" + esc(x.seq) + "</td><td><b>" + esc(x.event) + "</b><br><span class='small muted'>" + esc(Object.entries(x.summary).map(([k, v]) => k + "=" + (typeof v === "object" ? JSON.stringify(v) : v)).join(" · ")) + "</span></td></tr>").join("") + "</tbody></table>" : "<p class='muted'>No activity yet.</p>");
  }
}
function chart(points, iso) {
  const W = 600, Hh = 220, P = 36;
  let pts = points.map((p) => [iso ? Date.parse(p[0]) : p[0] * 1000, Number(p[1])]);
  if (pts.length === 1) pts = [pts[0], [Date.now(), pts[0][1]]];
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  let x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
  if (x1 === x0) x1 = x0 + 1; if (y1 === y0) { y0 = y0 * 0.98; y1 = y1 * 1.02 || 1; }
  const X = (x) => P + (x - x0) / (x1 - x0) * (W - 2 * P), Y = (y) => Hh - P + -(y - y0) / (y1 - y0) * (Hh - 2 * P);
  const line = pts.map((p, i) => (i ? "L" : "M") + X(p[0]).toFixed(1) + " " + Y(p[1]).toFixed(1)).join(" ");
  const area = line + " L" + X(x1).toFixed(1) + " " + (Hh - P) + " L" + X(x0).toFixed(1) + " " + (Hh - P) + " Z";
  const d = (t) => new Date(t).toLocaleDateString("en-US", {month: "short", day: "numeric"});
  return "<svg class='chart' viewBox='0 0 " + W + " " + Hh + "'><defs><linearGradient id='g' x1='0' y1='0' x2='0' y2='1'><stop offset='0' stop-color='#19e6c1' stop-opacity='.35'/><stop offset='1' stop-color='#19e6c1' stop-opacity='0'/></linearGradient></defs>" +
    "<path d='" + area + "' fill='url(#g)'/><path d='" + line + "' fill='none' stroke='#19e6c1' stroke-width='2.2'/>" +
    "<text x='" + P + "' y='18' fill='#8a98b8' font-size='11'>high " + esc(fmtPrice(y1)) + "</text><text x='" + P + "' y='" + (Hh - 8) + "' fill='#8a98b8' font-size='11'>" + esc(d(x0)) + "</text>" +
    "<text x='" + (W - P) + "' y='" + (Hh - 8) + "' fill='#8a98b8' font-size='11' text-anchor='end'>" + esc(d(x1)) + "</text><text x='" + (W - P) + "' y='18' fill='#8a98b8' font-size='11' text-anchor='end'>low " + esc(fmtPrice(Math.min(...ys))) + "</text></svg>";
}
function sourcesTable(p) {
  const rows = (p.sources || []).map((x) => "<tr><td>" + esc(x.source) + "</td><td class='num'>" + (x.status === "ok" ? fmtPrice(x.usd) : "<span class='err-t'>" + esc(x.status) + "</span>") + "</td><td class='small muted'>" + esc(x.as_of || x.reason || "") + "</td></tr>").join("");
  return rows ? "<table><thead><tr><th>Source</th><th class='num'>USD</th><th>As of / reason</th></tr></thead><tbody>" + rows + "</tbody></table>" : "";
}
async function openAsset(sym) {
  $("drawer").classList.add("on"); $("dt-title").textContent = sym === "pBOT" ? "$pBOT" : sym === "TOKENIZED-STOCKS" ? "Tokenized Stocks" : "$" + sym; $("dt-body").innerHTML = "<p class='muted'>Loading graph and stats…</p>";
  try { const d = await api("/api/asset/" + encodeURIComponent(sym)); const a = d.asset, p = a.price || {}, g = d.graph;
    let html = "<div class='dt-head'>" + logoHtml(a.symbol, 48) + "</div><p class='muted'>" + esc(a.name) + " · " + esc(a.kind) + (a.native_chain ? " · native chain: " + esc(a.native_chain) : "") + "</p><h3>Graph</h3>";
    if (g.status === "ok") html += chart(g.points || g.points_iso, !g.points || typeof g.points[0][0] === 'string')   /* t239u: fiat history dates are ISO dates */ + "<p class='small muted'>" + esc(g.source) + (g.note ? " · " + esc(g.note) : "") + "</p>";
    else html += "<div class='warn'>Graph unavailable: " + esc(g.reason) + "</div>";
    html += "<h3>Stats</h3>" + kv(Object.assign({"Amount": a.category ? "n/a (category)" : esc(fmtUnits(a.amount)) + " " + esc(sym), "  connected wallets (on-chain)": esc(fmtUnits(a.onchain_units || "0")), "  deposits & swaps (paper)": esc(fmtUnits(a.wallet_units)), "  protected lots": esc(fmtUnits(a.protected_lot_units)),
      "Balance (USDDenomination)": a.category ? "n/a" : a.balance_usd === null ? "<span class='err-t'>price unavailable</span>" : fmtUsd(a.balance_usd),
      "Price": p.status === "ok" ? fmtPrice(p.usd) : "<span class='err-t'>" + esc(p.status === "category" ? "n/a" : "UNAVAILABLE") + ": " + esc(p.reason) + "</span>", "Price source": esc(p.source || p.reason || ""), "As of": esc(p.at || "")},
      p.solana_wrapped && p.solana_wrapped.status === "ok" ? {"Solana-wrapped price": fmtPrice(p.solana_wrapped.usd) + " <span class='small muted'>(" + esc(p.solana_wrapped.token) + ", not averaged)</span>"} : {},
      d.graph_stats.points ? {"Period change": esc(d.graph_stats.change_pct) + "%", "Period high": esc(fmtPrice(d.graph_stats.high)), "Period low": esc(fmtPrice(d.graph_stats.low)), "Graph points": esc(d.graph_stats.points)} : {},
      Object.fromEntries(Object.entries(d.stats).map(([k, v]) => [k.replace(/_/g, " "), "<span class='mono'>" + esc(v) + "</span>"]))));
    if (p.sources) html += "<h3>Live price sources</h3>" + sourcesTable(p) + "<p class='small muted'>" + esc(p.rule || "") + "</p>";
    if (d.stocks) {
      html += "<h3>Individual tokenized stocks (" + d.stocks.length + ")</h3><p class='small muted'>Each is its own supported asset (click it in the list as 21.x). Verified live: Jupiter verified xStocks token, live Jupiter quote, live Kraken xUSD market.</p><table><thead><tr><th>#</th><th>Stock</th><th class='num'>Amount</th><th class='num'>Balance</th><th class='num'>Price (live)</th></tr></thead><tbody>" +
        d.stocks.map((x) => "<tr><td class='muted'>" + esc(x.sub_order) + "</td><td>" + logoHtml(x.symbol, 20) + esc(x.symbol + " · " + x.name) + "</td><td class='num'>" + esc(fmtUnits(x.amount)) + "</td><td class='num'>" + (x.balance_usd === null ? "<span class='err-t'>price unavailable</span>" : fmtUsd(x.balance_usd)) + "</td><td class='num'>" + priceCell(x.price) + "</td></tr>").join("") + "</tbody></table>";
    }
    if (d.examples) {
      const ex = d.examples;
      html += "<h3>Examples (live)</h3>" + (ex.status === "ok" ? "<p class='small muted'>" + esc(ex.label) + " Source: " + esc(ex.source) + "</p><table><thead><tr><th>Symbol</th><th>Name</th><th class='num'>Jupiter price</th></tr></thead><tbody>" +
        ex.examples.map((x) => "<tr><td>" + esc(x.symbol) + "</td><td>" + esc(x.name) + "</td><td class='num'>" + (x.usd ? fmtPrice(x.usd) : "unavailable") + "</td></tr>").join("") + "</tbody></table>" : "<div class='warn'>Examples unavailable: " + esc(ex.reason) + "</div>");
    }
    const rv = d.receive;
    html += (rv.asset_address ? "<h3>Asset address (receivable) · " + esc(rv.network) + "</h3>" : "<h3>Receivable address</h3>") + "<div class='addr' id='dt-addr'>" + esc(rv.address || "No receive address on file") + "</div>" +
      (rv.asset_path ? "<div class='small muted mono'>derivation path " + esc(rv.asset_path) + "</div>" : "") +
      (rv.chain_address ? "<h3>Chain address · " + esc(rv.network) + "</h3><div class='addr'>" + esc(rv.chain_address) + "</div><div class='small muted mono'>derivation path " + esc(rv.chain_path) + "</div>" : "") +
      (rv.route && rv.route.routes.length > 1 ? "<h3>This asset on other chains</h3><table><tbody>" + rv.route.routes.slice(1).map((x) => "<tr><td>" + esc(x.chain_name) + "</td><td class='mono small'>asset address " + esc(x.asset_address) + "<br><span class='muted'>" + esc(x.asset_path) + "</span></td><td class='mono small'>chain address " + esc(x.chain_address) + "</td></tr>").join("") + "</tbody></table>" : "") +
      "<p class='small muted'>" + esc((rv.network ? rv.network + " · " : "") + rv.note) + "</p>" +
      (rv.address ? "<div class='actions'><button class='btn sm ghost' id='dt-copy'>Copy address</button></div>" : "") +
      (rv.connected_wallet ? "<p class='small'>Your connected Solana wallet: <span class='mono'>" + esc(rv.connected_wallet.address) + "</span></p>" : "") +
      (rv.native ? "<p class='small'>Native " + esc(rv.native.chain) + ": " + esc(rv.native.address || rv.native.note) + "</p>" : "");
    if (rv.locations && rv.locations.length) html += "<h3>Token address by chain</h3><table><tbody>" + rv.locations.map((l) => "<tr><td>" + esc(l.chain) + "</td><td class='mono small'>" + esc(l.token_address || "not on file") + "</td><td class='small muted'>" + esc(l.kind) + "</td></tr>").join("") + "</tbody></table>";
    if (!a.category && sym !== "pBOT") html += "<div class='actions'><a class='btn sm ghost' href='#interop' id='dt-agg'>Compare live prices across venues</a></div>";
    if (d.protected_lots.length) html += "<h3>Protected lots</h3><table><tbody>" + d.protected_lots.map((l) => "<tr><td class='mono'>" + esc(l.lot) + "</td><td>" + esc(fmtUnits(l.units)) + "</td><td>principal " + fmtUsd(l.principal_usd) + "</td><td>" + esc(l.backing || "no backing") + "</td></tr>").join("") + "</tbody></table>";
    html += "<h3>Wallet events</h3>" + (d.wallet_events.length ? "<table><tbody>" + d.wallet_events.slice().reverse().map((e) => "<tr><td>#" + esc(e.seq) + "</td><td>" + esc(e.event) + "</td><td>" + esc(e.units || (e.in_asset === sym ? "-" + e.in_units : "+" + e.out_units)) + "</td><td class='small muted'>" + esc(e.to_address || e.reason || "") + "</td></tr>").join("") + "</tbody></table>" : "<p class='small muted'>No paper events for this asset in the site ledger.</p>");
    $("dt-body").innerHTML = html;
    if ($("dt-copy")) $("dt-copy").onclick = () => navigator.clipboard && navigator.clipboard.writeText(rv.address);
    if ($("dt-agg")) $("dt-agg").onclick = () => { $("drawer").classList.remove("on"); if (window.runAggregate) window.runAggregate(sym); };
  } catch (e) { $("dt-body").innerHTML = "<p class='err-t'>" + esc(friendly(e).title) + "</p>"; }
}
function route() {
  const h = new URLSearchParams(location.hash.slice(1));
  if (h.get("tab")) selectTab(h.get("tab"));
  if (h.get("asset")) openAsset(h.get("asset")); else $("drawer").classList.remove("on");
}
function selectTab(t) { document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("on", b.dataset.tab === t)); document.querySelectorAll(".pane").forEach((p) => p.classList.toggle("on", p.id === "pane-" + t)); }
function renderStatus(err) {
  const el = $("live-status"); if (!el) return;
  if (err) { el.className = "card status-strip down"; $("ls-state").textContent = "Live data unavailable"; $("ls-prices").textContent = ""; $("ls-time").textContent = ""; return; }
  const ps = OV.assets.filter((a) => !a.category).map((a) => (a.price || {}).status);
  const live = ps.filter((x) => x === "ok").length, down = ps.filter((x) => x && x !== "ok" && x !== "category").length;
  el.className = "card status-strip " + (live ? "up" : "down");
  $("ls-state").textContent = live ? "Live" : "Live data unavailable";
  $("ls-prices").textContent = live + " prices live" + (down ? " · " + down + " unavailable" : "");
  $("ls-time").textContent = "updated " + new Date().toLocaleTimeString();
}
// t231u: live refresh without overlap or out-of-order answers. One overview request at a time; an older answer never replaces a newer one; if the
// last good update is older than 150 s the strip says the prices are stale (they are not presented as live).
let OV_SEQ = 0, OV_APPLIED = 0, OV_BUSY = false, OV_GOOD_AT = 0;
async function loadOverview() {
  const my = ++OV_SEQ, d = await api("/api/overview");
  if (!ACCT_ADDRS) { try { ACCT_ADDRS = await api("/api/account/addresses"); } catch (_) { ACCT_ADDRS = null; } renderGeneratedWallet(); }
  if (my < OV_APPLIED) return false;
  OV_APPLIED = my; OV = d; OV_GOOD_AT = Date.now(); return true;
}
async function liveTick() {
  if (OV_BUSY || document.hidden) return staleCheck();
  OV_BUSY = true;
  try { if (await loadOverview()) { renderBalance(); renderAssets(); renderStatus(); } }
  catch (e) { if (OV_GOOD_AT) staleCheck(e); else renderStatus(e); }
  finally { OV_BUSY = false; }
}
function staleCheck(e) {
  const el = $("live-status"); if (!el || !OV_GOOD_AT) return;
  if (Date.now() - OV_GOOD_AT > 150000) { el.className = "card status-strip down"; $("ls-state").textContent = "Stale: live update failed";
    $("ls-time").textContent = "last good update " + new Date(OV_GOOD_AT).toLocaleTimeString() + (e ? " · " + friendly(e).title : ""); }
}
setInterval(liveTick, 60000);
async function refresh() {
  await loadOverview(); renderStatus();
  if (!Object.keys(LOGOS).length) await loadLogos();
  renderBalance(); renderAssets(); renderForms(); renderFarm(); renderEco(); if (typeof renderGhost === "function" && $("gs-asset") && $("gs-asset").options.length < 2) renderGhost(); if (window.renderInterop) window.renderInterop();
}
farmPane("farm"); farmPane("stake");
document.querySelectorAll(".tab").forEach((b) => b.addEventListener("click", () => selectTab(b.dataset.tab)));
document.addEventListener("click", (ev) => { const b = ev.target.closest("[data-run]"); if (!b) return; const [path, body, el] = collect(b.dataset.run, !!b.dataset.dry); run(el, path, body, null, b); });
$("rc-asset").addEventListener("change", renderReceive);
$("rc-copy").onclick = () => navigator.clipboard && navigator.clipboard.writeText($("rc-addr").textContent);
$("rc-record").onclick = () => run($("rc-res"), "/api/receive", {asset: $("rc-asset").value, units: $("rc-units").value, note: $("rc-note-in").value}, null, $("rc-record"));
$("dt-close").onclick = () => { history.replaceState(null, "", location.pathname); $("drawer").classList.remove("on"); };
$("drawer").addEventListener("click", (e) => { if (e.target.id === "drawer") $("dt-close").onclick(); });
window.addEventListener("hashchange", route);
window.loadWallet();   // t228u: noncustodial wallet card (ncwallet-ui.js)
api("/api/auth/me").then((m) => { if (!$("testnet-link")) { const t = document.createElement("a"); t.id = "testnet-link"; t.className = "btn sm ghost"; t.href = "/testnet"; t.textContent = "Testnet"; $("me").before(t); } $("acct-email").textContent = m.email || ""; if (m.is_owner && !$("owner-manage-link")) { const a = document.createElement("a"); a.id = "owner-manage-link"; a.className = "btn sm ghost"; a.href = "/manage-company"; a.textContent = "Manage Company"; $("me").before(a); } }).catch(() => {});
$("cp-go").onclick = async () => {
  const el = $("cp-res"), cur = $("cp-cur").value, nw = $("cp-new").value;
  try { await api("/api/auth/change-password", {current_password: cur, new_password: nw}); setStatus(el, "done", "Password changed. You were signed out everywhere; log in again with the new password."); setTimeout(() => { location.href = "/login"; }, 1500); }
  catch (e) { setError(el, e); }
  finally { $("cp-cur").value = ""; $("cp-new").value = ""; }
};
refresh().then(route).catch((e) => { renderStatus(e); $("total").textContent = "Unavailable"; $("basis").textContent = friendly(e).title; });

// t217u: zeropointLuck polish (score only; never blocks; never key material)
if ($("zpl-sum")) api("/api/zeropoint-luck").then((z) => {
  const pct = (v) => (v === null || v === undefined) ? "n/a" : v + "%";
  $("zpl-sum").innerHTML = Object.entries(z.summary).map(([k, v]) => "<div>" + esc(k) + "</div><div>" + esc(pct(v.average)) + " average · " + esc(v.count) + " scored</div>").join("") +
    "<div>mode</div><div>" + esc(z.mode) + " (blocks: " + esc(String(z.blocks)) + ")</div>";
  const row = (name, x) => "<tr><td class='small'>" + esc(name) + "</td><td class='num'>" + esc(pct(x.zeropointLuck)) + "</td><td class='small muted'>" + esc(Object.entries(x.factors).map(([f, v]) => (v.pass ? "✓ " : "✗ ") + f).join(" · ")) + "</td></tr>";
  $("zpl-list").innerHTML = [["Components", z.components, (x) => x.label + " (" + x.page + ")"], ["Modules", z.modules, (x) => x.module], ["Functions", z.functions, (x) => x.function],
    ["Contracts", z.contracts, (x) => x.contract], ["Interface", z.interface, (x) => (x.method ? x.method + " " : "") + x.endpoint], ["API security state", z.security_state || [], (x) => x.area]].map(([t, list, nm]) => "<h3>" + esc(t) + "</h3><table><tbody>" + list.map((x) => row(nm(x), x)).join("") + "</tbody></table>").join("");
  for (const c of z.components) { const el = document.getElementById(c.id); const h = el && el.querySelector("h2"); if (h && !h.querySelector(".zpl")) h.insertAdjacentHTML("beforeend", " <span class='zpl' title='zeropointLuck polish score (score only, never blocks)'>zeropointLuck " + esc(pct(c.zeropointLuck)) + "</span>"); }
}).catch(() => {});


// t222u: ghostSign (PAPER approvals) + paper contracts
async function renderGhost() {
  try { const d = await api("/api/ghostsign");
    if (!$("gs-fn").options.length) optionList($("gs-fn"), Object.entries(d.functions));
    if (OV && $("gs-asset").options.length < 2) $("gs-asset").innerHTML = "<option value=''>none</option>" + OV.assets.filter((a) => !a.category && !a.fiat).map((a) => "<option value='" + esc(a.symbol) + "'>" + esc(a.symbol === "pBOT" ? "$pBOT" : a.symbol) + "</option>").join("");
    $("gs-list").innerHTML = d.approvals.length ? "<div class='table-scroll'><table><thead><tr><th>#</th><th>When</th><th>Action</th><th class='num'>Amount</th><th>Paper reference</th></tr></thead><tbody>" + d.approvals.slice(0, 8).map((a) =>
      "<tr><td>" + esc(a.seq) + "</td><td class='small muted'>" + esc(new Date(a.ts).toLocaleString()) + "</td><td>" + esc(a.function_label) + "</td><td class='num'>" + esc(fmtUnits(a.amount)) + (a.asset ? " " + esc(a.asset) : "") + "</td><td class='mono small'>" + esc(String(a.signature).slice(19, 35)) + "…</td></tr>").join("") +
      "</tbody></table></div><p class='small muted'>" + esc(d.count) + " approval(s) · ledger chain " + (d.chain_ok ? "ok" : "BROKEN") + "</p>" : "No approvals yet.";
  } catch (e) { $("gs-list").textContent = friendly(e).title; }
}
async function ghostDirect(dry) {
  const el = $("gs-res"), body = {function: $("gs-fn").value, amount: $("gs-amount").value.trim(), dry_run: dry};
  if ($("gs-asset").value) body.asset = $("gs-asset").value;
  if (!body.amount || !(Number(body.amount) > 0)) return setStatus(el, "refused", "Enter an amount greater than 0.");
  setStatus(el, "loading", dry ? "Preparing the preview…" : "Recording your approval…");
  try { const r = await api("/api/ghostsign", body);
    const kv = "<div class='kv small'><div>Action</div><div>" + esc(r.function_label) + "</div><div>Amount</div><div>" + esc(fmtUnits(r.amount)) + (r.asset ? " " + esc(r.asset) : "") + "</div>" +
      (r.signature ? "<div>Paper reference</div><div class='mono'>" + esc(r.signature) + "</div>" : "") + "<div>Reference type</div><div>" + esc(r.signature_kind) + "</div><div>Network fee</div><div>" + esc(PAPER_FEE_NOTE) + "</div><div>Moves funds</div><div>No</div></div>";
    if (dry) setStatus(el, "preview", "Nothing is recorded yet.", kv); else { setStatus(el, "confirmed", "Approval recorded on this account's paper ledger (record #" + r.seq + ").", kv); renderGhost(); }
  } catch (e) { setError(el, e); }
}
async function renderContracts() {
  try { const d = await api("/api/contracts");
    $("ct-list").innerHTML = "<table><thead><tr><th>Contract</th><th>Source</th><th class='num'>Share</th><th>To</th></tr></thead><tbody>" + d.contracts.map((c) =>
      "<tr><td><b>" + esc(c.name) + "</b></td><td>" + esc(c.source) + "</td><td class='num'>" + esc(fmtPct(c.share_pct)) + "</td><td>" + esc(c.transfer_to) + " as $" + esc(c.settle_as) + "</td></tr>").join("") + "</tbody></table>" +
      d.contracts.filter((c) => c.earlier_rule).map((c) => "<p class='small muted'>Earlier rule on record for " + esc(c.name) + ": " + esc(c.earlier_rule) + "</p>").join("");
  } catch (e) { $("ct-list").textContent = friendly(e).title; }
}
async function contractPreview() {
  const el = $("ct-res"), units = $("ct-units").value.trim();
  if (!units || !(Number(units) > 0)) return setStatus(el, "refused", "Enter a number of units greater than 0.");
  setStatus(el, "loading", "Reading the live price…");
  try { const r = await api("/api/contracts/preview", {contract: $("ct-name").value, units});
    const kv = "<div class='kv small'><div>Contract</div><div>" + esc(r.contract) + "</div><div>Units</div><div>" + esc(fmtUnits(r.units)) + " " + esc(r.source_asset) + "</div><div>Share</div><div>" + esc(fmtPct(r.share_pct)) + "</div>" +
      "<div>To reserves</div><div>" + esc(fmtUnits(r.units_to_reserves)) + " " + esc(r.source_asset) + "</div><div>Live price</div><div>" + (r.price_usd ? fmtPrice(r.price_usd) + " <span class='small muted'>" + esc(r.price_source || "") + "</span>" : "<span class='err-t'>unavailable</span>") + "</div>" +
      "<div>USDC to reserves</div><div>" + (r.usdc_to_reserves !== null ? fmtUsd(r.usdc_to_reserves) : "<span class='err-t'>unavailable (price feed failed; no number is filled in)</span>") + "</div><div>Recorded</div><div>No (preview only; nothing moves)</div></div>";
    setStatus(el, r.usdc_to_reserves !== null ? "preview" : "unavailable", r.usdc_to_reserves !== null ? "Paper preview at the live price." : "The live price is unavailable.", kv);
  } catch (e) { setError(el, e); }
}
$("gs-preview").onclick = () => ghostDirect(true);
$("gs-approve").onclick = () => ghostDirect(false);
$("ct-run").onclick = contractPreview;
renderGhost(); renderContracts();

// t227u: the 15 wrapped-on-Solana assets: say plainly that a send is for the Solana-wrapped token on Solana (never a native-chain send)
const CHAIN_NAME = {bitcoin: "Bitcoin", ethereum: "Ethereum", bnb: "BNB Chain", arbitrum: "Arbitrum One", monero: "Monero", zcash: "Zcash"};
function sendNet() {
  const el = $("sd-net"), sel = $("sd-asset");
  if (!el || !sel || !OV) return;
  const a = OV.assets.find((x) => x.symbol === sel.value) || {};
  const w = a.solana_wrapped;
  el.textContent = w && a.native_chain !== "solana" ? "This send is for the Solana-wrapped " + a.symbol + " token (" + w.name + ") on Solana. Use a Solana address. Native " + a.symbol + " on " + (CHAIN_NAME[a.native_chain] || a.native_chain) + " is not sent from ENCREAZE." : "";
}
if ($("sd-asset")) $("sd-asset").addEventListener("change", sendNet);
// t227u: show when the operator has paused paper actions (circuit breaker)
(async () => { try { const h = await api("/api/health"); const b = $("paused-banner"); if (b && h.paper_actions_paused) { b.hidden = false; b.textContent = "Paper actions are paused by the operator right now. Prices and balances can still be viewed. Nothing can be recorded until they resume."; } } catch (e) { /* health unreachable: the normal network state shows */ } })();
