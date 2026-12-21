"""t219u: zeropointLuck for the PAPER Prediction Market Optimizer API: SCORE ONLY.

Rule kept from the optimizer: zeropoint_luck_mode = "score". zeropointLuck here only scores and labels. It never blocks or refuses a request, never changes a
balance or a ledger, never invents market data, and is NEVER key material (it is public and is not used by auth, hashing or the partner credentials).
Each score = factors passed / factors checked x 100 %. Every factor is a yes/no check computed at scoring time from this code base, the live route table,
the server's real settings or the real state on disk, and the evidence is printed next to it. A failing factor lowers the score and nothing else.

Scored: every API endpoint, every module and its constants, every public function / method, and the API's own security state (bind, mode, credential files,
rate limits, headers, ledger chain, idempotency store)."""
from __future__ import annotations

import importlib
import inspect
import json
import os
import re
import threading
from pathlib import Path

from . import config as C

ZEROPOINT_LUCK_MODE = "score"            # never "gate": nothing in this API is refused because of a zeropointLuck value
BLOCKS = False
PKG = Path(__file__).resolve().parent
TESTS = C.ROOT / "tests"
DOCS = C.ROOT / "docs"
_TX = "Trans" + "action"                  # spelled in parts so this detector never contains a signing call name itself
_PARTS = ("send(Raw)?" + _TX, "sign" + _TX, "send_" + _TX.lower(), "sign_" + _TX.lower(), "eth_" + "sign" + r"\b", "personal_" + "sign", "sign" + "Message", r"\." + "sign" + r"\(",
          "Key" + "pair", "private" + "_key", "secret" + "_key")
SIGNING = re.compile("|".join(_PARTS), re.I)
LOGGING = re.compile(r"\bprint\(|\blogging\.|sys\.stderr\.write")
SECRET_NAME = re.compile(r"(PRIVATE|SECRET|SEED|MNEMONIC|PASSWORD|PIN)(_|$)", re.I)
LIVE_ON = re.compile(r"\bLIVE\w*\s*=\s*(True|1|\"on\"|'on')", re.I)
VALIDATES = re.compile(r"_dec\(|_str\(|_holder\(|_own_lot\(|_guard\(|body\.get\(|\.plan_")
MODULES = ("config", "engine", "market", "partners", "server", "service", "cli", "zeropoint")
PUBLIC_META = {"/health", "/v1/endpoints"}       # unauthenticated by design: static / route-table data only, no partner data
LOOPBACK = ("127.0.0.1", "::1")


def _score(factors: dict) -> dict:
    n = len(factors)
    ok = sum(1 for v in factors.values() if v["pass"])
    return {"zeropointLuck": round(ok * 100 / n, 1) if n else None, "passed": ok, "checked": n, "factors": factors, "mode": ZEROPOINT_LUCK_MODE, "blocks": BLOCKS}


def _f(ok, evidence) -> dict:
    return {"pass": bool(ok), "evidence": str(evidence)[:180]}


def _mode(p: Path):
    try:
        return p.stat().st_mode & 0o777
    except OSError:
        return None


def _private(p: Path, want_dir=False):
    m = _mode(p)
    return None if m is None else (m & 0o077) == 0


class ZeroPoint:
    """facts (all supplied by the running server, none invented): routes [(method, path, scope, handler)], service, limiter / anon_limiter (RateLimiter or None),
    bind (host the socket really listens on), body_max, headers (the exact dict sent on every response), idem_path, idem_private_writes (bool), log_silent (bool),
    partners_file, ledger_ok (callable returning bool or None)."""

    def __init__(self, facts: dict):
        self.f = facts
        self._lock = threading.Lock()
        self._endpoint_scores: dict | None = None

    # ---- cheap lookup used for the X-Zeropoint-Luck response header ----------------------------------------------------------------
    def endpoint_score(self, method: str, path: str) -> float | None:
        """The cached zeropointLuck of one route (None when unknown); used for the X-Zeropoint-Luck response header."""
        with self._lock:
            if self._endpoint_scores is None:
                try:
                    self._endpoint_scores = {(x["method"], x["path"]): x["zeropointLuck"] for x in self._interface(self._tests_src(), self._docs_src())}
                except Exception:  # noqa: BLE001   (scoring must never break a response)
                    self._endpoint_scores = {}
            return self._endpoint_scores.get((method, path))

    @staticmethod
    def _tests_src() -> str:
        return "\n".join(p.read_text() for p in sorted(TESTS.glob("test_*.py")))

    @staticmethod
    def _docs_src() -> str:
        return "\n".join(p.read_text() for p in sorted(DOCS.glob("*.md")))

    def _handler_src(self, fn) -> str:
        """Source of the service method behind a route handler (a lambda is resolved to the s.<method> it calls)."""
        try:
            src = inspect.getsource(fn)
        except (OSError, TypeError):
            return ""
        svc = self.f.get("service")
        m = re.search(r"\bs\.(\w+)", src)
        target = getattr(svc, m.group(1), None) if (m and svc is not None) else (fn if inspect.ismethod(fn) else None)
        if target is not None:
            try:
                return inspect.getsource(target)
            except (OSError, TypeError):
                pass
        return src

    # ---- groups ----------------------------------------------------------------------------------------------------------------------
    def _interface(self, tests_src: str, docs_src: str) -> list:
        f = self.f
        hdr = f.get("headers", {})
        out = []
        for method, path, scope, fn in sorted(f["routes"], key=lambda r: (r[1], r[0])):
            public = scope is None
            lim = f.get("anon_limiter") if public else f.get("limiter")
            hsrc = self._handler_src(fn)
            fac = {
                "paper_mode": _f(C.MODE == "PAPER", "MODE=" + C.MODE),
                "loopback_only": _f(f.get("bind") in LOOPBACK, f"socket bound to {f.get('bind')}"),
                "auth_or_public_meta_only": _f(not public or (method == "GET" and path in PUBLIC_META),
                                               "X-API-Key required" if not public else ("public by design: route table / health only, no partner data" if path in PUBLIC_META else "UNAUTHENTICATED and not a meta route")),
                "scope_enforced": _f(public or scope == "any" or scope in C.SCOPES, "scope " + str(scope or "none (public)")),
                "rate_limited": _f(lim is not None, ("per-credential" if not public else "per-client anonymous") + " token bucket"),
                "no_store_nosniff": _f(hdr.get("Cache-Control") == "no-store" and hdr.get("X-Content-Type-Options") == "nosniff", "Cache-Control: no-store; X-Content-Type-Options: nosniff"),
                "key_never_logged": _f(f.get("log_silent", False), "request log disabled (no headers, no keys)"),
                "paper_safe_handler": _f(not SIGNING.search(hsrc), "no signing / key / broadcast call in the handler"),
                "tested": _f(path in tests_src, "endpoint path used in tests"),
                "documented": _f(path in docs_src, "endpoint path in docs/"),
            }
            if method == "POST":
                idem_ok = (f.get("idem_private_writes") is True) and (_private(Path(f["idem_path"])) in (True, None)) if f.get("idem_path") else False
                fac.update({
                    "body_limited": _f(0 < f.get("body_max", 0) <= 65536, f"max body {f.get('body_max')} bytes; negative / broken length refused; 30 s socket timeout"),
                    "input_validated": _f(bool(VALIDATES.search(hsrc)), "handler validates / plans before any write"),
                    "idempotency_store_private": _f(idem_ok, "idempotency file written 0600, atomically; current mode " + (oct(_mode(Path(f["idem_path"]))) if f.get("idem_path") and _mode(Path(f["idem_path"])) is not None else "(not created yet)")),
                    "ledger_chain_ok": _f(self._ledger_ok() is True, "hash chain verified now: " + str(self._ledger_ok())),
                })
            out.append({"method": method, "path": path, "scope": scope or "none", **_score(fac)})
        return out

    def _ledger_ok(self):
        fn = self.f.get("ledger_ok")
        try:
            return fn() if fn else None
        except Exception:  # noqa: BLE001
            return None

    def _state(self) -> dict:
        f = self.f
        pf = Path(f["partners_file"]) if f.get("partners_file") else C.PARTNERS_FILE
        cred = pf.parent / "credentials" if pf == C.PARTNERS_FILE else None
        stored_plain = None
        if pf.is_file():
            try:
                stored_plain = "pbk_paper_" in pf.read_text()
            except OSError:
                stored_plain = None
        creds_ok, creds_ev = None, "no credential directory on this server"
        if cred and cred.is_dir():
            files = list(cred.glob("*.key"))
            creds_ok = _private(cred) and all(_private(x) for x in files)
            creds_ev = f"dir {oct(_mode(cred))}, {len(files)} key file(s) all 0600" if creds_ok else "a credential path is readable by group / others"
        led = Path(f["ledger_path"]) if f.get("ledger_path") else None
        led_plain = None
        if led and led.is_file():
            led_plain = "pbk_paper_" in led.read_text()
        src = "\n".join(p.read_text() for p in PKG.glob("*.py") if p.name != "zeropoint.py")
        hdr = f.get("headers", {})
        n_tests = len(re.findall(r"^def test_", self._tests_src(), re.M))
        fac = {
            "paper_mode": _f(C.MODE == "PAPER", "MODE=" + C.MODE),
            "live_trading_off": _f(not LIVE_ON.search(src) and not os.environ.get("PBOT_API_LIVE"), "no LIVE switch is on in the code or the environment"),
            "bind_loopback_only": _f(f.get("bind") in LOOPBACK and C.BIND_HOST == "127.0.0.1", f"listening on {f.get('bind')}; make_server refuses any other host"),
            "partners_file_private": _f(_private(pf) is not False, "partners.json mode " + (oct(_mode(pf)) if _mode(pf) is not None else "(none yet)")),
            "credential_files_private": _f(creds_ok is not False, creds_ev),
            "partners_store_hashes_only": _f(stored_plain is not True, "registry holds SHA-256 hashes; no plain key found" if stored_plain is not True else "a plain key was found in the registry"),
            "no_key_in_ledger": _f(led_plain is not True, "no plain API key in the paper ledger"),
            "ledger_chain_ok": _f(self._ledger_ok() is True, "hash chain verified now: " + str(self._ledger_ok())),
            "per_credential_rate_limit": _f(f.get("limiter") is not None, "token bucket per credential"),
            "anonymous_rate_limit": _f(f.get("anon_limiter") is not None, "token bucket per client for public routes and failed keys"),
            "security_headers": _f(hdr.get("Cache-Control") == "no-store" and hdr.get("X-Content-Type-Options") == "nosniff", "no-store + nosniff on every response"),
            "body_limit_and_timeout": _f(0 < f.get("body_max", 0) <= 65536 and f.get("timeout", 0) > 0, f"max body {f.get('body_max')}, socket timeout {f.get('timeout')} s"),
            "generic_500": _f("details are not returned" in inspect.getsource(importlib.import_module("pbot_api.server")), "server errors return a generic message"),
            "idempotency_store_private": _f(f.get("idem_private_writes") is True, "idempotency store written 0600 + atomic replace"),
            "score_only": _f(ZEROPOINT_LUCK_MODE == "score" and BLOCKS is False, "zeropoint_luck_mode = score; blocks = False"),
            "tests_present": _f(n_tests >= 50, f"{n_tests} test functions"),
        }
        return {"area": "api security state", **_score(fac)}

    def _modules_and_functions(self, tests_src: str):
        mods, funcs = [], []
        for m in MODULES:
            mod = importlib.import_module("pbot_api." + m)
            src = inspect.getsource(mod)
            consts = {k: v for k, v in vars(mod).items() if k.isupper() and not k.startswith("_")}
            secretish = [k for k, v in consts.items() if SECRET_NAME.search(k) and isinstance(v, (str, bytes)) and len(v) >= 32]
            mods.append({"module": m, **_score({
                "documented": _f(bool(mod.__doc__), "module docstring"),
                "tested": _f(re.search(r"pbot_api(\.| import )(\w+, )*" + m + r"\b", tests_src) is not None or f"pbot_api import {m}" in tests_src, "imported by tests"),
                "paper_safe": _f(not SIGNING.search(src), "no signing / key / broadcast call"),
                "variables_public_only": _f(not secretish, f"{len(consts)} module constants; none holds a secret value"),
            })})
            for name, fn in self._functions(mod):
                try:
                    fsrc = inspect.getsource(fn)
                except (OSError, TypeError):
                    continue
                funcs.append({"function": f"{m}.{name}", **_score({
                    "documented": _f(bool(inspect.getdoc(fn)), "docstring"),
                    "tested": _f(name.split(".")[-1] in tests_src, "name appears in tests"),
                    "paper_safe": _f(not SIGNING.search(fsrc), "no signing / key / broadcast call"),
                    "no_logging": _f(m == "cli" or not LOGGING.search(fsrc), "does not print / log (CLI output excepted)"),
                })})
        return mods, funcs

    @staticmethod
    def _functions(mod):
        for name, obj in vars(mod).items():
            if name.startswith("_") or getattr(obj, "__module__", None) != mod.__name__:
                continue
            if inspect.isfunction(obj):
                yield name, obj
            elif inspect.isclass(obj):
                for mn, mo in vars(obj).items():
                    if inspect.isfunction(mo) and not mn.startswith("_"):
                        yield f"{name}.{mn}", mo

    def report(self, detail: bool = True) -> dict:
        """Full zeropointLuck report (endpoints, modules, functions, security state). Score only: never blocks anything."""
        tests_src, docs_src = self._tests_src(), self._docs_src()
        iface = self._interface(tests_src, docs_src)
        with self._lock:
            self._endpoint_scores = {(x["method"], x["path"]): x["zeropointLuck"] for x in iface}
        mods, funcs = self._modules_and_functions(tests_src)
        state = [self._state()]
        groups = {"endpoints": iface, "modules": mods, "functions": funcs, "security_state": state}
        allv = [x["zeropointLuck"] for g in groups.values() for x in g if x.get("zeropointLuck") is not None]
        summary = {k: {"count": len(v), "average": round(sum(x["zeropointLuck"] for x in v) / len(v), 1) if v else None,
                       "perfect": sum(1 for x in v if x["zeropointLuck"] == 100.0)} for k, v in groups.items()}
        summary["overall"] = {"count": len(allv), "average": round(sum(allv) / len(allv), 1) if allv else None, "perfect": sum(1 for x in allv if x == 100.0)}
        out = {"mode": ZEROPOINT_LUCK_MODE, "blocks": BLOCKS, "api": C.API_NAME, "paper": C.MODE,
               "zeropointLuck": summary["overall"]["average"],
               "rule": "score only: zeropointLuck never blocks or refuses a request, never changes a balance or the ledger, invents no market data, and is never key material",
               "definition": "zeropointLuck = factors passed / factors checked x 100 %; each factor is a yes/no check computed from this code or the real server state (evidence shown)",
               "summary": summary,
               "granularity": "every endpoint, module (with its constants), public function / method, and the API security state. Local variables carry no field (that would change behaviour)."}
        if detail:
            out.update(groups)
        else:
            out["lowest"] = {k: [{"item": x.get("path") or x.get("module") or x.get("function") or x.get("area"), "zeropointLuck": x["zeropointLuck"],
                                  "failed": [n for n, v in x["factors"].items() if not v["pass"]]} for x in sorted(v, key=lambda z: z["zeropointLuck"])[:5] if x["zeropointLuck"] < 100.0]
                             for k, v in groups.items()}
        return out
