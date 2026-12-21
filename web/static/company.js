(function () {
  "use strict";
  async function api(path, opts) {
    const r = await fetch(path, opts || {});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error((d.error && d.error.message) || ("HTTP " + r.status));
    return d;
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, m => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
  }

  function render(ov) {
    const setText = (id, v, fallback) => { const el = document.getElementById(id); if (el) el.textContent = v || fallback; };
    setText("owner-email-label", ov.owner_and_founder, "configured on the server");
    const yr = ov.yield_distribution_rule || {};
    setText("owner-usdc-address", yr.owner_usdc_address, "not configured");
    setText("owner-btc-address", yr.owner_btc_address, "not configured");

    document.getElementById("company-status").textContent =
      "Owner: " + ov.owner_and_founder + " · Total Paper USD: $" + ov.total_company_paper_usd +
      " · Ledger Chain OK: " + (ov.ledger && ov.ledger.ok) + " (" + (ov.ledger && ov.ledger.count) + " entries)";

    const grid = document.getElementById("buckets-grid");
    grid.innerHTML = Object.values(ov.buckets || {}).map(b =>
      '<div class="stat"><strong>' + esc(b.label) + '</strong><div>$' + esc(b.balance_usd) + '</div></div>'
    ).join("") + '<div class="stat"><strong>Visa / Banking Rails</strong><div>Not connected</div></div>';

    const pt = document.getElementById("portfolio-table");
    pt.innerHTML = (ov.encreaze_reserves_portfolio || []).map(s =>
      '<div><code>' + esc(s.stored_as) + '</code> — paper balance: $' + esc(s.paper_balance_usd) + '</div>'
    ).join("");

    document.getElementById("ledger-out").textContent = JSON.stringify(ov.recent_entries || [], null, 2);

    // t288u: contract interest allocations connected to the owner account
    const cia = ov.contract_interest_allocations || {};
    const conn = cia.owner_connection || {};
    const ownerEl = document.getElementById("co-interest-owner");
    if (ownerEl) {
      ownerEl.textContent = "Owner account: " + (conn.owner_email || ov.owner_and_founder || "configured on the server") +
        (conn.owner_account_id ? (" · account id " + conn.owner_account_id) : "") +
        " · connected: " + (conn.connected ? "yes (owner account registered)" : "no (owner account not registered on this server yet)") +
        " · owner shares are attributed to this account.";
    }
    const rulesEl = document.getElementById("co-interest-rules");
    if (rulesEl) {
      rulesEl.innerHTML = (cia.rules || []).map(r =>
        '<div class="interest-rule"><strong>' + esc(r.what) + '</strong> <span class="small muted">(' + esc(r.source) + ')</span>' +
        (r.shares || []).map(sh =>
          '<div class="interest-share"><span class="interest-pct">' + esc(sh.pct) + '%</span> <span>' + esc(sh.label) + '</span>' +
          (sh.address !== undefined ? ('<div class="small">→ <code class="addr">' + esc(sh.address || "not configured") + '</code>' +
            (sh.address_source ? (' <span class="muted">(' + esc(sh.address_source) + ')</span>') : '') +
            ' · owner account <code>' + esc(sh.connected_owner_account || "") + '</code></div>') : '') +
          '</div>').join("") + '</div>'
      ).join("");
    }

    // t288u: Address to chain list + quick-fill options
    const chainSel = document.getElementById("co-address-chain");
    if (chainSel && chainSel.options.length <= 1) {
      (ov.transfer_address_chains || []).forEach(c => {
        const o = document.createElement("option");
        o.value = c.chain; o.textContent = c.chain + " (" + c.asset + ")";
        chainSel.appendChild(o);
      });
    }
    const pick = document.getElementById("co-address-pick");
    if (pick) {
      pick.innerHTML = '<option value="">Choose a treasury / owner account receiving address…</option>' +
        (ov.transfer_address_options || []).map((o, i) =>
          '<option value="' + i + '">' + esc(o.label) + ' — ' + esc(o.address) + '</option>').join("");
      pick._opts = ov.transfer_address_options || [];
    }

    const hist = document.getElementById("co-transfer-history");
    if (hist) {
      const rows = ov.transfer_history || [];
      hist.innerHTML = rows.length ? ('<table class="transfer-history"><thead><tr><th>#</th><th>From</th><th>To bucket</th><th>Address to</th><th>Chain</th><th>Amount (USD)</th></tr></thead><tbody>' +
        rows.slice().reverse().map(r => '<tr><td>' + esc(r.seq) + '</td><td>' + esc(r.from_bucket) + '</td><td>' + esc(r.to_bucket) + '</td><td><code class="addr">' +
          esc(r.address_to || "—") + '</code></td><td>' + esc(r.address_chain || "—") + '</td><td>' + esc(r.amount_usd) + '</td></tr>').join("") +
        '</tbody></table>') : '<p class="small muted">No paper transfers recorded yet.</p>';
    }
  }

  async function refreshIpfs() {
    const el = document.getElementById("co-ipfs-status");
    if (!el) return;
    try {
      const [st, snaps] = await Promise.all([api("/api/ipfs/status"), api("/api/ipfs/snapshots")]);
      el.textContent = "IPFS Health: " + st.overall_health + " · Active Tiers: " + (st.active_storage_tiers || []).join(", ") +
        " · SPOF-free: " + st.spof_free + " · Pinned Snapshots: " + snaps.count;
      const rp = st.remote_pinning_service || {};
      const rg = st.remote_gateways || {};
      document.getElementById("co-ipfs-offbox").textContent =
        "Off-box IPFS pinning: " + (rp.configured ? ("Configured (" + (rp.provider || "remote") + ", " + (rp.active ? "healthy" : "not healthy") + ")") :
          "Not configured — set ENCREAZE_PINATA_JWT or ENCREAZE_IPFS_REMOTE_PIN_URL") +
        " · Off-box redundant: " + Boolean(st.off_box_redundant) +
        " · Local SPOF-free: " + Boolean(st.local_spof_free) +
        " · Remote read gateways: " + (rg.configured ? (rg.count + " configured") : "none configured");
    } catch (e) {
      el.textContent = "IPFS status unavailable: " + e.message;
    }
  }

  async function refresh() {
    try {
      const ov = await api("/api/company/overview");
      render(ov);
    } catch (e) {
      document.getElementById("company-status").textContent = "Error: " + e.message;
    }
    refreshIpfs();
  }

  document.getElementById("company-action-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const action = document.getElementById("co-action").value;
    const bucket = document.getElementById("co-bucket").value;
    const toBucket = document.getElementById("co-to-bucket").value;
    const amount = document.getElementById("co-amount").value;
    const note = document.getElementById("co-note").value;
    const addressTo = (document.getElementById("co-address-to") || {}).value || "";
    const addressChain = (document.getElementById("co-address-chain") || {}).value || "auto";
    const body = action === "transfer"
      ? { action, from_bucket: bucket, to_bucket: toBucket, amount_usd: amount, note, address_to: addressTo.trim(), address_chain: addressChain }
      : { action, bucket, amount_usd: amount, note };
    try {
      const res = await api("/api/company/action", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Encreaze": "paper" },
        body: JSON.stringify(body),
      });
      document.getElementById("co-result").textContent = "Recorded entry #" + res.entry.seq +
        (res.entry.address_to ? (" · Address to: " + res.entry.address_to + " (" + res.entry.address_chain + ")") : "");
      render(res.overview);
    } catch (e) {
      document.getElementById("co-result").textContent = "Error: " + e.message;
    }
  });

  document.getElementById("yield-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const amount = document.getElementById("yield-amount").value;
    try {
      const res = await api("/api/company/distribute-yield", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Encreaze": "paper" },
        body: JSON.stringify({ amount_usd: amount }),
      });
      document.getElementById("co-result").textContent = "Recorded 50/25/25 split #" + res.entry.seq;
      render(res.overview);
    } catch (e) {
      document.getElementById("co-result").textContent = "Error: " + e.message;
    }
  });

  const pinBtn = document.getElementById("co-pin-reserves");
  if (pinBtn) {
    pinBtn.addEventListener("click", async () => {
      const out = document.getElementById("co-ipfs-out");
      out.textContent = "Pinning encrypted reserves snapshot…";
      try {
        const res = await api("/api/ipfs/snapshot", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Encreaze": "paper" },
          body: JSON.stringify({ snapshot_type: "reserves", encrypt: true }),
        });
        out.textContent = JSON.stringify(res, null, 2);
        refreshIpfs();
      } catch (e) {
        out.textContent = "Error: " + e.message;
      }
    });
  }

  const pickEl = document.getElementById("co-address-pick");
  if (pickEl) {
    pickEl.addEventListener("change", () => {
      const o = (pickEl._opts || [])[Number(pickEl.value)];
      if (!o) return;
      document.getElementById("co-address-to").value = o.address;
      const cs = document.getElementById("co-address-chain");
      if (cs && Array.from(cs.options).some(op => op.value === o.chain)) cs.value = o.chain;
    });
  }

  refresh();
})();
