"""Local HTTP server (stdlib) for the PAPER Prediction Market Optimizer API. Binds ONLY to 127.0.0.1 (anything else is refused): no public exposure.
Auth: X-API-Key (local paper credential). Optional Idempotency-Key on POST. Per-credential token-bucket rate limit. Keys are never logged or echoed."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import config as C
from . import partners as P
from .service import ApiError, Service
from .zeropoint import ZeroPoint

MAX_BODY = 64 * 1024
IDEM_MAX = 5000               # t219u: the idempotency store keeps the newest N keys (it used to grow without limit)
IDEM_KEY_MAX = 128
SECURITY_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",   # t219u: sent on every response (ENCREAZE already did)
                    # t227u launch candidate: a JSON-only API: nothing may frame it, run scripts from it or leak a referrer
                    "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
                    "Cross-Origin-Resource-Policy": "same-origin"}
MAX_CONNECTIONS = 64          # t227u: requests in progress at once; beyond that an immediate 503 (no worker thread)
LISTEN_BACKLOG = 64
REQUEST_TIMEOUT = 30          # t218u: seconds; a stalled client (Content-Length longer than the body) cannot hold a worker thread forever


class RateLimiter:
    def __init__(self, per_min=120, burst=30, now=time.monotonic):
        self.rate, self.burst, self.now, self.b, self.lock = per_min / 60.0, burst, now, {}, threading.Lock()

    def check(self, k: str) -> bool:
        """Token-bucket check for one key; True consumes a token, False means rate limited."""
        with self.lock:
            t = self.now()
            tok, last = self.b.get(k, (float(self.burst), t))
            tok = min(float(self.burst), tok + (t - last) * self.rate)
            if tok < 1.0:
                self.b[k] = (tok, t)
                return False
            self.b[k] = (tok - 1.0, t)
            return True


def write_private(path, text: str):
    """t219u: write a file as 0600 from the first byte and replace it atomically (the idempotency store holds response bodies; it used to be rewritten in place with the umask mode)."""
    path = str(path)
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    os.chmod(path, 0o600)


def routes(s: Service, zpl=None):
    """(method, path, scope or None, handler, "body"|"query"). zpl: callable(detail) -> zeropointLuck report (None only when listing routes)."""
    return [
        ("GET", "/health", None, lambda p, **k: s.health(), "query"),
        ("GET", "/v1/endpoints", None, lambda p, **k: {"endpoints": [{"method": m, "path": pa, "scope": sc or "none"} for m, pa, sc, _, _ in routes(s)]}, "query"),
        ("GET", "/v1/partner", "any", s.whoami, "query"),
        ("GET", "/v1/status", "any", s.status, "query"),
        ("GET", "/v1/zeropoint-luck", "any", lambda p, detail=None, **k: zpl(detail) if zpl else {"error": "not available"}, "query"),   # t219u: SCORE ONLY, never blocks
        # area 1: token
        ("GET", "/v1/token", "token", s.token_info, "query"),
        ("POST", "/v1/token/buy", "token", s.token_buy, "body"),
        ("POST", "/v1/token/sell", "token", s.token_sell, "body"),
        ("POST", "/v1/token/swap", "token", s.token_swap, "body"),
        ("GET", "/v1/token/holder", "token", lambda p, holder=None, **k: s.token_holder(p, holder), "query"),
        # area 2: optimizer
        ("POST", "/v1/optimizer/deposit", "optimizer", s.opt_deposit, "body"),
        ("POST", "/v1/optimizer/use", "optimizer", s.opt_use, "body"),
        ("GET", "/v1/optimizer/status", "optimizer", lambda p, holder=None, **k: s.opt_status(p, holder), "query"),
        ("POST", "/v1/optimizer/allocate-winnings", "optimizer", s.opt_allocate, "body"),
        # area 3: principal protection
        ("GET", "/v1/protection/backings", "protection", s.prot_backings, "query"),
        ("POST", "/v1/protection/enable", "protection", s.prot_enable, "body"),
        ("GET", "/v1/protection/status", "protection", lambda p, holder=None, **k: s.prot_status(p, holder), "query"),
        ("POST", "/v1/protection/use-funds", "protection", s.prot_use_funds, "body"),
        ("POST", "/v1/protection/exit", "protection", s.prot_exit, "body"),
        ("POST", "/v1/protection/protect-backing", "protection", s.prot_protect_backing, "body"),
        ("POST", "/v1/protection/interest", "protection", s.prot_interest, "body"),
        # reserves
        ("GET", "/v1/reserves", "protection", s.reserves, "query"),
        ("POST", "/v1/reserves/interest", "protection", s.reserves_interest, "body"),
        ("POST", "/v1/reserves/swap-liquidity", "protection", s.reserves_swap_liquidity, "body"),
    ]


def make_server(service: Service, port: int = 8790, host: str = C.BIND_HOST, partners_file=None, limiter: RateLimiter | None = None, idem_file=None):
    """Build the loopback-only HTTP server (refuses any other host) with auth, scopes, rate limits, idempotency and zeropointLuck (score only)."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"refusing to bind {host!r}: this paper API listens on loopback only (no public server)")
    facts = {"service": service, "body_max": MAX_BODY, "timeout": REQUEST_TIMEOUT, "headers": dict(SECURITY_HEADERS), "partners_file": partners_file, "idem_private_writes": True,
             "ledger_ok": lambda: service.t.ledger.verify_chain(), "ledger_path": getattr(service.t.ledger, "path", None)}
    zp = ZeroPoint(facts)
    table = {(m, pa): (sc, fn, kind) for m, pa, sc, fn, kind in routes(service, lambda detail: zp.report(detail != "summary"))}
    lim = limiter or RateLimiter()
    anon = RateLimiter(per_min=240, burst=60)     # t219u: public routes (per client address); credentials keep their own bucket
    authfail = RateLimiter(per_min=60, burst=20)  # t219u: failed keys (per client address)
    idem_path = idem_file or C.IDEM_FILE
    idem_lock = threading.Lock()
    inflight: set = set()                         # t219u: Idempotency-Keys currently executing (a concurrent duplicate used to run twice)
    facts.update({"routes": [(m, pa, sc, fn) for (m, pa), (sc, fn, _k) in table.items()], "limiter": lim, "anon_limiter": anon, "idem_path": str(idem_path)})

    def idem_load():
        try:
            return json.loads(open(idem_path).read())
        except Exception:  # noqa: BLE001
            return {}

    class H(BaseHTTPRequestHandler):
        server_version = "pbot-api-paper/1"
        timeout = REQUEST_TIMEOUT     # t218u: socket timeout on every request

        def log_message(self, *a):          # never log headers/keys; no access log
            pass

        _zk = None

        def _send(self, status: int, obj: dict):
            b = json.dumps(obj, indent=2, sort_keys=True, default=str).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(b)))
            self.send_header("x-pbot-mode", "PAPER")
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            sc = zp.endpoint_score(*self._zk) if self._zk else None      # t219u: the endpoint's zeropointLuck, score only (never changes or blocks the response)
            if sc is not None:
                self.send_header("X-Zeropoint-Luck", str(sc))
                self.send_header("X-Zeropoint-Luck-Mode", "score")
            self.end_headers()
            self.wfile.write(b)

        def _err(self, e: ApiError):
            self._send(e.status, {"error": {"code": e.code, "message": e.message, **e.extra}, "mode": C.MODE})

        def _handle(self, method: str):
            try:
                u = urlparse(self.path)
                ent = table.get((method, u.path))
                self._zk = (method, u.path) if ent else None
                if not ent:
                    raise ApiError(404, "NOT_FOUND", f"no route {method} {u.path}")
                scope, fn, kind = ent
                partner = {"id": "anon", "name": "anon", "scopes": []}
                ip = self.client_address[0]
                if scope is None and not anon.check("pub:" + ip):
                    raise ApiError(429, "RATE_LIMITED", "rate limit exceeded; retry later")
                if scope is not None:
                    partner = P.authenticate(self.headers.get("X-API-Key"), partners_file)
                    if not partner:
                        if not authfail.check(ip):
                            raise ApiError(429, "RATE_LIMITED", "too many failed attempts; retry later")
                        raise ApiError(401, "UNAUTHORIZED", "missing or invalid X-API-Key")
                    if scope != "any" and scope not in partner["scopes"]:
                        raise ApiError(403, "FORBIDDEN_SCOPE", f"this credential has no '{scope}' scope")
                    if not lim.check(partner["id"]):
                        raise ApiError(429, "RATE_LIMITED", "rate limit exceeded; retry later")
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                body = {}
                if kind == "body":
                    try:
                        n = int(self.headers.get("content-length") or 0)
                    except ValueError:
                        n = -1
                    if n < 0:                 # t218u: read(-1) would wait for the client to close the connection
                        raise ApiError(400, "BAD_LENGTH", "invalid Content-Length")
                    if n > MAX_BODY:
                        raise ApiError(413, "TOO_LARGE", "body too large")
                    try:
                        body = json.loads(self.rfile.read(n) or b"{}")
                    except (ValueError, RecursionError):
                        raise ApiError(400, "BAD_REQUEST", "body must be JSON") from None
                    except (TimeoutError, OSError):
                        self.close_connection = True
                        return
                    if not isinstance(body, dict):
                        raise ApiError(400, "BAD_REQUEST", "body must be a JSON object")
                ikey = self.headers.get("Idempotency-Key") if method == "POST" else None
                full = None
                if ikey:
                    if len(ikey) > IDEM_KEY_MAX or not ikey.isprintable():
                        raise ApiError(400, "BAD_REQUEST", f"Idempotency-Key must be printable text, at most {IDEM_KEY_MAX} characters")
                    full = f"{partner['id']}:{self.path}:{ikey}"
                    bh = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
                    with idem_lock:
                        d = idem_load()
                        if full in d:
                            if d[full]["body_hash"] != bh:
                                raise ApiError(409, "IDEMPOTENCY_CONFLICT", "this Idempotency-Key was used with a different body")
                            self._send(d[full]["status"], {**d[full]["response"], "idempotent_replay": True})
                            return
                        if full in inflight:
                            raise ApiError(409, "IDEMPOTENCY_IN_PROGRESS", "a request with this Idempotency-Key is still running; retry shortly")
                        inflight.add(full)
                try:
                    res = fn(partner, body=body) if kind == "body" else fn(partner, **q)
                    status = int(res.pop("http_status_hint", 200)) if isinstance(res, dict) else 200
                    if full:
                        with idem_lock:
                            d = idem_load()
                            d[full] = {"body_hash": bh, "status": status, "response": res}
                            while len(d) > IDEM_MAX:
                                d.pop(next(iter(d)))
                            try:
                                write_private(idem_path, json.dumps(d))
                            except OSError:
                                pass            # the action is already recorded: still answer it (only replay protection for this key is lost)
                finally:
                    if full:
                        with idem_lock:
                            inflight.discard(full)
                self._send(status, res)
            except ApiError as e:
                self._err(e)
            except Exception as e:  # noqa: BLE001
                # t218u: no exception text in the response (it can carry local paths or internals)
                try:
                    self._send(500, {"error": {"code": "INTERNAL", "message": "internal error (details are not returned)"}, "mode": C.MODE})
                except OSError:
                    pass

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def _no_method(self):       # t219u: other methods got the stdlib's HTML 501 page without any of our headers
            self._zk = None
            self._err(ApiError(405, "METHOD", "GET and POST only"))

        do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _no_method

    facts["log_silent"] = H.log_message is not BaseHTTPRequestHandler.log_message and H.log_message(H) is None
    class S(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = LISTEN_BACKLOG
        _slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

        def process_request(self, request, client_address):
            if not self._slots.acquire(blocking=False):
                try:
                    b = json.dumps({"error": {"code": "BUSY", "message": "server busy; retry in a few seconds"}, "mode": C.MODE}).encode()
                    head = "HTTP/1.0 503 Service Unavailable\r\ncontent-type: application/json\r\ncontent-length: %d\r\nRetry-After: 5\r\nConnection: close\r\n" % len(b)
                    head += "".join(f"{k}: {v}\r\n" for k, v in SECURITY_HEADERS.items())
                    request.settimeout(2)
                    request.sendall(head.encode() + b"\r\n" + b)
                except OSError:
                    pass
                finally:
                    self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except Exception:
                self._slots.release()
                raise

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                self._slots.release()

        def handle_error(self, request, client_address):
            # t227u: never print a traceback (request-derived values) into the server log; one line, exception type only
            import sys
            sys.stderr.write("pbot-api: request error (%s)\n" % (sys.exc_info()[0].__name__ if sys.exc_info()[0] else "unknown"))

    srv = S((host if host != "localhost" else "127.0.0.1", port), H)
    facts["max_connections"] = MAX_CONNECTIONS
    facts["bind"] = srv.server_address[0]
    return srv
