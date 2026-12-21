(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
  }
  async function api(path, opts) {
    const r = await fetch(path, Object.assign({ credentials: "same-origin" }, opts || {}));
    const d = await r.json().catch(() => ({}));
    if (r.status === 401) { location.href = "/login?next=/testnet"; }
    if (!r.ok) { const e = new Error((d.error && d.error.code ? d.error.code + ": " : "") + ((d.error && d.error.message) || ("HTTP " + r.status))); e.body = d; throw e; }
    return d;
  }
  function post(path, body) {
    return api(path, { method: "POST", headers: { "Content-Type": "application/json", "X-Encreaze": "paper" }, body: JSON.stringify(body || {}) });
  }
  function bal(b) {
    if (!b) return "unavailable";
    if (b.error) return "unavailable";
    if (b.xlm !== undefined) return b.exists === false ? "not funded (account does not exist)" : b.xlm + " XLM";
    if (b.sol !== undefined) return b.sol + " SOL";
    if (b.eth !== undefined) return b.eth + " ETH";
    return "unavailable";
  }
  function renderNodes(nodes) {
    $("tn-nodes").innerHTML = (nodes || []).map((n) =>
      "<tr><td>" + esc(n.node_id) + "</td><td>" + esc(n.network) + "</td><td class='mono'>" + esc(n.rpc_url) + "</td><td class='" + (n.status === "online" ? "ok" : "bad") + "'>" +
      esc(n.status) + (n.last_error ? " (" + esc(n.last_error) + ")" : "") + "</td><td>" + esc(n.block_height) + "</td><td>" + esc(n.latency_ms) + "</td><td>" + esc(n.chain_id) +
      "</td><td>" + esc(n.last_checked_at) + "</td></tr>").join("") || "<tr><td colspan='8' class='muted'>no probe stored yet</td></tr>";
  }
  function renderDesk(d) {
    const s = d.stellar || {}, so = d.solana || {}, e = d.ethereum || {};
    $("tn-desk").innerHTML =
      "<p><strong>Stellar Testnet</strong><br>source <span class='mono'>" + esc(s.source) + "</span>: " + esc(bal(s.source_balance)) +
      "<br>destination <span class='mono'>" + esc(s.destination) + "</span>: " + esc(bal(s.destination_balance)) + "</p>" +
      "<p><strong>Solana Devnet</strong><br>desk <span class='mono'>" + esc(so.desk) + "</span>: " + esc(bal(so.desk_balance)) +
      "<br>recipient <span class='mono'>" + esc(so.recipient) + "</span></p>" +
      "<p><strong>Ethereum Sepolia</strong><br>desk <span class='mono'>" + esc(e.desk) + "</span>: " + esc(bal(e.desk_balance)) +
      "<br>recipient <span class='mono'>" + esc(e.recipient) + "</span> <span class='muted'>(Sepolia faucets need a CAPTCHA / sign-in, so a 0 balance is expected until funded by hand)</span></p>";
  }
  async function loadStatus() {
    try {
      const st = await api("/api/testnet/status");
      $("tn-status").textContent = "Mode " + st.mode + " · mainnet " + st.mainnet + " · real-money live trading " + st.live_trading_real_money + " · Visa " + st.visa +
        " · confirmed testnet transactions: " + JSON.stringify(st.confirmed_transactions);
      renderNodes(st.nodes);
      renderDesk(st.desk_accounts || {});
    } catch (e) { $("tn-status").textContent = "Status unavailable: " + e.message; }
  }
  async function loadDb() {
    try {
      const db = await api("/api/db/status");
      $("tn-db").textContent = db.engine + " · journal_mode " + db.journal_mode + " · schema v" + db.schema_version + " · " + db.file + " (" + db.file_mode + ", " +
        db.file_size_bytes + " bytes) · rows: " + JSON.stringify(db.tables);
      const sd = await api("/api/db/senders");
      $("tn-senders").innerHTML = sd.senders.map((r) =>
        "<tr><td class='mono'>" + esc(r.sender_address) + "</td><td>" + esc(r.chain) + "</td><td>" + esc(r.account_id) + "</td><td>" + (r.verified_signature ? "yes" : "no") +
        "</td><td>" + esc(r.nonce) + "</td><td>" + esc(r.last_seen_at) + "</td></tr>").join("") || "<tr><td colspan='6' class='muted'>none</td></tr>";
    } catch (e) { $("tn-db").textContent = "Database status unavailable: " + e.message; }
  }
  async function loadTxs() {
    try {
      const t = await api("/api/testnet/transactions");
      $("tn-txs").innerHTML = t.transactions.map((x) =>
        "<tr><td>" + esc(x.chain) + " " + esc(x.network) + "</td><td>" + esc(x.kind) + "</td><td class='" + (x.status === "confirmed" ? "ok" : "") + "'>" + esc(x.status) +
        "</td><td class='mono'>" + esc(x.msg_sender) + "</td><td>" + esc(x.amount) + " " + esc(x.asset) + "</td><td>" + esc(x.fee_paid) + "</td><td>" + esc(x.block_or_slot) +
        "</td><td class='mono'>" + (x.tx_hash && x.explorer_url ? "<a href='" + esc(x.explorer_url) + "' target='_blank' rel='noopener noreferrer'>" + esc(x.tx_hash) + "</a>" : "—") +
        "</td><td class='small'>" + esc(x.note) + "</td></tr>").join("") || "<tr><td colspan='9' class='muted'>none yet</td></tr>";
    } catch (e) { $("tn-txs").innerHTML = "<tr><td colspan='9'>" + esc(e.message) + "</td></tr>"; }
  }
  async function loadMig() {
    try {
      const m = await api("/api/migrations/readiness");
      $("tn-mig").textContent = m.stages.map((s) => s.stage + ": " + s.status + (s.blockers && s.blockers.length ? "\n  blockers: " + s.blockers.join("; ") : "")).join("\n");
    } catch (e) { $("tn-mig").textContent = e.message; }
  }
  async function loadIpfs() {
    try {
      const [st, snaps] = await Promise.all([api("/api/ipfs/status"), api("/api/ipfs/snapshots")]);
      const k = st.kubo || {};
      $("tn-ipfs-status").textContent =
        "Health: " + st.overall_health + " · Redundancy: " + st.redundancy_count + " active tiers (" +
        (st.active_storage_tiers || []).join(", ") + ") · SPOF-free: " + st.spof_free +
        " · Kubo: " + (k.version || "offline") + (k.peer_id ? " (" + k.peer_id.slice(0, 16) + "…)" : "");
      const rp = st.remote_pinning_service || {};
      const rg = st.remote_gateways || {};
      $("tn-ipfs-offbox").textContent =
        "Off-box IPFS pinning: " + (rp.configured ? ("Configured (" + (rp.provider || "remote") + ", " + (rp.active ? "healthy" : "not healthy") + ")") :
          "Not configured — set ENCREAZE_PINATA_JWT or ENCREAZE_IPFS_REMOTE_PIN_URL") +
        " · Off-box redundant: " + Boolean(st.off_box_redundant) +
        " · Local SPOF-free: " + Boolean(st.local_spof_free) +
        " · Remote read gateways: " + (rg.configured ? (rg.count + " configured") : "none configured");
      $("tn-ipfs-rows").innerHTML = (snaps.snapshots || []).map((s) =>
        "<tr><td class='mono'>" + esc(s.cid) + "</td><td>" + esc(s.snapshot_type) + "</td><td>" + (s.encrypted ? "AES-256-GCM" : "public") +
        "</td><td>" + esc(s.size_bytes) + "</td><td class='mono'>" + esc((s.sha256 || "").slice(0, 16)) + "…</td><td>" +
        esc((s.tiers || []).map((t) => t.tier + ":" + t.status).join(", ")) + "</td><td>" + esc(s.created_at) + "</td></tr>"
      ).join("") || "<tr><td colspan='7' class='muted'>no snapshots pinned yet</td></tr>";
    } catch (e) { $("tn-ipfs-status").textContent = "IPFS status unavailable: " + e.message; }
  }
  async function refresh() { await Promise.all([loadStatus(), loadDb(), loadTxs(), loadMig(), loadIpfs()]); }
  $("tn-probe").onclick = async () => { try { const r = await post("/api/db/nodes/probe", {}); renderNodes(r.nodes); } catch (e) { $("tn-action").textContent = e.message; } };
  document.querySelectorAll("[data-faucet]").forEach((b) => { b.onclick = async () => {
    $("tn-action").textContent = "Requesting testnet faucet funds…";
    try { $("tn-action").textContent = JSON.stringify(await post("/api/testnet/faucet", { chain: b.dataset.faucet }), null, 2); } catch (e) { $("tn-action").textContent = e.message; }
    refresh();
  }; });
  document.querySelectorAll("[data-trade]").forEach((b) => { b.onclick = async () => {
    const amt = { stellar: "1", solana: "0.01", ethereum: "0.0001" }[b.dataset.trade];
    $("tn-action").textContent = "Sending testnet transaction…";
    try { $("tn-action").textContent = JSON.stringify(await post("/api/testnet/trade", { chain: b.dataset.trade, action: "transfer", amount: amt }), null, 2); }
    catch (e) { $("tn-action").textContent = e.message + (e.body ? "\n" + JSON.stringify(e.body.error, null, 2) : ""); }
    refresh();
  }; });
  api("/api/auth/me").then((m) => { if (m.is_owner) $("tn-manage").hidden = false; }).catch(() => {});
  if ($("tn-pin-nodes")) {
    $("tn-pin-nodes").onclick = async () => {
      $("tn-ipfs-action").textContent = "Pinning nodes + msg.sender snapshot to IPFS + DB mirror…";
      try { $("tn-ipfs-action").textContent = JSON.stringify(await post("/api/ipfs/snapshot", { snapshot_type: "nodes_senders", encrypt: false }), null, 2); }
      catch (e) { $("tn-ipfs-action").textContent = e.message; }
      loadIpfs();
    };
  }
  if ($("tn-pin-reserves")) {
    $("tn-pin-reserves").onclick = async () => {
      $("tn-ipfs-action").textContent = "Pinning AES-256-GCM encrypted reserves snapshot to IPFS + DB mirror…";
      try { $("tn-ipfs-action").textContent = JSON.stringify(await post("/api/ipfs/snapshot", { snapshot_type: "reserves", encrypt: true }), null, 2); }
      catch (e) { $("tn-ipfs-action").textContent = e.message; }
      loadIpfs();
    };
  }
  refresh();
})();
