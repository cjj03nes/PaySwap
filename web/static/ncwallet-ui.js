"use strict";
// t228u: the dashboard's noncustodial wallet card. Keys are created, used and encrypted ONLY in this browser (ncwallet.js). The server receives public
// addresses and an ownership signature only. Typed passphrases are read once from the field, never stored, never sent, and the fields are cleared.
(function () {
  const $ = (id) => document.getElementById(id);
  let SPECS = null, CURRENT = null;
  async function specs() { if (!SPECS) SPECS = (await api("/api/wallet/specs")).specs; return SPECS; }
  function download(name, obj) {
    const blob = new Blob([JSON.stringify(obj, null, 1)], {type: "application/json"});
    const u = URL.createObjectURL(blob), a = document.createElement("a");
    a.href = u; a.download = name; document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(u), 5000);
  }
  function progress(el, label) { return (done, total) => setStatus(el, "loading", label, "<p class='small muted'>" + done + " of " + total + " public addresses worked out in this browser…</p>"); }
  async function prove(seed, addresses, replace) {
    const sp = await specs(), sol = sp.find((s) => s.id === "chain:solana");
    const ch = await api("/api/wallet/challenge", {});
    const proof = await NCWallet.signChallenge(seed, sol.path, ch.message);
    if (!addresses) return api("/api/wallet/verify", {proof});
    const proofs = await NCWallet.signAddresses(seed, sp, ch.message);    // t231u: every address signs too (signatures + public keys only)
    return api("/api/wallet/register", {addresses, proof, proofs, replace: !!replace});
  }
  function render(w) {
    CURRENT = w; const p = w || {};
    $("pw-create").hidden = !!w; $("pw-view").hidden = !w;
    if (!w) return;
    $("pw-sol").textContent = p.solana; $("pw-evm").textContent = p.evm; $("pw-btc").textContent = p.bitcoin;
    $("pw-note").textContent = "Created in your browser " + p.created + (p.proof && p.proof.verified_at ? " · ownership signature checked " + p.proof.verified_at : "") + " · " + p.custody + ".";
    const oc = (s) => s === "unused" ? "unused (checked)" : s === "in_use" ? "has on-chain history" : s === "failed" ? "unchecked (no answer)" : (s ? s : "not run");
    $("pw-chains").innerHTML = (p.chain_addresses || []).map((c) => "<tr><td>" + esc(c.name) + "</td><td class='mono small'>" + esc(c.address) + "</td><td class='mono small'>" + esc(c.path) + "</td><td class='small muted'>" + esc(oc(c.onchain)) + "</td></tr>").join("");
    $("pw-asset-count").textContent = (p.asset_addresses || []).length + " addresses for " + ((p.hd || {}).counts || {}).assets_with_address + " assets";
    $("pw-assets").innerHTML = (p.asset_addresses || []).map((a) => "<tr><td>" + esc(a.symbol) + "</td><td>" + esc(a.chain_name) + "</td><td class='mono small'>" + esc(a.address) + "</td><td class='mono small'>" + esc(a.path) + "</td></tr>").join("");
    const hd = p.hd || {};
    $("pw-skip").textContent = hd.skipped_chains ? "Not derived (no address is invented): " + Object.values(hd.skipped_chains).join(" · ") + ". No native address for " + (hd.assets_without_native_address || []).map((x) => x.symbol).join(", ") + "." : "";
  }
  window.loadWallet = function () {
    return api("/api/account-wallet").then((w) => render(w.personal_wallet)).catch((e) => { $("pw-create").hidden = true; setError($("pw-res"), e); });
  };
  $("pw-go").onclick = async () => {
    const el = $("pw-res"), p1 = $("pw-pass"), p2 = $("pw-pass2"), btn = $("pw-go");
    const pass = p1.value;
    if (pass.length < 10) return setStatus(el, "refused", "Use a backup passphrase with at least 10 characters.");
    if (pass !== p2.value) return setStatus(el, "refused", "The two backup passphrases don't match.");
    if (!$("pw-ack").checked) return setStatus(el, "refused", "Tick the box to confirm you keep your own backup.");
    p1.value = ""; p2.value = "";
    btn.disabled = true; let seed = null;
    try {
      const sp = await specs();
      const made = await NCWallet.newWallet(sp, progress(el, "Creating your keys in this browser…"));
      seed = made.seed;
      const sol = made.addresses.find((a) => a.id === "chain:solana").address;
      setStatus(el, "loading", "Encrypting your backup file in this browser…");
      const backup = await NCWallet.encryptBackup(seed, pass, {solana_chain_address: sol, app: "ENCREAZE"});
      download("encreaze-wallet-backup-" + sol.slice(0, 8) + ".json", backup);
      setStatus(el, "loading", "Signing the ownership check and saving your public addresses…");
      await prove(seed, made.addresses, false);
      setStatus(el, "done", "Your wallet is ready. You hold the keys.", "<p class='small muted'>Your encrypted backup file was downloaded. Keep it and your passphrase safe; ENCREAZE cannot recover them. Only your public addresses were saved.</p>");
      await window.loadWallet(); if (typeof refresh === "function") refresh().catch(() => {});
    } catch (e) { if (e && e.data) setError(el, e); else setStatus(el, "refused", "Your browser could not create the wallet. Nothing was saved.", "<p class='small muted'>" + esc(String(e && e.message || "").slice(0, 40)) + "</p>"); }
    finally { if (seed) NCWallet.wipe(seed); btn.disabled = false; }
  };
  $("pw-use").onclick = async () => {
    const el = $("pw-res"), f = $("pw-file").files[0], pf = $("pw-fpass"), pass = pf.value; pf.value = "";
    if (!f) return setStatus(el, "refused", "Choose your backup file first.");
    let seed = null; $("pw-use").disabled = true;
    try {
      setStatus(el, "loading", "Opening your backup in this browser…");
      let obj; try { obj = JSON.parse(await f.text()); } catch (e) { throw new Error("NOT_A_BACKUP"); }
      seed = await NCWallet.decryptBackup(obj, pass);
      const sp = await specs();
      const addresses = await NCWallet.deriveAll(seed, sp, progress(el, "Working out your public addresses in this browser…"));
      const mine = CURRENT && CURRENT.solana === addresses.find((a) => a.id === "chain:solana").address;
      if (CURRENT && mine) { await prove(seed, null); setStatus(el, "done", "This backup controls your wallet. Ownership signature checked.", "<p class='small muted'>Nothing new was stored except the check time.</p>"); }
      else {
        if (CURRENT && !confirm("This backup is a different wallet. Switch this account to it? Your current addresses stay retired and are never reused.")) { setStatus(el, "info", "Kept your current wallet."); return; }
        await prove(seed, addresses, !!CURRENT);
        setStatus(el, "done", CURRENT ? "Switched to the wallet in this backup." : "Wallet restored from your backup.", "<p class='small muted'>Only public addresses and a signature were sent.</p>");
      }
      await window.loadWallet();
    } catch (e) {
      const m = String(e && e.message || "");
      if (e && e.data) setError(el, e);
      else setStatus(el, "refused", m === "WRONG_PASSPHRASE" ? "That passphrase doesn't open this backup." : m === "NOT_A_BACKUP" ? "That file is not an ENCREAZE backup file." : "Your browser could not open the backup. Nothing was sent.");
    } finally { if (seed) NCWallet.wipe(seed); $("pw-use").disabled = false; }
  };
})();
