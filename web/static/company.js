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
    const body = action === "transfer"
      ? { action, from_bucket: bucket, to_bucket: toBucket, amount_usd: amount, note }
      : { action, bucket, amount_usd: amount, note };
    try {
      const res = await api("/api/company/action", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Encreaze": "paper" },
        body: JSON.stringify(body),
      });
      document.getElementById("co-result").textContent = "Recorded entry #" + res.entry.seq;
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

  refresh();
})();
