"use strict";
// ENCREAZE noncustodial wallet (t228u). This file runs ONLY in the wallet owner's browser (and in Node for the test suite).
//   * The 64-byte HD seed is drawn here with crypto.getRandomValues (the browser CSPRNG). It never leaves this page: it is not sent to the server,
//     not written to any browser storage, not logged, and wiped (fill(0)) after use.
//   * From the seed this file derives every chain address and asset address at the PUBLIC paths the server lists (/api/wallet/specs):
//     BIP32/BIP44 secp256k1 (EVM via keccak-256 + EIP-55, Bitcoin P2PKH via SHA-256 + RIPEMD160) and SLIP-0010 ed25519 (Solana, Stellar, Pi strkey).
//   * Ownership proof: the Solana chain key signs a one-time server challenge (ed25519). Only the public address and the signature are sent.
//   * t231u: every OTHER address signs the same challenge with its own key too (ed25519 for Stellar / Pi; secp256k1 ECDSA over SHA-256 with an
//     RFC 6979 deterministic nonce for EVM / Bitcoin, sending only the compressed PUBLIC key). This proves control of each address, so nobody can
//     register an address whose key they do not hold. Keys are wiped after each signature; only signatures and public keys leave this page.
//   * Backup: the seed is encrypted HERE with a passphrase the owner picks (PBKDF2-SHA256, 600,000 iterations -> AES-256-GCM) and handed to the owner
//     as a file download. The backup file and the passphrase are never uploaded. ENCREAZE cannot recover a lost backup.
//   PAPER mode: nothing here builds, signs or broadcasts a transaction. zeropointLuck is not used here and is never key material.
(function (root) {
  const C = root.crypto, subtle = C && C.subtle;
  const te = new TextEncoder();
  const HARD = 0x80000000;
  const B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
  const BACKUP_FORMAT = "encreaze-noncustodial-backup-v1";
  const PBKDF2_ITER = 600000;

  // ---- bytes ------------------------------------------------------------------------------------------------------------------------
  function concat(...a) { let n = 0; for (const x of a) n += x.length; const o = new Uint8Array(n); let i = 0; for (const x of a) { o.set(x, i); i += x.length; } return o; }
  function hex(u8) { let s = ""; for (const b of u8) s += b.toString(16).padStart(2, "0"); return s; }
  function fromHex(h) { if (typeof h !== "string" || h.length % 2 || /[^0-9a-fA-F]/.test(h)) throw new Error("BAD_HEX"); const o = new Uint8Array(h.length / 2); for (let i = 0; i < o.length; i++) o[i] = parseInt(h.substr(i * 2, 2), 16); return o; }
  function b64(u8) { let s = ""; for (const b of u8) s += String.fromCharCode(b); return root.btoa(s); }
  function unb64(s) { const t = root.atob(String(s)); const o = new Uint8Array(t.length); for (let i = 0; i < t.length; i++) o[i] = t.charCodeAt(i); return o; }
  function beBig(u8) { let x = 0n; for (const b of u8) x = (x << 8n) | BigInt(b); return x; }
  function leBig(u8) { let x = 0n; for (let i = u8.length - 1; i >= 0; i--) x = (x << 8n) | BigInt(u8[i]); return x; }
  function be32(x) { const o = new Uint8Array(32); for (let i = 31; i >= 0; i--) { o[i] = Number(x & 255n); x >>= 8n; } return o; }
  function le32(x) { const o = new Uint8Array(32); for (let i = 0; i < 32; i++) { o[i] = Number(x & 255n); x >>= 8n; } return o; }
  function ser32(i) { return new Uint8Array([(i >>> 24) & 255, (i >>> 16) & 255, (i >>> 8) & 255, i & 255]); }
  function wipe(...bs) { for (const b of bs) if (b && b.fill) b.fill(0); }
  function randomBytes(n) { const o = new Uint8Array(n); C.getRandomValues(o); return o; }

  // ---- hashes (SHA via WebCrypto; keccak-256 and RIPEMD-160 in plain JS) ---------------------------------------------------------------
  async function sha256(u8) { return new Uint8Array(await subtle.digest("SHA-256", u8)); }
  async function sha512(u8) { return new Uint8Array(await subtle.digest("SHA-512", u8)); }
  async function hmac256(key, data) { const k = await subtle.importKey("raw", key, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]); return new Uint8Array(await subtle.sign("HMAC", k, data)); }
  async function hmac512(key, data) { const k = await subtle.importKey("raw", key, { name: "HMAC", hash: "SHA-512" }, false, ["sign"]); return new Uint8Array(await subtle.sign("HMAC", k, data)); }

  const M64 = (1n << 64n) - 1n;
  const KRC = [0x0000000000000001n, 0x0000000000008082n, 0x800000000000808an, 0x8000000080008000n, 0x000000000000808bn, 0x0000000080000001n, 0x8000000080008081n,
    0x8000000000008009n, 0x000000000000008an, 0x0000000000000088n, 0x0000000080008009n, 0x000000008000000an, 0x000000008000808bn, 0x800000000000008bn,
    0x8000000000008089n, 0x8000000000008003n, 0x8000000000008002n, 0x8000000000000080n, 0x000000000000800an, 0x800000008000000an, 0x8000000080008081n,
    0x8000000000008080n, 0x0000000080000001n, 0x8000000080008008n];
  const KROT = [[0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61], [28, 55, 25, 21, 56], [27, 20, 39, 8, 14]];
  function rotl64(v, n) { return n === 0 ? v : ((v << BigInt(n)) | (v >> BigInt(64 - n))) & M64; }
  function keccakF(A) {
    const Cc = new Array(5), B = new Array(25);
    for (let r = 0; r < 24; r++) {
      for (let x = 0; x < 5; x++) Cc[x] = A[x] ^ A[x + 5] ^ A[x + 10] ^ A[x + 15] ^ A[x + 20];
      for (let x = 0; x < 5; x++) { const D = Cc[(x + 4) % 5] ^ rotl64(Cc[(x + 1) % 5], 1); for (let y = 0; y < 5; y++) A[x + 5 * y] ^= D; }
      for (let x = 0; x < 5; x++) for (let y = 0; y < 5; y++) B[y + 5 * ((2 * x + 3 * y) % 5)] = rotl64(A[x + 5 * y], KROT[x][y]);
      for (let x = 0; x < 5; x++) for (let y = 0; y < 5; y++) A[x + 5 * y] = B[x + 5 * y] ^ ((~B[(x + 1) % 5 + 5 * y] & M64) & B[(x + 2) % 5 + 5 * y]);
      A[0] ^= KRC[r];
    }
  }
  function keccak256(msg) {
    const rate = 136, A = new Array(25).fill(0n);
    const padLen = rate - (msg.length % rate);
    const p = new Uint8Array(msg.length + padLen); p.set(msg); p[msg.length] ^= 0x01; p[p.length - 1] ^= 0x80;
    for (let off = 0; off < p.length; off += rate) {
      for (let i = 0; i < rate / 8; i++) { let v = 0n; for (let j = 7; j >= 0; j--) v = (v << 8n) | BigInt(p[off + i * 8 + j]); A[i] ^= v; }
      keccakF(A);
    }
    const out = new Uint8Array(32);
    for (let i = 0; i < 4; i++) { let v = A[i]; for (let j = 0; j < 8; j++) { out[i * 8 + j] = Number(v & 255n); v >>= 8n; } }
    return out;
  }

  const RL = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 7, 4, 13, 1, 10, 6, 15, 3, 12, 0, 9, 5, 2, 14, 11, 8, 3, 10, 14, 4, 9, 15, 8, 1, 2, 7, 0, 6, 13, 11, 5, 12,
    1, 9, 11, 10, 0, 8, 12, 4, 13, 3, 7, 15, 14, 5, 6, 2, 4, 0, 5, 9, 7, 12, 2, 10, 14, 1, 3, 8, 11, 6, 15, 13];
  const RR = [5, 14, 7, 0, 9, 2, 11, 4, 13, 6, 15, 8, 1, 10, 3, 12, 6, 11, 3, 7, 0, 13, 5, 10, 14, 15, 8, 12, 4, 9, 1, 2, 15, 5, 1, 3, 7, 14, 6, 9, 11, 8, 12, 2, 10, 0, 4, 13,
    8, 6, 4, 1, 3, 11, 15, 0, 5, 12, 2, 13, 9, 7, 10, 14, 12, 15, 10, 4, 1, 5, 8, 7, 6, 2, 13, 14, 0, 3, 9, 11];
  const SL = [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8, 7, 6, 8, 13, 11, 9, 7, 15, 7, 12, 15, 9, 11, 7, 13, 12, 11, 13, 6, 7, 14, 9, 13, 15, 14, 8, 13, 6, 5, 12, 7, 5,
    11, 12, 14, 15, 14, 15, 9, 8, 9, 14, 5, 6, 8, 6, 5, 12, 9, 15, 5, 11, 6, 8, 13, 12, 5, 12, 13, 14, 11, 8, 5, 6];
  const SR = [8, 9, 9, 11, 13, 15, 15, 5, 7, 7, 8, 11, 14, 14, 12, 6, 9, 13, 15, 7, 12, 8, 9, 11, 7, 7, 12, 7, 6, 15, 13, 11, 9, 7, 15, 11, 8, 6, 6, 14, 12, 13, 5, 14, 13, 13, 7, 5,
    15, 5, 8, 11, 14, 14, 6, 14, 6, 9, 12, 9, 12, 5, 15, 8, 8, 5, 12, 9, 12, 5, 14, 6, 8, 13, 6, 5, 15, 13, 11, 11];
  const KL = [0x00000000, 0x5a827999, 0x6ed9eba1, 0x8f1bbcdc, 0xa953fd4e], KR = [0x50a28be6, 0x5c4dd124, 0x6d703ef3, 0x7a6d76e9, 0x00000000];
  function rotl32(x, n) { return ((x << n) | (x >>> (32 - n))) >>> 0; }
  function rf(j, x, y, z) { return j < 16 ? (x ^ y ^ z) : j < 32 ? ((x & y) | (~x & z)) : j < 48 ? ((x | ~y) ^ z) : j < 64 ? ((x & z) | (y & ~z)) : (x ^ (y | ~z)); }
  function ripemd160(msg) {
    const ml = msg.length, padLen = ((ml + 9 + 63) >> 6) << 6;
    const p = new Uint8Array(padLen); p.set(msg); p[ml] = 0x80;
    const bits = ml * 8; for (let i = 0; i < 8; i++) p[padLen - 8 + i] = Math.floor(bits / Math.pow(2, 8 * i)) & 255;
    let h0 = 0x67452301, h1 = 0xefcdab89, h2 = 0x98badcfe, h3 = 0x10325476, h4 = 0xc3d2e1f0;
    const X = new Array(16);
    for (let off = 0; off < padLen; off += 64) {
      for (let i = 0; i < 16; i++) X[i] = (p[off + 4 * i] | (p[off + 4 * i + 1] << 8) | (p[off + 4 * i + 2] << 16) | (p[off + 4 * i + 3] << 24)) >>> 0;
      let al = h0, bl = h1, cl = h2, dl = h3, el = h4, ar = h0, br = h1, cr = h2, dr = h3, er = h4;
      for (let j = 0; j < 80; j++) {
        let t = (rotl32((al + rf(j, bl, cl, dl) + X[RL[j]] + KL[j >> 4]) >>> 0, SL[j]) + el) >>> 0;
        al = el; el = dl; dl = rotl32(cl, 10); cl = bl; bl = t;
        t = (rotl32((ar + rf(79 - j, br, cr, dr) + X[RR[j]] + KR[j >> 4]) >>> 0, SR[j]) + er) >>> 0;
        ar = er; er = dr; dr = rotl32(cr, 10); cr = br; br = t;
      }
      const t = (h1 + cl + dr) >>> 0; h1 = (h2 + dl + er) >>> 0; h2 = (h3 + el + ar) >>> 0; h3 = (h4 + al + br) >>> 0; h4 = (h0 + bl + cr) >>> 0; h0 = t;
    }
    const out = new Uint8Array(20);
    [h0, h1, h2, h3, h4].forEach((h, i) => { out[4 * i] = h & 255; out[4 * i + 1] = (h >>> 8) & 255; out[4 * i + 2] = (h >>> 16) & 255; out[4 * i + 3] = (h >>> 24) & 255; });
    return out;
  }

  // ---- secp256k1 (Jacobian coordinates, BigInt) ------------------------------------------------------------------------------------
  const SP = (1n << 256n) - (1n << 32n) - 977n;
  const SN = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141n;
  const SG = [0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798n, 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8n, 1n];
  function md(a, m) { const r = a % m; return r < 0n ? r + m : r; }
  function powm(b, e, m) { let r = 1n; b = md(b, m); while (e > 0n) { if (e & 1n) r = (r * b) % m; b = (b * b) % m; e >>= 1n; } return r; }
  function jDouble(P) {
    if (!P || P[1] === 0n) return null;
    const [X, Y, Z] = P, A = (X * X) % SP, B = (Y * Y) % SP, Cq = (B * B) % SP;
    const D = md(2n * (md((X + B) * (X + B), SP) - A - Cq), SP), E = (3n * A) % SP, F = (E * E) % SP;
    const X3 = md(F - 2n * D, SP), Y3 = md(E * (D - X3) - 8n * Cq, SP), Z3 = md(2n * Y * Z, SP);
    return [X3, Y3, Z3];
  }
  function jAdd(P, Q) {
    if (!P) return Q; if (!Q) return P;
    const [X1, Y1, Z1] = P, [X2, Y2, Z2] = Q;
    const Z1Z1 = (Z1 * Z1) % SP, Z2Z2 = (Z2 * Z2) % SP, U1 = (X1 * Z2Z2) % SP, U2 = (X2 * Z1Z1) % SP;
    const S1 = (Y1 * Z2 % SP) * Z2Z2 % SP, S2 = (Y2 * Z1 % SP) * Z1Z1 % SP;
    if (U1 === U2) return S1 === S2 ? jDouble(P) : null;
    const H = md(U2 - U1, SP), R = md(S2 - S1, SP), H2 = (H * H) % SP, H3 = (H * H2) % SP, U1H2 = (U1 * H2) % SP;
    const X3 = md(R * R - H3 - 2n * U1H2, SP), Y3 = md(R * (U1H2 - X3) - S1 * H3, SP), Z3 = (H * Z1 % SP) * Z2 % SP;
    return [X3, Y3, Z3];
  }
  function secpMul(k) { let R = null, Q = SG; while (k > 0n) { if (k & 1n) R = jAdd(R, Q); Q = jDouble(Q); k >>= 1n; } return R; }
  function secpPublic(priv) {
    const k = beBig(priv); if (k < 1n || k >= SN) throw new Error("UINT256_RANGE");
    const P = secpMul(k), zi = powm(P[2], SP - 2n, SP), zi2 = (zi * zi) % SP;
    const x = (P[0] * zi2) % SP, y = (P[1] * zi2 % SP) * zi % SP;
    return { compressed: concat(new Uint8Array([y & 1n ? 3 : 2]), be32(x)), uncompressed: concat(new Uint8Array([4]), be32(x), be32(y)) };
  }

  // t231u: ECDSA secp256k1 over SHA-256(msg), RFC 6979 deterministic nonce (HMAC-SHA256), low-s. Returns 64 bytes r || s.
  async function secpSign(priv, msg) {
    const d = beBig(priv); if (d < 1n || d >= SN) throw new Error("UINT256_RANGE");
    const h1 = await sha256(msg), z = md(beBig(h1), SN), zo = be32(z);
    let V = new Uint8Array(32).fill(1), K = new Uint8Array(32);
    K = await hmac256(K, concat(V, new Uint8Array([0]), priv, zo)); V = await hmac256(K, V);
    K = await hmac256(K, concat(V, new Uint8Array([1]), priv, zo)); V = await hmac256(K, V);
    for (let i = 0; i < 64; i++) {
      V = await hmac256(K, V);
      const k = beBig(V);
      if (k >= 1n && k < SN) {
        const P = secpMul(k), zi = powm(P[2], SP - 2n, SP), x = (P[0] * zi % SP) * zi % SP, r = x % SN;
        let s = md(powm(k, SN - 2n, SN) * (z + r * d), SN);
        if (r !== 0n && s !== 0n) { if (s > SN / 2n) s = SN - s; wipe(K, V); return concat(be32(r), be32(s)); }
      }
      K = await hmac256(K, concat(V, new Uint8Array([0]))); V = await hmac256(K, V);
    }
    throw new Error("NONCE");
  }

  // ---- ed25519 (extended coordinates, BigInt; RFC 8032) -------------------------------------------------------------------------------
  const EP = (1n << 255n) - 19n;
  const EL = (1n << 252n) + 27742317777372353535851937790883648493n;
  const ED = md(-121665n * powm(121666n, EP - 2n, EP), EP), ED2 = (2n * ED) % EP;
  const EBx = 15112221349535400772501151409588531511454012693041857206046113283949847762202n;
  const EBy = 46316835694926478169428394003475163141307993866256225615783033603165251855960n;
  const EB = [EBx, EBy, 1n, (EBx * EBy) % EP];
  function eAdd(P, Q) {
    const A = md((P[1] - P[0]) * (Q[1] - Q[0]), EP), B = md((P[1] + P[0]) * (Q[1] + Q[0]), EP), Cc = (P[3] * ED2 % EP) * Q[3] % EP, D = (P[2] * 2n % EP) * Q[2] % EP;
    const E = md(B - A, EP), F = md(D - Cc, EP), G = (D + Cc) % EP, H = (B + A) % EP;
    return [(E * F) % EP, (G * H) % EP, (F * G) % EP, (E * H) % EP];
  }
  function eMul(k) { let R = [0n, 1n, 1n, 0n], Q = EB; while (k > 0n) { if (k & 1n) R = eAdd(R, Q); Q = eAdd(Q, Q); k >>= 1n; } return R; }
  function eEncode(P) { const zi = powm(P[2], EP - 2n, EP), x = (P[0] * zi) % EP, y = (P[1] * zi) % EP; const o = le32(y); if (x & 1n) o[31] |= 0x80; return o; }
  async function edExpand(seed) {
    if (!(seed instanceof Uint8Array) || seed.length !== 32) throw new Error("ED25519_SEED");
    const h = await sha512(seed); const a = h.slice(0, 32); a[0] &= 248; a[31] &= 127; a[31] |= 64;
    const out = { a: leBig(a), prefix: h.slice(32) }; wipe(a, h); return out;
  }
  async function edPublic(seed) { const { a } = await edExpand(seed); return eEncode(eMul(a)); }
  async function edSign(seed, msg) {
    const { a, prefix } = await edExpand(seed), A = eEncode(eMul(a));
    const r = md(leBig(await sha512(concat(prefix, msg))), EL), R = eEncode(eMul(r));
    const k = md(leBig(await sha512(concat(R, A, msg))), EL), S = md(r + k * a, EL);
    wipe(prefix);
    return concat(R, le32(S));
  }

  // ---- encodings -------------------------------------------------------------------------------------------------------------------
  function base58(u8) { let x = beBig(u8), out = ""; while (x > 0n) { out = B58[Number(x % 58n)] + out; x /= 58n; } for (const b of u8) { if (b !== 0) break; out = "1" + out; } return out; }
  function eip55(addr20) {
    const h = hex(addr20), ck = hex(keccak256(te.encode(h))); let out = "0x";
    for (let i = 0; i < 40; i++) out += parseInt(ck[i], 16) >= 8 ? h[i].toUpperCase() : h[i];
    return out;
  }
  async function btcP2PKH(compressed) {
    const payload = concat(new Uint8Array([0]), ripemd160(await sha256(compressed)));
    const chk = (await sha256(await sha256(payload))).slice(0, 4);
    return base58(concat(payload, chk));
  }
  function crc16xmodem(buf) { let crc = 0; for (const b of buf) { crc ^= b << 8; for (let i = 0; i < 8; i++) crc = (crc & 0x8000) ? ((crc << 1) ^ 0x1021) & 0xffff : (crc << 1) & 0xffff; } return crc; }
  function base32(u8) { const A = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"; let bits = 0, val = 0, out = ""; for (const b of u8) { val = ((val << 8) | b) & 0xffff; bits += 8; while (bits >= 5) { out += A[(val >>> (bits - 5)) & 31]; bits -= 5; } } if (bits > 0) out += A[(val << (5 - bits)) & 31]; return out; }
  function stellarAddress(pub) { const p = new Uint8Array(35); p[0] = 6 << 3; p.set(pub, 1); const c = crc16xmodem(p.subarray(0, 33)); p[33] = c & 0xff; p[34] = c >> 8; return base32(p); }

  // ---- HD derivation -------------------------------------------------------------------------------------------------------------------
  function parsePath(p) {
    if (typeof p !== "string" || !/^m(\/\d{1,10}'?){1,6}$/.test(p)) throw new Error("BAD_PATH");
    return p.split("/").slice(1).map((x) => { const h = x.endsWith("'"); const n = parseInt(x, 10); if (n >= HARD) throw new Error("BAD_PATH"); return h ? n + HARD : n; });
  }
  async function bip32Priv(seed, path) {
    const I = await hmac512(te.encode("Bitcoin seed"), seed);
    let k = I.slice(0, 32), c = I.slice(32); wipe(I);
    let kb = beBig(k); if (kb < 1n || kb >= SN) throw new Error("BIP32_INVALID");
    for (const i of parsePath(path)) {
      const data = i >= HARD ? concat(new Uint8Array(1), k, ser32(i)) : concat(secpPublic(k).compressed, ser32(i));
      const J = await hmac512(c, data); wipe(data);
      const il = beBig(J.subarray(0, 32)), child = (il + kb) % SN;
      if (il >= SN || child === 0n) { wipe(J); throw new Error("BIP32_INVALID"); }
      wipe(k, c); kb = child; k = be32(child); c = J.slice(32); wipe(J);
    }
    wipe(c);
    return k;
  }
  async function slip10Ed(seed, path) {
    const I = await hmac512(te.encode("ed25519 seed"), seed);
    let k = I.slice(0, 32), c = I.slice(32); wipe(I);
    for (const i of parsePath(path)) {
      if (i < HARD) throw new Error("ED25519_HARDENED_ONLY");
      const J = await hmac512(c, concat(new Uint8Array(1), k, ser32(i)));
      wipe(k, c); k = J.slice(0, 32); c = J.slice(32); wipe(J);
    }
    wipe(c);
    return k;
  }
  const KINDS = ["solana", "stellar", "evm", "bitcoin"];
  async function addressFor(seed, kind, path) {
    if (!KINDS.includes(kind)) throw new Error("BAD_KIND");
    const ed = kind === "solana" || kind === "stellar";
    const k = ed ? await slip10Ed(seed, path) : await bip32Priv(seed, path);
    try {
      if (kind === "solana") return base58(await edPublic(k));
      if (kind === "stellar") return stellarAddress(await edPublic(k));
      const pub = secpPublic(k);
      return kind === "evm" ? eip55(keccak256(pub.uncompressed.subarray(1)).subarray(12)) : await btcP2PKH(pub.compressed);
    } finally { wipe(k); }
  }
  async function deriveAll(seed, specs, onProgress) {
    if (!Array.isArray(specs) || !specs.length || specs.length > 400) throw new Error("BAD_SPECS");
    const out = [];
    for (let i = 0; i < specs.length; i++) {
      const s = specs[i];
      out.push({ id: s.id, address: await addressFor(seed, s.kind, s.path) });
      if (onProgress && (i % 8 === 7 || i === specs.length - 1)) onProgress(i + 1, specs.length);
    }
    return out;
  }
  async function signChallenge(seed, solanaPath, message) {
    const k = await slip10Ed(seed, solanaPath);
    try {
      const pub = await edPublic(k), sig = await edSign(k, te.encode(message));
      return { chain: "solana", address: base58(pub), signature: hex(sig), alg: "ed25519" };
    } finally { wipe(k); }
  }
  // t231u: one ownership signature per address (except the Solana chain address, which signChallenge covers), over the same challenge message.
  async function signAddresses(seed, specs, message, onProgress) {
    const msg = te.encode(message), out = [];
    for (let i = 0; i < specs.length; i++) {
      const s = specs[i];
      if (s.id === "chain:solana") continue;
      const ed = s.kind === "solana" || s.kind === "stellar";
      const k = ed ? await slip10Ed(seed, s.path) : await bip32Priv(seed, s.path);
      try {
        if (ed) out.push({ id: s.id, alg: "ed25519", signature: hex(await edSign(k, msg)) });
        else out.push({ id: s.id, alg: "secp256k1", pubkey: hex(secpPublic(k).compressed), signature: hex(await secpSign(k, msg)) });
      } finally { wipe(k); }
      if (onProgress && (i % 8 === 7 || i === specs.length - 1)) onProgress(i + 1, specs.length);
    }
    return out;
  }
  // New seed. A BIP32 "invalid key" (probability about 2^-127) redraws the whole seed.
  async function newWallet(specs, onProgress) {
    for (let attempt = 0; attempt < 4; attempt++) {
      const seed = randomBytes(64);
      try { return { seed, addresses: await deriveAll(seed, specs, onProgress) }; }
      catch (e) { wipe(seed); if (String(e && e.message) !== "BIP32_INVALID") throw e; }
    }
    throw new Error("RNG");
  }

  // ---- backup file (encrypted in the browser; never uploaded) --------------------------------------------------------------------------
  async function passKey(passphrase, salt, iterations) {
    const base = await subtle.importKey("raw", te.encode(passphrase), "PBKDF2", false, ["deriveKey"]);
    return subtle.deriveKey({ name: "PBKDF2", hash: "SHA-256", salt, iterations }, base, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
  }
  async function encryptBackup(seed, passphrase, meta) {
    if (typeof passphrase !== "string" || passphrase.length < 10) throw new Error("WEAK_PASSPHRASE");
    const salt = randomBytes(16), iv = randomBytes(12), aad = te.encode(BACKUP_FORMAT);
    const key = await passKey(passphrase, salt, PBKDF2_ITER);
    const ct = new Uint8Array(await subtle.encrypt({ name: "AES-GCM", iv, additionalData: aad }, key, seed));
    return { format: BACKUP_FORMAT, created: new Date().toISOString(), kdf: { name: "PBKDF2-SHA256", iterations: PBKDF2_ITER, salt: b64(salt) },
      cipher: "AES-256-GCM", iv: b64(iv), ciphertext: b64(ct), public: meta || {},
      note: "ENCREAZE noncustodial wallet backup. Encrypted in your browser with your passphrase. ENCREAZE never had a copy and cannot recover it." };
  }
  async function decryptBackup(obj, passphrase) {
    if (!obj || obj.format !== BACKUP_FORMAT) throw new Error("NOT_A_BACKUP");
    const it = Number(obj.kdf && obj.kdf.iterations);
    if (!(it >= 100000 && it <= 10000000)) throw new Error("NOT_A_BACKUP");
    const key = await passKey(String(passphrase || ""), unb64(obj.kdf.salt), it);
    let seed;
    try { seed = new Uint8Array(await subtle.decrypt({ name: "AES-GCM", iv: unb64(obj.iv), additionalData: te.encode(BACKUP_FORMAT) }, key, unb64(obj.ciphertext))); }
    catch (e) { throw new Error("WRONG_PASSPHRASE"); }
    if (seed.length !== 64) { wipe(seed); throw new Error("NOT_A_BACKUP"); }
    return seed;
  }

  const api = { newWallet, deriveAll, addressFor, signChallenge, signAddresses, encryptBackup, decryptBackup, wipe, BACKUP_FORMAT, PBKDF2_ITER,
    // primitives exported for the published-vector tests
    _t: { keccak256, ripemd160, sha256, hmac512, bip32Priv, slip10Ed, secpPublic, secpSign, edPublic, edSign, base58, hex, fromHex, stellarAddress } };
  root.NCWallet = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
