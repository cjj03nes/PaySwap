#!/usr/bin/env node
// t228u test helper: plays the wallet owner's BROWSER and the owner's own disk (the backup file). It loads the exact file the browser loads
// (web/static/ncwallet.js). Ops:
//   create    : fresh seed -> public addresses at the server's specs; optional ownership proof over "message"; optional encrypted backup (the owner's file)
//   prove     : open the owner's backup (passphrase) -> ownership proof over "message" (+ t231u per-address proofs when with_proofs)
//   leakcheck : open the owner's backup -> true/false: does the seed or ANY derived private key (hex, base64, base64url, base58, byte arrays, Solana
//               64-byte secret) appear in "texts"? Only the boolean and counts are printed.
//   plant     : test-only sanity check for leakcheck: prints a text that embeds the seed of a THROWAWAY test backup.
// The seed is wiped before exit. Nothing secret is printed except by "plant", which tests use on throwaway wallets only.
"use strict";
const path = require("node:path");
const W = require(path.join(__dirname, "..", "web", "static", "ncwallet.js"));
const T = W._t;
function encodings(u8) { const B = Buffer.from(u8); return [B.toString("hex"), B.toString("base64"), B.toString("base64url"), T.base58(new Uint8Array(B)), "[" + Array.from(B).join(",") + "]", "[" + Array.from(B).join(", ") + "]"]; }
let raw = ""; process.stdin.on("data", (d) => (raw += d)); process.stdin.on("end", async () => {
  let seed = null;
  try {
    const req = JSON.parse(raw), op = req.op || "create";
    const solSpec = (req.specs || []).find((s) => s.id === "chain:solana") || { path: "m/44'/501'/0'/0'" };
    const out = {};
    if (op === "create") {
      const made = await W.newWallet(req.specs); seed = made.seed; out.addresses = made.addresses;
      if (req.message) { out.proof = await W.signChallenge(seed, solSpec.path, req.message); out.proofs = await W.signAddresses(seed, req.specs, req.message); }
      if (req.passphrase) out.backup = await W.encryptBackup(seed, req.passphrase, { solana_chain_address: made.addresses[0].address });
      if (req.backup_check) {
        const b = await W.encryptBackup(seed, req.backup_check, {});
        const back = await W.decryptBackup(b, req.backup_check);
        let wrong = false; try { await W.decryptBackup(b, req.backup_check + "x"); } catch (e) { wrong = e.message === "WRONG_PASSPHRASE"; }
        out.backup_check = { roundtrip: Buffer.from(back).equals(Buffer.from(seed)), wrong_passphrase_refused: wrong, fields: Object.keys(b).sort(), kdf: b.kdf.name, iterations: b.kdf.iterations, cipher: b.cipher,
                             rederive_matches: (await W.deriveAll(back, req.specs)).every((a, i) => a.address === made.addresses[i].address) };
        W.wipe(back);
      }
    } else {
      seed = await W.decryptBackup(req.backup, req.passphrase);
      if (op === "prove") { out.proof = await W.signChallenge(seed, solSpec.path, req.message); if (req.with_proofs) out.proofs = await W.signAddresses(seed, req.specs, req.message); }
      else if (op === "leakcheck") {
        const forms = encodings(seed);
        for (const s of req.specs) {
          const k = (s.kind === "solana" || s.kind === "stellar") ? await T.slip10Ed(seed, s.path) : await T.bip32Priv(seed, s.path);
          forms.push(...encodings(k));
          if (s.kind === "solana") forms.push(...encodings(Buffer.concat([Buffer.from(k), Buffer.from(await T.edPublic(k))])));
          W.wipe(k);
        }
        const texts = (req.texts || []).map(String);
        out.leaked = texts.some((t) => forms.some((f) => t.includes(f) || (/^[0-9a-f]+$/.test(f) && t.toLowerCase().includes(f))));
        out.forms_checked = forms.length; out.texts_checked = texts.length; forms.length = 0;
      } else if (op === "plant") out.text = "debug " + Buffer.from(seed).toString("base64");
      else throw new Error("BAD_OP");
    }
    process.stdout.write(JSON.stringify(out));
  } catch (e) { process.stdout.write(JSON.stringify({ error: String(e && e.message || e).slice(0, 40) })); process.exitCode = 1; }
  finally { if (seed) W.wipe(seed); }
});
