"use strict";
// InstilledInteroperability section + connect wallet (public addresses only) + session controls.
let IO = null, WL = null;
const fam = (c) => c.family;
function detect() {
  const w = window, eth = w.ethereum, sol = (w.phantom && w.phantom.solana) || w.solflare || w.solana, xlm = w.freighterApi;
  return {
    evm: !!eth, solana: !!sol, bitcoin: !!w.unisat, pi: !!w.Pi, stellar: !!xlm,
    names: {"Brave": !!((eth && eth.isBraveWallet) || (sol && sol.isBraveWallet)), "MetaMask": !!(eth && eth.isMetaMask && !eth.isBraveWallet), "Zerion": !!((eth && eth.isZerion) || w.zerionWallet),
      "Pi Network": !!w.Pi, "Google (Chrome)": /Chrome\//.test(navigator.userAgent)}
  };
}
async function browserAddress(chain) {
  const c = IO.chains.find((x) => x.id === chain), w = window;
  if (fam(c) === "evm") { const a = await w.ethereum.request({method: "eth_requestAccounts"}); return [a[0], w.ethereum.isMetaMask ? "MetaMask" : w.ethereum.isBraveWallet ? "Brave Wallet" : w.ethereum.isZerion ? "Zerion" : "EVM wallet"]; }
  if (fam(c) === "solana") { const p = w.solana || w.phantom.solana; const r = await p.connect(); return [r.publicKey.toString(), p.isPhantom ? "Phantom" : p.isBraveWallet ? "Brave Wallet" : "Solana wallet"]; }
  if (fam(c) === "bitcoin") { const a = await w.unisat.requestAccounts(); return [a[0], "UniSat"]; }
  if (fam(c) === "pi") { const r = await w.Pi.authenticate(["username", "wallet_address"], () => {}); return [r.user && r.user.wallet_address, "Pi Browser"]; }
  throw new Error("no browser wallet connector for this chain");
}
function wlSay(t, ok) { setStatus($("wl-res"), ok ? "done" : "refused", t); }
// t222u: intentional wallet states (disconnected / connecting / connected / wrong network) instead of raw errors. Checked in the browser before anything is sent.
const ADDR_RE = {evm: /^0x[0-9a-fA-F]{40}$/, solana: /^[1-9A-HJ-NP-Za-km-z]{32,44}$/, bitcoin: /^(bc1[02-9ac-hj-np-z]{11,71}|[13][1-9A-HJ-NP-Za-km-z]{25,34})$/, stellar: /^G[A-Z2-7]{55}$/, pi: /^G[A-Z2-7]{55}$/};
const FAM_NAME = {evm: "EVM (0x…)", solana: "Solana", bitcoin: "Bitcoin", stellar: "Stellar", pi: "Pi"};
function addrFamily(v) { for (const f of ["evm", "stellar", "bitcoin", "solana"]) if (ADDR_RE[f].test(v)) return f; return null; }
function wlState(state, title, detail) { setStatus($("wl-res"), state, title, detail ? "<p class='small muted'>" + esc(detail) + "</p>" : ""); }
function walletErr(e, chainName) {
  if (e && (e.code === 4001 || /reject|denied|cancel/i.test(String(e.message || "")))) return wlState("info", "You cancelled the wallet request. Nothing was connected.");
  if (e && e.data) return setError($("wl-res"), e);
  wlState("refused", "Couldn't connect your " + chainName + " wallet. Nothing was saved.", "Make sure the wallet extension is unlocked, then try again, or paste the public address instead.");
}
async function renderWallets() {
  const d = await api("/api/wallets"); WL = d.wallets || {}; const det = detect();
  $("wl-body").innerHTML = "<table><thead><tr><th>Chain</th><th>Your public address</th><th>Connect</th></tr></thead><tbody>" + IO.chains.map((c) => {
    if (c.connect === false) return "<tr><td>" + esc(c.name) + "</td><td colspan='2' class='muted'>" + esc(c.family === "layer" ? "routing layer: no wallet (see note)" : "wallet connection not available here") + "</td></tr>";
    const have = WL[c.id], canBrowser = det[fam(c)] || false;
    return "<tr><td>" + esc(c.name) + "<br>" + (have ? "<span class='wst wst-connected'>Connected</span>" : "<span class='wst wst-disconnected'>Disconnected</span>") + "</td><td class='mono small'>" + (have ? esc(have.address) + "<br><span class='muted'>" + esc(have.connector + " · " + have.connected_at) + "</span>" : "<span class='muted'>" + (c.receive_on_file ? "site receive address: " + esc(c.receive_on_file) : "none") + "</span>") + "</td><td>" +
      (canBrowser ? "<button class='btn sm' data-wb='" + esc(c.id) + "'>Browser wallet</button> " : "<span class='small muted'>" + esc(c.wallets.length ? "no " + c.wallets[0].split(" (")[0] + " detected" : "no connector") + "</span> ") +
      "<input class='wl-in' data-wi='" + esc(c.id) + "' placeholder='public address (" + esc(c.address_format) + ")' autocomplete='off' spellcheck='false'> <button class='btn sm ghost' data-wm='" + esc(c.id) + "'>Save address</button>" +
      (have ? " <button class='btn sm ghost' data-wd='" + esc(c.id) + "'>Disconnect</button>" : "") + "</td></tr>";
  }).join("") + "</tbody></table>";
  document.querySelectorAll("[data-wb]").forEach((b) => b.onclick = async () => { const c = IO.chains.find((x) => x.id === b.dataset.wb) || {name: b.dataset.wb}; wlState("loading", "Connecting " + c.name + ": approve the request in your browser wallet…");
    try { const [addr, conn] = await browserAddress(b.dataset.wb);
      if (ADDR_RE[fam(c)] && !ADDR_RE[fam(c)].test(String(addr || ""))) return wlState("refused", "Wrong network: your wallet returned an address that is not a " + c.name + " address. Switch the wallet to " + c.name + " and try again. Nothing was saved.");
      const r = await api("/api/wallets/connect", {chain: b.dataset.wb, address: addr, method: "browser", connector: conn}); wlSay("Connected " + c.name + ": " + r.address + " (public address only)", true); renderWallets(); } catch (e) { walletErr(e, c.name); } });
  document.querySelectorAll("[data-wm]").forEach((b) => b.onclick = async () => { const inp = document.querySelector("[data-wi='" + b.dataset.wm + "']"); const v = inp.value.trim(); const c = IO.chains.find((x) => x.id === b.dataset.wm) || {name: b.dataset.wm};
    if (!v) return wlState("refused", "Paste a public address for " + c.name + " first.");
    const want = ADDR_RE[fam(c)];
    if (want && !want.test(v)) { inp.value = ""; const looks = addrFamily(v); return wlState("refused", "Wrong network: that is not a " + c.name + " address. Nothing was saved.", looks ? "It looks like an address for " + FAM_NAME[looks] + ". Pick that chain instead." : "Check that you copied the whole public address (never a seed phrase or private key)."); }
    inp.value = ""; wlState("loading", "Connecting " + c.name + ": checking the address…");
    try { const r = await api("/api/wallets/connect", {chain: b.dataset.wm, address: v, method: "manual"}); wlSay("Connected " + c.name + ": " + r.address + " (" + r.check + ")", true); renderWallets(); } catch (e) { walletErr(e, c.name); } });
  document.querySelectorAll("[data-wd]").forEach((b) => b.onclick = async () => { try { await api("/api/wallets/disconnect", {chain: b.dataset.wd}); wlState("info", "Disconnected " + b.dataset.wd + ". The public address was removed from this account."); renderWallets(); } catch (e) { setError($("wl-res"), e); } });
}
async function runAggregate(sym) {
  if (sym) $("ag-asset").value = sym;
  const s = $("ag-asset").value; $("ag-out").innerHTML = "<p class='muted'>Querying live venues for " + esc(s) + "…</p>"; $("io-agg").scrollIntoView();
  try { const r = await api("/api/interop/aggregate/" + encodeURIComponent(s));
    let h = r.status === "ok" ? "<div class='chips'><div class='chip'><span class='muted'>marketPrice (average of " + r.responded + ")</span><b>" + fmtPrice(r.market_price_usd) + "</b></div><div class='chip'><span class='muted'>best buy · " + esc(r.best_buy.venue) + "</span><b>" + fmtPrice(r.best_buy.usd) + "</b></div><div class='chip'><span class='muted'>best sell · " + esc(r.best_sell.venue) + "</span><b>" + fmtPrice(r.best_sell.usd) + "</b></div></div><p class='small muted'>Spread " + esc(r.spread_pct) + "% · " + esc(r.at) + " UTC · " + esc(r.rule) + "</p>"
      : "<div class='warn'>" + esc(r.status + (r.reason ? ": " + r.reason : "")) + "</div>";
    h += "<table><thead><tr><th>Venue</th><th>Kind</th><th>Status</th><th class='num'>USD</th><th>Pair / reason</th></tr></thead><tbody>" + r.quotes.map((q) => "<tr><td>" + esc(q.venue) + "</td><td class='small muted'>" + esc(q.kind) + "</td><td>" + (q.status === "ok" ? "<span class='ok-t'>ok</span>" : "<span class='err-t'>" + esc(q.status) + "</span>") + "</td><td class='num'>" + (q.usd ? fmtPrice(q.usd) : "") + "</td><td class='small muted'>" + esc((q.pair || "") + (q.converted ? " " + q.converted : "") + (q.note ? " · " + q.note : "") + (q.reason ? q.reason : "")) + "</td></tr>").join("") +
      r.not_connected.map((q) => "<tr><td>" + esc(q.venue) + "</td><td class='small muted'>" + esc(q.kind) + "</td><td><span class='err-t'>" + esc(q.status) + "</span></td><td></td><td class='small muted'>" + esc(q.reason) + "</td></tr>").join("") + "</tbody></table>";
    $("ag-out").innerHTML = h;
  } catch (e) { $("ag-out").innerHTML = "<p class='err-t'>" + esc(friendly(e).title) + "</p>"; }
}
window.runAggregate = runAggregate;
async function routeRun(dry) {
  const el = $("rt-res"); setStatus(el, "loading", dry ? "Getting a preview…" : "Recording…");
  try { const r = await api("/api/interop/route", {chain: $("rt-chain").value, asset: $("rt-asset").value, units: $("rt-units").value, mode: $("rt-mode").value, dry_run: dry});
    setStatus(el, r.recorded ? "confirmed" : "preview", r.recorded ? "Recorded on this account's paper ledger (routing record #" + r.seq + ")." : "Nothing is recorded yet.", summaryHtml(Object.assign({}, r, {reason: r.decision || r.reason}))); if (!dry) refresh(); }
  catch (e) { setError(el, e); }
}
async function protRun() {
  $("pq-out").innerHTML = "<p class='muted'>Quoting with live prices…</p>";
  try { const r = await api("/api/interop/protection-quote", {asset: $("pq-asset").value, units: $("pq-units").value});
    $("pq-out").innerHTML = r.eligible ? kv({"Principal (USD)": fmtUsd(r.principal_usd), "marketPrice": fmtPrice(r.market_price_usd) + " <span class='muted small'>" + esc(r.price_source) + "</span>", "Enable fee": "$" + esc(r.enable_fee_usd) + " once, to the reserves"}) +
      "<table><thead><tr><th>Backing</th><th class='num'>Live price</th><th class='num'>Units to hold</th><th>Source</th></tr></thead><tbody>" + r.backing_options.map((b) => "<tr><td>" + esc(b.backing) + "</td><td class='num'>" + (b.price_usd ? fmtPrice(b.price_usd) : "unavailable") + "</td><td class='num'>" + esc(b.units_to_hold || "—") + "</td><td class='small muted'>" + esc(b.source) + "</td></tr>").join("") + "</tbody></table><p class='small muted'>" + esc(r.rules) + "</p>"
      : "<div class='warn'>Not eligible: " + esc(r.reason) + "</div>";
  } catch (e) { $("pq-out").innerHTML = "<p class='err-t'>" + esc(friendly(e).title) + "</p>"; }
}
function renderStatic() {
  if ($("io-what")) $("io-what").textContent = "Paper model. " + IO.what.join(" · ") + ". " + IO.design_reference;
  const assets = OV.assets.filter((a) => !a.category && a.symbol !== "pBOT" && !a.fiat).map((a) => [a.symbol, a.symbol + " · " + a.name]);
  for (const id of ["ag-asset", "rt-asset"]) { optionList($(id), assets, true); selLogo($(id)); }
  optionList($("pq-asset"), OV.assets.filter((a) => !a.category && a.symbol !== "pBOT").map((a) => [a.symbol, a.symbol + " · " + a.name + (a.fiat ? " (Fiat)" : "")]), true); selLogo($("pq-asset"));
  optionList($("rt-chain"), IO.chains.filter((c) => c.family !== "layer").map((c) => [c.id, c.name]), true);
  if (!$("ch-body")) return;   // t229u: chain / integration reference panels are not on the simple dashboard
  $("ch-body").innerHTML = "<table><thead><tr><th>Chain</th><th>Receive address on file</th><th>Wallets</th></tr></thead><tbody>" + IO.chains.map((c) => "<tr><td>" + esc(c.name) + (c.evm_chain_id ? " <span class='muted small'>(chain id " + c.evm_chain_id + ")</span>" : "") + "</td><td class='mono small'>" + esc(c.receive_on_file || (c.family === "layer" ? "—" : "none on file")) + "</td><td class='small muted'>" + esc(c.note || c.wallets.join(", ") || "—") + "</td></tr>").join("") + "</tbody></table>";
  $("usdc-body").innerHTML = "<table><tbody>" + IO.usdc_locations.map((l) => "<tr><td>" + esc(l.chain) + "</td><td class='mono small'>" + esc(l.token_address) + "</td><td class='small muted'>" + esc(l.verified) + "</td></tr>").join("") + "</tbody></table>";
  const det = detect().names;
  $("in-body").innerHTML = "<h3>Exchanges, DEX &amp; oracles (queried live)</h3><p>" + IO.integrations.exchanges_dex.map(esc).join(" · ") + "</p>" +
    "<h3>Not connected</h3><table><tbody>" + IO.not_connected.map((q) => "<tr><td>" + esc(q.venue) + "</td><td><span class='err-t'>" + esc(q.status) + "</span></td><td class='small muted'>" + esc(q.reason) + "</td></tr>").join("") + "</tbody></table>" +
    "<h3>Prediction markets, casinos &amp; markets</h3><table><tbody>" + IO.integrations.markets.map((m) => "<tr><td>" + esc(m.name) + "</td><td><b>" + esc(m.status) + "</b></td><td class='small muted'>" + esc(m.detail) + "</td></tr>").join("") + "</tbody></table>" +
    "<h3>Browser extensions</h3><table><tbody>" + IO.integrations.extensions.map((x) => "<tr><td>" + esc(x.name) + "</td><td>" + (det[x.name] ? "<span class='ok-t'>detected in this browser</span>" : "<span class='muted'>not detected in this browser</span>") + "</td><td class='small muted'>" + esc(x.detail) + "</td></tr>").join("") + "</tbody></table>" +
    "<h3>Chainlink Runtime Environment</h3><p class='small'>" + esc(IO.chainlink_cre.role + ". Live CRE: no. " + IO.chainlink_cre.live_data_feeds + ". " + IO.chainlink_cre.note + ".") + "</p>";
}
async function renderInterop() {
  try { if (!IO) { IO = await api("/api/interop"); $("ag-run").onclick = () => runAggregate(); $("rt-preview").onclick = () => routeRun(true); $("rt-record").onclick = () => routeRun(false); $("pq-run").onclick = protRun; }
    renderStatic(); await renderWallets(); }
  catch (e) { $("wl-body").textContent = friendly(e).title; }
}
window.renderInterop = renderInterop;
(async () => { try { const me = await api("/api/auth/me"); if (!me.logged_in) { location.href = "/login?next=/dashboard"; return; } $("me").textContent = me.email; } catch (e) { /* ignore */ }
  $("logout").onclick = async () => { await api("/api/auth/logout", {}); location.href = "/login"; }; })();
