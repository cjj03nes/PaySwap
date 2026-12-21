// t233u: Cross-chain pane. Every chain links through $USDC. PAPER only: nothing is bridged, signed, sent or sold on-chain.
// Live data only: chains come from the xStocks catalog / registry, prices from live sources; a failed price shows "unavailable".
(function () {
  const X = (id) => document.getElementById(id);
  if (!X("pane-xchain")) return;
  const CN = {};
  let searchSeq = 0, assetSeq = {};
  function chainOpts(sel, chains, keep) {
    const cur = keep ? sel.value : "";
    sel.innerHTML = chains.map((c) => "<option value='" + esc(c.chain) + "'>" + esc(c.chain_name || CN[c.chain] || c.chain) + "</option>").join("") || "<option value=''>not listed on any chain</option>";
    if (cur && chains.some((c) => c.chain === cur)) sel.value = cur;
  }
  async function loadAsset(inputId, selId, infoId) {
    const sym = X(inputId).value.trim(); const info = infoId ? X(infoId) : null;
    if (!sym) return;
    const seq = (assetSeq[inputId] = (assetSeq[inputId] || 0) + 1);
    try {
      const a = await api("/api/xchain/asset?symbol=" + encodeURIComponent(sym));
      if (seq !== assetSeq[inputId]) return;                       // only the newest answer is applied
      chainOpts(X(selId), a.chains, true);
      if (info) { const p = a.price || {};
        info.innerHTML = esc(a.symbol) + " · " + esc(a.name) + " · on " + a.chains.length + " chain(s) · " + (p.status === "ok" ? "live $" + esc(fmtUnits(p.usd)) + " (" + esc(p.sources_used || 1) + " source" + ((p.sources_used || 1) > 1 ? "s" : "") + ")" : "<b>price unavailable</b>") + (a.halted ? " · <b>trading halted</b>" : ""); }
    } catch (e) { if (seq === assetSeq[inputId]) { X(selId).innerHTML = "<option value=''>—</option>"; if (info) info.textContent = friendly(e).title; } }
  }
  function body(dry) {
    const mode = X("xc-mode").value, units = X("xc-units").value.trim();
    if (mode === "swap") return ["/api/xchain/swap", {from_asset: X("xc-from").value.trim(), from_chain: X("xc-from-chain").value, to_asset: X("xc-to").value.trim(), to_chain: X("xc-to-chain").value, units, dry_run: dry || undefined}];
    if (mode === "deposit") return ["/api/xchain/deposit", {asset: X("xc-from").value.trim(), chain: X("xc-from-chain").value, units, dry_run: dry || undefined}];
    return ["/api/contracts/deposit", {asset: X("xc-from").value.trim(), chain: X("xc-from-chain").value, units, program: mode, dry_run: dry || undefined}];
  }
  function legsHtml(q) {
    if (!q || !q.legs) return "";
    const rows = q.legs.map((l) => "<div>Leg " + esc(l.leg) + "</div><div>" + (l.sell === "USDC" ? esc(fmtUnits(l.usdc)) + " USDC → " + esc(fmtUnits(l.units)) + " " + esc(l.buy) : esc(fmtUnits(l.units)) + " " + esc(l.sell) + " → " + esc(fmtUnits(l.usdc)) + " USDC") + " <span class='muted'>@ $" + esc(fmtUnits(l.price_usd)) + "</span></div>");
    return "<div class='kv small'>" + rows.join("") + "<div>Via</div><div>USDC (common denominator)" + (q.cross_chain ? " · cross-chain" : " · same chain") + "</div></div><p class='small muted'>" + esc(q.basis || "") + "</p>";
  }
  // t234u: the live quote (route, gas, liquidity) must be shown before Record works; Record executes exactly the shown quote
  let lastQuote = null;
  function sig() { const [path, b] = body(false); return path + "|" + JSON.stringify(b); }
  function checksHtml(r) {
    const c = r.checks; if (!c) return "";
    const gas = (c.gas || []).map((g) => "<div>Gas · " + esc(g.chain_name) + "</div><div>" + (g.status === "ok" ? (g.gas_price_gwei ? esc(g.gas_price_gwei) + " gwei · " : "") + esc(g.fee_native) + " " + esc(g.native_coin || "") + (g.fee_usd_estimate ? " ≈ $" + esc(g.fee_usd_estimate) : " · USD fee unavailable") + " <span class='muted'>(" + esc(g.charged) + ")</span>" : "unavailable · " + esc(g.reason || "")) + "</div>").join("");
    const liq = (c.liquidity || []).map((l) => "<div>Liquidity · " + esc(l.asset) + " on " + esc(CN[l.chain] || l.chain) + "</div><div>" + (l.status === "ok" ? "$" + esc(fmtUnits(l.liquidity_usd)) + " in " + esc(l.pairs) + " pool(s), top " + esc(l.top_dex || "") : l.status === "none_listed" ? "no DEX pool listed" : "unavailable · " + esc(l.reason || "")) + " <span class='muted'>(" + esc(l.source || "") + ")</span></div>").join("");
    const warn = (c.warnings || []).length ? "<p class='small'><b>Warnings:</b> " + c.warnings.map(esc).join("; ") + "</p>" : "";
    return "<div class='kv small'><div>Route</div><div class='mono'>" + esc(c.route) + "</div>" + gas + liq + (c.network_fees_usd_estimate ? "<div>Network fees</div><div>≈ $" + esc(c.network_fees_usd_estimate) + " (estimate)</div>" : "<div>Network fees</div><div>USD estimate unavailable</div>") + "</div>" + warn + "<p class='small muted'>" + esc(c.paper_note || "") + "</p>";
  }
  // t236u: paper fee (always $0.00, nothing is broadcast) shown apart from the live network estimate; ghostSign / ghostTransfer are off-chain paper records
  function feesHtml(r) {
    const f = r.fees; if (!f) return "";
    const rows = [["Paper fee charged", "$" + esc(f.paper_fee_charged_usd)]];
    if ("network_estimate_usd" in f) rows.push(["Live network estimate", f.network_estimate_usd ? "≈ $" + esc(f.network_estimate_usd) + " (shown, not charged)" : "unavailable"]);
    if (r.ghost) rows.push(["ghostSign", "off-chain paper approval (" + esc(r.ghost.ghostSign.signature_kind) + ")"], ["ghostTransfer", esc(r.ghost.ghostTransfer.legs) + " internal leg record(s), " + esc(r.ghost.ghostTransfer.settlement)]);
    if (r.ghost_sign) rows.push(["ghostSign", "recorded #" + esc(r.ghost_sign.seq) + " · moves no funds"]);
    if (r.ghost_transfer) rows.push(["ghostTransfer", esc(r.ghost_transfer.seqs.length) + " record(s) · not broadcast"]);
    rows.push(["Gas sponsorship", "none (paper only; no account abstraction)"]);
    return "<div class='kv small'>" + rows.map(([a, b]) => "<div>" + esc(a) + "</div><div>" + b + "</div>").join("") + "</div>";
  }
  function resultHtml(r) {
    const q = r.quote || {}; const parts = [];
    if (r.deposit_key) parts.push("<div>Deposit</div><div>" + esc(fmtUnits(r.units)) + " " + esc(r.asset) + " on " + esc(CN[r.chain] || r.chain) + " → " + esc(fmtUnits(r.usdc_credited)) + " USDC</div>");
    if (r.usdc_balance_after) parts.push("<div>USDC balance</div><div>" + esc(fmtUnits(r.usdc_balance_after)) + "</div>");
    if (r.out_asset) parts.push("<div>You get</div><div>" + esc(fmtUnits(r.out_units)) + " " + esc(r.out_asset) + "</div>");
    if (r.program) parts.push("<div>Then</div><div>" + esc(r.continued === false ? "refused: " + ((r.program_refused || {}).message || "") : r.continued ? "continued into " + r.program : (r.then || r.program)) + "</div>");
    if (r.deposit_address_note && r.deposit_key) parts.push("<div>Address</div><div class='small'>" + esc(r.deposit_address || r.deposit_address_note) + "</div>");
    if (r.route && !r.checks) parts.push("<div>Route</div><div class='mono'>" + esc(r.route) + "</div>");
    return "<div class='kv small'>" + parts.join("") + "</div>" + checksHtml(r) + feesHtml(r) + legsHtml(q) + (r.quote_id ? "<p class='small'>Live quote shown. Press Record within " + esc(r.expires_in_s) + " s to execute exactly this quote (paper).</p>" : "") + (r.note ? "<p class='small muted'>" + esc(r.note) + "</p>" : "");
  }
  async function go(dry, btn) {
    const el = X("xc-res"); const [path, b] = body(dry);
    const isUsdcDeposit = path === "/api/xchain/deposit" && /^\$?usdc$/i.test(b.asset || "");
    if (!dry && !isUsdcDeposit) {
      if (!lastQuote || lastQuote.sig !== sig() || Date.now() > lastQuote.until) { setStatus(el, "refused", "Preview the live quote first.", "<p class='small muted'>The route, gas and liquidity are shown before anything executes. A preview is valid for 90 seconds and only for the same asset, chain and amount.</p>"); return; }
      b.quote_id = lastQuote.id; lastQuote = null;
    }
    if (btn) { if (btn.disabled) return; btn.disabled = true; btn.setAttribute("aria-busy", "true"); }
    setStatus(el, "loading", dry ? "Getting live prices…" : "Recording on your paper ledger…");
    try { const r = await api(path, b);
      if (dry && r.quote_id) lastQuote = {id: r.quote_id, sig: sig(), until: Date.now() + (Number(r.expires_in_s) || 90) * 1000 - 3000};
      setStatus(el, dry ? "preview" : "confirmed", dry ? "Nothing is recorded yet." : "Recorded on this account's paper ledger.", resultHtml(r));
      if (!dry) { loadPositions(); if (typeof refresh === "function") refresh(); }
    } catch (e) { setError(el, e); }
    finally { if (btn) { btn.disabled = false; btn.removeAttribute("aria-busy"); } }
  }
  async function search() {
    const seq = ++searchSeq, q = X("xc-q").value.trim(), ch = X("xc-q-chain").value;
    try {
      const d = await api("/api/xchain/assets?limit=20&q=" + encodeURIComponent(q) + "&chain=" + encodeURIComponent(ch));
      if (seq !== searchSeq) return;
      X("xc-list").innerHTML = d.rows.map((r) => "<option value='" + esc(r.symbol) + "'>" + esc(r.name) + "</option>").join("");
      X("xc-cat").innerHTML = "<p class='muted'>" + esc(d.total) + " match" + (d.total === 1 ? "" : "es") + " (xStocks catalog " + esc(d.catalog.count) + " stocks, fetched " + esc(String(d.catalog.fetched_at).slice(0, 10)) + ")</p>" +
        "<table><thead><tr><th>Symbol</th><th>Name</th><th>Chains</th></tr></thead><tbody>" + d.rows.map((r) => "<tr data-sym='" + esc(r.symbol) + "' class='click'><td><b>" + esc(r.symbol) + "</b>" + (r.halted ? " <span class='pill'>halted</span>" : "") + "</td><td>" + esc(r.name) + "</td><td class='small'>" + esc(r.chains.map((c) => CN[c] || c).join(", ")) + "</td></tr>").join("") + "</tbody></table>";
      X("xc-cat").querySelectorAll("tr[data-sym]").forEach((tr) => tr.addEventListener("click", () => { X("xc-from").value = tr.dataset.sym; loadAsset("xc-from", "xc-from-chain", "xc-from-info"); }));
    } catch (e) { if (seq === searchSeq) X("xc-cat").textContent = friendly(e).title; }
  }
  async function loadPositions() {
    try { const d = await api("/api/xchain/positions");
      X("xc-pos").innerHTML = d.positions.length ? "<table><thead><tr><th>Position</th><th class='num'>Units</th><th class='num'>Value</th></tr></thead><tbody>" + d.positions.map((p) => "<tr><td>" + esc(p.asset) + " on " + esc(p.chain_name) + "</td><td class='num'>" + esc(fmtUnits(p.units)) + "</td><td class='num'>" + (p.usd === null ? "unavailable" : "$" + esc(p.usd)) + "</td></tr>").join("") + "</tbody></table>" : "None yet. Swaps into another chain show here.";
    } catch (e) { X("xc-pos").textContent = friendly(e).title; }
  }
  async function init() {
    try { const d = await api("/api/xchain/chains");
      Object.entries(d.chains).forEach(([k, v]) => { CN[k] = v.name; });
      X("xc-q-chain").innerHTML = "<option value=''>All chains</option>" + Object.entries(d.chains).map(([k, v]) => "<option value='" + esc(k) + "'>" + esc(v.name) + " (" + esc(v.xstocks) + " xStocks)</option>").join("");
    } catch (e) { X("xc-cat").textContent = friendly(e).title; }
    search(); loadPositions();
  }
  let t1 = 0, t2 = 0, t3 = 0;
  X("xc-from").addEventListener("input", () => { clearTimeout(t1); t1 = setTimeout(() => loadAsset("xc-from", "xc-from-chain", "xc-from-info"), 350); });
  X("xc-to").addEventListener("input", () => { clearTimeout(t2); t2 = setTimeout(() => loadAsset("xc-to", "xc-to-chain", "xc-to-info"), 350); });
  X("xc-q").addEventListener("input", () => { clearTimeout(t3); t3 = setTimeout(search, 300); });
  X("xc-q-chain").addEventListener("change", search);
  X("xc-mode").addEventListener("change", () => { X("xc-to-row").hidden = X("xc-mode").value !== "swap"; });
  X("xc-preview").addEventListener("click", (ev) => go(true, ev.currentTarget));
  X("xc-go").addEventListener("click", (ev) => go(false, ev.currentTarget));
  document.querySelectorAll(".tab[data-tab='xchain']").forEach((b) => b.addEventListener("click", () => { if (!CN.solana) init(); }));
  if (location.hash.includes("xchain")) init();
  window.XCHAIN_UI = {init, search, loadAsset, body, resultHtml, checksHtml, feesHtml};
})();
