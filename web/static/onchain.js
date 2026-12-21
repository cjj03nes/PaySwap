"use strict";
// ENCREAZE Onchain Compatibility Module (t280u + t281u + t282u)
// Strictly NONCUSTODIAL browser connectors: public addresses only via standard injected providers.
// Supports Bitcoin (UniSat / Xverse / Leather), Solana (Phantom / Solflare / window.solana),
// Ethereum EVM (EIP-1193 + EIP-6963), and Stellar (Freighter window.freighterApi),
// plus Account Generated Multi-Chain Wallet & Asset Addresses (GET /api/account/addresses)
// and live non-signing mainnet RPC probes (GET /api/mainnet/readiness?probe=1).
// Strict CSP safe: zero inline scripts, zero inline styles, zero eval, zero fabricated data.
(function () {
  const ADDR_RE = {
    bitcoin: /^(bc1[02-9ac-hj-np-z]{11,71}|[13][1-9A-HJ-NP-Za-km-z]{25,34})$/,
    solana: /^[1-9A-HJ-NP-Za-km-z]{32,44}$/,
    ethereum: /^0x[0-9a-fA-F]{40}$/,
    stellar: /^G[A-Z2-7]{55}$/,
  };

  const EVM_CHAINS = {
    "0x1": "Ethereum Mainnet (0x1)",
    "0xaa36a7": "Ethereum Sepolia (0xaa36a7)",
    "0x89": "Polygon Mainnet (0x89)",
    "0xa4b1": "Arbitrum One (0xa4b1)",
    "0xa": "Optimism Mainnet (0xa)",
    "0x2105": "Base Mainnet (0x2105)",
    "0x38": "BNB Smart Chain (0x38)",
    "0xa86a": "Avalanche C-Chain (0xa86a)",
  };

  const eip6963Providers = [];
  const state = {
    bitcoin: { connected: false, address: null, wallet: null, network: "Bitcoin Mainnet", error: null },
    solana: { connected: false, address: null, wallet: null, network: "Solana Mainnet", error: null },
    ethereum: { connected: false, address: null, wallet: null, chainId: null, network: null, error: null },
    stellar: { connected: false, address: null, wallet: null, network: null, error: null },
  };

  function el(id) { return document.getElementById(id); }

  function escHtml(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function isMobileDevice() {
    return /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || "");
  }

  function shortAddr(addr) {
    if (!addr || addr.length < 16) return addr || "";
    return addr.slice(0, 8) + "…" + addr.slice(-6);
  }

  function formatChainId(cid) {
    if (!cid) return "Unknown chain";
    const norm = String(cid).toLowerCase();
    return EVM_CHAINS[norm] || ("EVM Chain " + norm);
  }

  function initEip6963() {
    if (typeof window === "undefined" || !window.addEventListener) return;
    window.addEventListener("eip6963:announceProvider", function (event) {
      const detail = event && event.detail;
      if (!detail || !detail.provider || !detail.info) return;
      const exists = eip6963Providers.some(function (p) {
        return p.info && p.info.uuid === detail.info.uuid;
      });
      if (!exists) {
        eip6963Providers.push(detail);
        renderWalletCards();
      }
    });
    try {
      window.dispatchEvent(new Event("eip6963:requestProvider"));
    } catch (_) {}
  }

  function getBitcoinProvider() {
    if (window.unisat && typeof window.unisat.requestAccounts === "function") {
      return { provider: window.unisat, name: "UniSat", kind: "unisat" };
    }
    if (window.XverseProviders && window.XverseProviders.BitcoinProvider) {
      return { provider: window.XverseProviders.BitcoinProvider, name: "Xverse", kind: "xverse" };
    }
    if (window.LeatherProvider && typeof window.LeatherProvider.request === "function") {
      return { provider: window.LeatherProvider, name: "Leather", kind: "leather" };
    }
    return null;
  }

  function getSolanaProvider() {
    if (window.phantom && window.phantom.solana && window.phantom.solana.isPhantom) {
      return { provider: window.phantom.solana, name: "Phantom" };
    }
    if (window.solflare && window.solflare.isSolflare) {
      return { provider: window.solflare, name: "Solflare" };
    }
    if (window.solana) {
      const name = window.solana.isPhantom ? "Phantom"
        : window.solana.isSolflare ? "Solflare"
        : window.solana.isBraveWallet ? "Brave Wallet"
        : "Solana Wallet";
      return { provider: window.solana, name: name };
    }
    return null;
  }

  function getEvmProvider() {
    if (eip6963Providers.length > 0) {
      const first = eip6963Providers[0];
      return {
        provider: first.provider,
        name: (first.info && first.info.name) || "EVM Wallet",
        discoveredCount: eip6963Providers.length,
        discoveredNames: eip6963Providers.map(function (p) { return (p.info && p.info.name) || "EVM"; }),
      };
    }
    const eth = window.ethereum;
    if (eth) {
      const name = eth.isMetaMask && !eth.isBraveWallet ? "MetaMask"
        : eth.isBraveWallet ? "Brave Wallet"
        : eth.isCoinbaseWallet ? "Coinbase Wallet"
        : eth.isRabby ? "Rabby"
        : eth.isTrust ? "Trust Wallet"
        : eth.isZerion ? "Zerion"
        : "EVM Wallet (EIP-1193)";
      return { provider: eth, name: name, discoveredCount: 1, discoveredNames: [name] };
    }
    return null;
  }

  function getStellarProvider() {
    const api = window.freighterApi;
    if (api && (typeof api.requestAccess === "function" || typeof api.getAddress === "function" || typeof api.getPublicKey === "function")) {
      return { provider: api, name: "Freighter" };
    }
    return null;
  }

  async function connectBitcoin() {
    const found = getBitcoinProvider();
    if (!found) {
      state.bitcoin.connected = false;
      state.bitcoin.address = null;
      state.bitcoin.error = "No Bitcoin browser wallet detected. Install UniSat, Xverse, or Leather to connect a public Bitcoin address.";
      renderWalletCards();
      return;
    }
    state.bitcoin.error = null;
    try {
      let addr = "";
      if (found.kind === "unisat") {
        const accs = await found.provider.requestAccounts();
        addr = Array.isArray(accs) && accs.length ? String(accs[0]) : "";
      } else if (found.kind === "leather") {
        const res = await found.provider.request("getAddresses");
        const list = res && res.result && Array.isArray(res.result.addresses) ? res.result.addresses : [];
        const p2wpkh = list.find(function (a) { return a.type === "p2wpkh"; }) || list[0];
        addr = p2wpkh ? String(p2wpkh.address || "") : "";
      } else if (found.kind === "xverse" && typeof found.provider.request === "function") {
        const res = await found.provider.request("getAccounts", { purposes: ["payment"] });
        const list = res && res.result && Array.isArray(res.result) ? res.result : [];
        addr = list[0] ? String(list[0].address || "") : "";
      }
      if (!ADDR_RE.bitcoin.test(addr)) {
        state.bitcoin.connected = false;
        state.bitcoin.address = null;
        state.bitcoin.error = "Wallet did not return a valid Bitcoin address.";
        renderWalletCards();
        return;
      }
      state.bitcoin.connected = true;
      state.bitcoin.address = addr;
      state.bitcoin.wallet = found.name;
      state.bitcoin.network = "Bitcoin Mainnet";
    } catch (e) {
      state.bitcoin.connected = false;
      state.bitcoin.address = null;
      state.bitcoin.error = "Bitcoin connect failed: " + String((e && e.message) || e || "unknown error");
    }
    renderWalletCards();
  }

  function disconnectBitcoin() {
    state.bitcoin.connected = false;
    state.bitcoin.address = null;
    state.bitcoin.error = null;
    renderWalletCards();
  }

  let solListenersBound = false;
  async function connectSolana() {
    const found = getSolanaProvider();
    if (!found) {
      state.solana.connected = false;
      state.solana.address = null;
      state.solana.error = "No Solana wallet extension detected. Install Phantom or Solflare, or open ENCREAZE inside your mobile wallet browser.";
      renderWalletCards();
      return;
    }
    state.solana.error = null;
    try {
      const resp = await found.provider.connect();
      const pk = (resp && resp.publicKey && typeof resp.publicKey.toString === "function")
        ? resp.publicKey.toString()
        : (found.provider.publicKey && typeof found.provider.publicKey.toString === "function"
          ? found.provider.publicKey.toString()
          : "");
      if (!ADDR_RE.solana.test(pk)) {
        state.solana.connected = false;
        state.solana.address = null;
        state.solana.error = "Wallet returned an invalid Solana public address. Nothing was saved.";
        renderWalletCards();
        return;
      }
      state.solana.connected = true;
      state.solana.address = pk;
      state.solana.wallet = found.name;
      state.solana.network = "Solana Mainnet";
      if (!solListenersBound && typeof found.provider.on === "function") {
        solListenersBound = true;
        found.provider.on("accountChanged", function (newPk) {
          if (newPk && typeof newPk.toString === "function" && ADDR_RE.solana.test(newPk.toString())) {
            state.solana.connected = true;
            state.solana.address = newPk.toString();
            state.solana.error = null;
          } else {
            state.solana.connected = false;
            state.solana.address = null;
          }
          renderWalletCards();
        });
        found.provider.on("disconnect", function () {
          state.solana.connected = false;
          state.solana.address = null;
          renderWalletCards();
        });
      }
    } catch (e) {
      state.solana.connected = false;
      state.solana.address = null;
      state.solana.error = (e && e.code === 4001)
        ? "Connection request cancelled in wallet."
        : ("Solana connect failed: " + String((e && e.message) || e || "unknown error"));
    }
    renderWalletCards();
  }

  async function disconnectSolana() {
    const found = getSolanaProvider();
    try {
      if (found && typeof found.provider.disconnect === "function") {
        await found.provider.disconnect();
      }
    } catch (_) {}
    state.solana.connected = false;
    state.solana.address = null;
    state.solana.error = null;
    renderWalletCards();
  }

  let evmListenersBound = false;
  async function connectEthereum() {
    const found = getEvmProvider();
    if (!found) {
      state.ethereum.connected = false;
      state.ethereum.address = null;
      state.ethereum.error = "No EVM wallet extension detected. Install MetaMask, Coinbase Wallet, or Rabby, or open ENCREAZE inside your mobile wallet browser.";
      renderWalletCards();
      return;
    }
    state.ethereum.error = null;
    try {
      const accounts = await found.provider.request({ method: "eth_requestAccounts" });
      const addr = Array.isArray(accounts) && accounts.length ? String(accounts[0]) : "";
      if (!ADDR_RE.ethereum.test(addr)) {
        state.ethereum.connected = false;
        state.ethereum.address = null;
        state.ethereum.error = "Wallet returned an invalid Ethereum address. Nothing was saved.";
        renderWalletCards();
        return;
      }
      let chainId = null;
      try {
        chainId = await found.provider.request({ method: "eth_chainId" });
      } catch (_) {
        chainId = null;
      }
      state.ethereum.connected = true;
      state.ethereum.address = addr;
      state.ethereum.wallet = found.name;
      state.ethereum.chainId = chainId;
      state.ethereum.network = formatChainId(chainId);

      if (!evmListenersBound && typeof found.provider.on === "function") {
        evmListenersBound = true;
        found.provider.on("accountsChanged", function (accs) {
          if (Array.isArray(accs) && accs.length && ADDR_RE.ethereum.test(String(accs[0]))) {
            state.ethereum.connected = true;
            state.ethereum.address = String(accs[0]);
            state.ethereum.error = null;
          } else {
            state.ethereum.connected = false;
            state.ethereum.address = null;
          }
          renderWalletCards();
        });
        found.provider.on("chainChanged", function (cid) {
          state.ethereum.chainId = cid;
          state.ethereum.network = formatChainId(cid);
          renderWalletCards();
        });
      }
    } catch (e) {
      state.ethereum.connected = false;
      state.ethereum.address = null;
      state.ethereum.error = (e && e.code === 4001)
        ? "Connection request cancelled in wallet."
        : ("Ethereum connect failed: " + String((e && e.message) || e || "unknown error"));
    }
    renderWalletCards();
  }

  function disconnectEthereum() {
    state.ethereum.connected = false;
    state.ethereum.address = null;
    state.ethereum.chainId = null;
    state.ethereum.network = null;
    state.ethereum.error = null;
    renderWalletCards();
  }

  async function connectStellar() {
    const found = getStellarProvider();
    if (!found) {
      state.stellar.connected = false;
      state.stellar.address = null;
      state.stellar.error = "Freighter wallet not detected. Install Freighter (Stellar browser extension) to connect a G… public key.";
      renderWalletCards();
      return;
    }
    state.stellar.error = null;
    try {
      let addr = "";
      if (typeof found.provider.requestAccess === "function") {
        const res = await found.provider.requestAccess();
        addr = typeof res === "string" ? res : (res && (res.address || res.publicKey)) || "";
      } else if (typeof found.provider.getAddress === "function") {
        const res = await found.provider.getAddress();
        addr = typeof res === "string" ? res : (res && (res.address || res.publicKey)) || "";
      } else if (typeof found.provider.getPublicKey === "function") {
        addr = await found.provider.getPublicKey();
      }
      if (!ADDR_RE.stellar.test(String(addr))) {
        state.stellar.connected = false;
        state.stellar.address = null;
        state.stellar.error = "Freighter did not return a valid Stellar G… public key.";
        renderWalletCards();
        return;
      }
      let net = "Stellar";
      try {
        if (typeof found.provider.getNetwork === "function") {
          const n = await found.provider.getNetwork();
          net = typeof n === "string" ? n : (n && n.network) || "Stellar";
        }
      } catch (_) {
        net = "Stellar";
      }
      state.stellar.connected = true;
      state.stellar.address = String(addr);
      state.stellar.wallet = found.name;
      state.stellar.network = net;
    } catch (e) {
      state.stellar.connected = false;
      state.stellar.address = null;
      state.stellar.error = "Stellar connect failed: " + String((e && e.message) || e || "unknown error");
    }
    renderWalletCards();
  }

  function disconnectStellar() {
    state.stellar.connected = false;
    state.stellar.address = null;
    state.stellar.network = null;
    state.stellar.error = null;
    renderWalletCards();
  }

  async function savePublicAddress(chainId) {
    const msgEl = el("oc-save-msg");
    const st = state[chainId];
    if (!st || !st.connected || !st.address) return;
    if (typeof window.api !== "function") {
      if (msgEl) msgEl.textContent = "Public address connected in browser: " + st.address;
      return;
    }
    if (msgEl) msgEl.textContent = "Saving public " + chainId + " address to your account…";
    try {
      const r = await window.api("/api/wallets/connect", {
        chain: chainId,
        address: st.address,
        method: "browser",
        connector: st.wallet || (chainId + " browser wallet"),
      });
      if (msgEl) msgEl.textContent = "Saved public " + chainId + " address: " + (r.address || st.address) + " (public key only).";
      if (typeof window.renderWallets === "function") {
        try { await window.renderWallets(); } catch (_) {}
      }
    } catch (e) {
      if (msgEl) msgEl.textContent = "Could not save public address: " + String((e && e.message) || e || "error");
    }
  }

  function buildMobileDeepLinks() {
    const url = (typeof window !== "undefined" && window.location && window.location.href) ? window.location.href : "";
    const hostPath = url.replace(/^https?:\/\//i, "");
    return {
      bitcoin: "https://unisat.io/",
      phantom: "https://phantom.app/ul/browse/" + encodeURIComponent(url) + "?ref=" + encodeURIComponent(window.location.origin || ""),
      metamask: "https://metamask.app.link/dapp/" + hostPath,
      freighter: "https://www.freighter.app/",
    };
  }

  function renderWalletCards() {
    const root = el("oc-wallets-grid");
    if (!root) return;
    const btcFound = getBitcoinProvider();
    const solFound = getSolanaProvider();
    const evmFound = getEvmProvider();
    const xlmFound = getStellarProvider();
    const links = buildMobileDeepLinks();
    const mobile = isMobileDevice();

    const cards = [
      {
        id: "bitcoin",
        title: "Bitcoin",
        subtitle: "UniSat · Xverse · Leather (Bech32 bc1q)",
        detected: !!btcFound,
        detectedLabel: btcFound ? btcFound.name + " detected" : "Not detected",
        st: state.bitcoin,
        installUrl: links.bitcoin,
        installLabel: "Get UniSat / Xverse",
      },
      {
        id: "solana",
        title: "Solana",
        subtitle: "Phantom · Solflare · Wallet Standard",
        detected: !!solFound,
        detectedLabel: solFound ? solFound.name + " detected" : "Not detected",
        st: state.solana,
        installUrl: links.phantom,
        installLabel: mobile ? "Open in Phantom Mobile" : "Get Phantom / Solflare",
      },
      {
        id: "ethereum",
        title: "Ethereum / EVM",
        subtitle: "EIP-1193 · EIP-6963 Multi-Wallet",
        detected: !!evmFound,
        detectedLabel: evmFound
          ? (evmFound.discoveredCount > 1
              ? evmFound.discoveredNames.join(", ") + " detected"
              : evmFound.name + " detected")
          : "Not detected",
        st: state.ethereum,
        installUrl: links.metamask,
        installLabel: mobile ? "Open in MetaMask Mobile" : "Get MetaMask / Rabby",
      },
      {
        id: "stellar",
        title: "Stellar",
        subtitle: "Freighter (window.freighterApi)",
        detected: !!xlmFound,
        detectedLabel: xlmFound ? xlmFound.name + " detected" : "Not detected",
        st: state.stellar,
        installUrl: links.freighter,
        installLabel: "Get Freighter",
      },
    ];

    root.innerHTML = cards.map(function (c) {
      const statusBadge = c.st.connected
        ? "<span class='wst wst-connected'>Connected</span>"
        : (c.detected
            ? "<span class='wst wst-connecting'>" + escHtml(c.detectedLabel) + "</span>"
            : "<span class='wst wst-disconnected'>Not detected</span>");

      const addrHtml = c.st.connected
        ? "<div class='onchain-addr mono' title='" + escHtml(c.st.address) + "'>" + escHtml(c.st.address) + "</div>" +
          "<div class='small muted onchain-meta'>" + escHtml(c.st.wallet || "") + " · " + escHtml(c.st.network || "") + " (" + escHtml(shortAddr(c.st.address)) + ")</div>"
        : "<div class='small muted onchain-meta'>" + escHtml(c.detected ? "Public address only. Never requests seed phrases or private keys." : "No browser wallet extension detected. Status is Not connected.") + "</div>";

      const errHtml = c.st.error ? "<div class='warn small'>" + escHtml(c.st.error) + "</div>" : "";

      const actionHtml = c.st.connected
        ? "<button type='button' class='btn sm ghost' data-oc-disconnect='" + c.id + "'>Disconnect</button>" +
          (typeof window.api === "function"
            ? " <button type='button' class='btn sm' data-oc-save='" + c.id + "'>Save public address</button>"
            : "")
        : (c.detected
            ? "<button type='button' class='btn sm' data-oc-connect='" + c.id + "'>Connect " + escHtml(c.title) + "</button>"
            : "<a class='btn sm ghost' href='" + escHtml(c.installUrl) + "' target='_blank' rel='noopener noreferrer'>" + escHtml(c.installLabel) + "</a>");

      return "<div class='onchain-card'>" +
        "<div class='onchain-head'><div><strong>" + escHtml(c.title) + "</strong><div class='small muted'>" + escHtml(c.subtitle) + "</div></div>" + statusBadge + "</div>" +
        addrHtml + errHtml +
        "<div class='row-actions mt-8'>" + actionHtml + "</div>" +
      "</div>";
    }).join("");

    root.querySelectorAll("[data-oc-connect]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const id = btn.getAttribute("data-oc-connect");
        if (id === "bitcoin") connectBitcoin();
        else if (id === "solana") connectSolana();
        else if (id === "ethereum") connectEthereum();
        else if (id === "stellar") connectStellar();
      });
    });

    root.querySelectorAll("[data-oc-disconnect]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const id = btn.getAttribute("data-oc-disconnect");
        if (id === "bitcoin") disconnectBitcoin();
        else if (id === "solana") disconnectSolana();
        else if (id === "ethereum") disconnectEthereum();
        else if (id === "stellar") disconnectStellar();
      });
    });

    root.querySelectorAll("[data-oc-save]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        savePublicAddress(btn.getAttribute("data-oc-save"));
      });
    });
  }

  async function loadAccountAddresses() {
    const root = el("oc-acct-addrs");
    if (!root) return;
    try {
      const resp = await fetch("/api/account/addresses", { credentials: "same-origin" });
      if (resp.status === 401 || resp.status === 403) {
        root.innerHTML = "<p class='small muted'>Log in to view your account's generated public wallet &amp; asset addresses.</p>";
        return;
      }
      if (!resp.ok) {
        root.innerHTML = "<p class='small muted'>Account addresses unavailable (HTTP " + resp.status + ").</p>";
        return;
      }
      const data = await resp.json();
      const assets = data.assets || {};
      const priority = [
        "BTC", "SOL", "USDC-SPL", "USDT-SPL", "ETH", "USDC-ERC20", "USDT-ERC20", "WBTC",
        "BASE", "ARB", "POL", "BNB", "AVAX", "OP", "XLM", "USDC-Stellar",
        "XRP", "LTC", "DOGE", "TRX", "USDT-TRC20", "BCH", "ZEC", "PI", "CRO", "ETC", "HYPE", "GBZS", "pBOT", "BONK"
      ];
      const seen = {};
      const order = [];
      priority.forEach(function (k) { if (assets[k]) { order.push(k); seen[k] = true; } });
      Object.keys(assets).forEach(function (k) { if (!seen[k]) order.push(k); });

      const rows = order.map(function (sym) {
        const item = assets[sym];
        const ref = item.mint ? ("Mint: " + item.mint) : item.contract ? ("Contract: " + item.contract) : item.issuer ? ("Issuer: " + item.issuer) : "Native asset";
        return "<div class='onchain-card'>" +
          "<div class='onchain-head'><strong>" + escHtml(sym) + "</strong><span class='pill'>" + escHtml(item.chain || "") + " · " + escHtml(item.standard || "") + "</span></div>" +
          "<div class='onchain-addr mono'>" + escHtml(item.address || "") + "</div>" +
          "<div class='small muted onchain-meta mono'>" + escHtml(ref) + "</div>" +
          "<div class='row-actions mt-8'><button type='button' class='btn sm ghost' data-oc-copy='" + escHtml(item.address || "") + "'>Copy public address</button></div>" +
        "</div>";
      }).join("");

      root.innerHTML =
        "<div class='onchain-grid'>" + rows + "</div>" +
        "<p class='small muted mt-8'>Generated automatically upon account creation (" + order.length + " assets across " + Object.keys(data.chains || {}).length + " chains) · Public addresses only · Private keys encrypted at rest via zeropointEncryption (" + escHtml(data.cipher || "AES-256-GCM") + ").</p>";

      root.querySelectorAll("[data-oc-copy]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          const val = btn.getAttribute("data-oc-copy") || "";
          if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
            navigator.clipboard.writeText(val).then(function () {
              const prev = btn.textContent;
              btn.textContent = "Copied";
              setTimeout(function () { btn.textContent = prev; }, 1400);
            }).catch(function () {});
          }
        });
      });
    } catch (_) {
      root.innerHTML = "<p class='small muted'>Account addresses unavailable.</p>";
    }
  }

  async function refreshMainnetReadiness() {
    const out = el("oc-rpc-out");
    const btn = el("oc-rpc-refresh");
    if (!out) return;
    if (btn) btn.disabled = true;
    out.innerHTML = "<p class='small muted'>Probing live mainnet RPCs (Solana, Ethereum, Stellar)…</p>";
    try {
      const resp = await fetch("/api/mainnet/readiness?probe=1", { credentials: "same-origin" });
      if (resp.status === 401 || resp.status === 403) {
        out.innerHTML = "<p class='small muted'>Owner authentication required to run live mainnet RPC probes (HTTP " + resp.status + "). No data fabricated.</p>";
        return;
      }
      const data = await resp.json();
      if (!resp.ok) {
        out.innerHTML = "<div class='warn small'>Live mainnet readiness unavailable (HTTP " + resp.status + ").</div>";
        return;
      }
      const m = data.mainnet || {};
      const lt = data.live_trading || {};
      const probes = data.rpc_probes || data.probes || {};
      const chains = m.chains || {};
      const sol = probes.solana || {};
      const eth = probes.ethereum || {};
      const xlm = probes.stellar || {};

      function chainRow(name, armed, probe, metricLabel, metricVal) {
        const ok = probe && probe.ok === true;
        const statusTxt = ok ? "Online" : (probe && probe.error ? ("Unavailable: " + probe.error) : "Not probed");
        const lat = (probe && typeof probe.latency_ms === "number") ? (probe.latency_ms.toFixed(1) + " ms") : "—";
        return "<div class='onchain-rpc-item'>" +
          "<div class='onchain-head'><strong>" + escHtml(name) + "</strong>" +
          "<span class='wst " + (ok ? "wst-connected" : "wst-disconnected") + "'>" + escHtml(ok ? "LIVE RPC OK" : "UNAVAILABLE") + "</span></div>" +
          "<div class='small muted'>Armed: <strong>" + (armed ? "YES" : "NO") + "</strong> · " + escHtml(metricLabel) + ": <span class='mono'>" + escHtml(metricVal != null ? String(metricVal) : "—") + "</span> · Latency: " + escHtml(lat) + "</div>" +
          (!ok ? "<div class='small muted'>" + escHtml(statusTxt) + "</div>" : "") +
        "</div>";
      }

      const modeBadge = m.mode ? escHtml(m.mode) : "UNKNOWN";
      const armedText = m.armed ? "ARMED" : "DISARMED";
      const capsText = (m.caps && m.caps.mode) ? escHtml(m.caps.mode) : (m.caps_mode ? escHtml(m.caps_mode) : "unset");
      const ksText = (m.kill_switch_active || (lt.kill_switch && lt.kill_switch.active)) ? "ACTIVE (BLOCKED)" : "OFF";

      out.innerHTML =
        "<div class='chips'>" +
          "<div class='chip'><span class='muted'>Mode</span><b>" + modeBadge + " · " + armedText + "</b></div>" +
          "<div class='chip'><span class='muted'>Caps</span><b>" + capsText + "</b></div>" +
          "<div class='chip'><span class='muted'>Kill-switch</span><b>" + ksText + "</b></div>" +
          "<div class='chip'><span class='muted'>ZeroPoint</span><b>Shield · Luck · Intelligence</b></div>" +
        "</div>" +
        "<div class='onchain-rpc-grid mt-12'>" +
          chainRow("Solana Mainnet", !!(chains.solana && chains.solana.armed !== undefined ? chains.solana.armed : chains.solana), sol, "Slot", sol.slot) +
          chainRow("Ethereum Mainnet", !!(chains.ethereum && chains.ethereum.armed !== undefined ? chains.ethereum.armed : chains.ethereum), eth, "Block", eth.block_number != null ? eth.block_number : eth.block) +
          chainRow("Stellar Mainnet", !!(chains.stellar && chains.stellar.armed !== undefined ? chains.stellar.armed : chains.stellar), xlm, "Ledger", xlm.latest_ledger != null ? xlm.latest_ledger : xlm.ledger) +
        "</div>";
    } catch (e) {
      out.innerHTML = "<div class='warn small'>Live mainnet RPC probe unavailable: " + escHtml((e && e.message) || e) + "</div>";
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function boot() {
    initEip6963();
    renderWalletCards();
    loadAccountAddresses();
    const rpcBtn = el("oc-rpc-refresh");
    if (rpcBtn) {
      rpcBtn.addEventListener("click", refreshMainnetReadiness);
    }
  }

  window.EncreazeOnchain = {
    version: "t282u",
    detect: function () {
      return {
        bitcoin: !!getBitcoinProvider(),
        solana: !!getSolanaProvider(),
        ethereum: !!getEvmProvider(),
        stellar: !!getStellarProvider(),
        eip6963Count: eip6963Providers.length,
        mobile: isMobileDevice(),
      };
    },
    state: state,
    connectBitcoin: connectBitcoin,
    connectSolana: connectSolana,
    connectEthereum: connectEthereum,
    connectStellar: connectStellar,
    loadAccountAddresses: loadAccountAddresses,
    refreshMainnetReadiness: refreshMainnetReadiness,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
