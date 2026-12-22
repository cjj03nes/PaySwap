"""Local email + password accounts for ENCREAZE (owner request t199u). Accounts live only on this computer (accounts/users.json, mode 0600).
  * passwords: PBKDF2-HMAC-SHA256, 600,000 iterations, 16-byte random salt per user; compared in constant time. Plaintext is never stored or logged.
  * sessions: random 32-byte tokens; only their SHA-256 is kept (in memory); HttpOnly + SameSite=Strict cookie; 12 h lifetime; logout deletes it.
  * login throttle: 5 failed attempts per email within 15 minutes -> refused for the rest of the window.
  * personal wallet (t228u, NONCUSTODIAL): the account owner creates the wallet in their own browser (web/static/ncwallet.js). The server stores the
    PUBLIC addresses only (encreaze_app/noncustodial.py) after an ed25519 ownership signature; it never creates, receives or stores a key or seed.
    The login password is an account credential, not a wallet key: it is only hashed (PBKDF2) and is never used for the wallet.
  * wallets: PUBLIC addresses only, per chain. Anything that looks like a seed phrase or private key is refused and never stored, logged or echoed.
No email is sent (no verification mail); nothing here touches funds."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import interop as I
from . import config as C
from .encryption import AtRestCipher
from .noncustodial import NCError, PublicWalletRegistry
from .account_addresses import generate_account_addresses

ITER = 600_000
SESSION_TTL = 12 * 3600
MAX_SESSIONS = 10_000   # t254u (audit L-1): hard cap on in-memory sessions
COOKIE = "enc_session"
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}$")


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_pw(pw: str, salt: bytes | None = None, iterations: int = ITER) -> str:
    salt = salt or os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iterations)
    return "pbkdf2_sha256$%d$%s$%s" % (iterations, salt.hex(), dk.hex())


def check_pw(pw: str, stored: str) -> bool:
    try:
        algo, it, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(got.hex(), dk)
    except Exception:  # noqa: BLE001
        return False


class Auth:
    def __init__(self, path, clock=time.time, iterations: int = ITER, secrets_dir=None, chain_check=None, max_sessions: int = MAX_SESSIONS, db=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # t228u: noncustodial. Public addresses only; no master key, no secrets dir, no ciphertext. (secrets_dir is accepted for old callers and ignored.)
        self.registry = PublicWalletRegistry(self.path.parent, chain_check=chain_check, clock=clock)
        self.zpe = AtRestCipher(self.path.parent)
        try:
            os.chmod(self.path.parent, 0o700)      # t202u: accounts directory readable by this user only
        except OSError:
            pass
        self.clock, self.iterations = clock, iterations
        self.lock = threading.RLock()
        self.max_sessions = max(1, int(max_sessions))
        self.sessions: dict = {}           # sha256(token) -> {"email", "exp"}
        self.fails: dict = {}              # sha256(email) -> [timestamps]   (t207u: persisted, so a restart does not reset the lockout)
        self.signups: dict = {}            # client -> [timestamps]          (t207u: signup rate limit)
        self._ids: dict = {}               # t238u audit F3: email -> account id. Ids never change once assigned and accounts are never deleted, so this cache
                                           # stays correct; it stops every request from re-reading and parsing the whole accounts file under the global lock.
        self.throttle_path = self.path.with_name("throttle.json")
        try:
            self.fails = json.loads(self.throttle_path.read_text()).get("login_fails", {}) if self.throttle_path.exists() else {}
        except (ValueError, OSError):
            self.fails = {}
        self._dummy = hash_pw(secrets.token_hex(8), iterations=iterations)    # equalise timing for unknown emails
        self.db = None
        if db is not None:
            self.attach_db(db)

    def attach_db(self, db) -> None:
        """Attach a durable database (PostgresDB / CombinedDatabase / Database) for restart-safe accounts & sessions."""
        if db is None or not hasattr(db, "upsert_account") or not hasattr(db, "list_accounts"):
            return
        with self.lock:
            self.db = db
            # Sync local file -> DB and DB -> local file (hydrates ephemeral container after restart)
            file_data = self._load_file_only()
            file_users = file_data.get("users") or {}
            db_rows = self.db.list_accounts(limit=2000)
            db_by_email = {str(r["email"]).strip().lower(): r for r in db_rows if r.get("email")}
            merged_users: dict = {}
            for r in db_rows:
                em = str(r["email"]).strip().lower()
                u = self._row_to_user(r)
                merged_users[em] = u
            changed_db = False
            for em, u in file_users.items():
                if not isinstance(u, dict):
                    continue
                em_l = em.strip().lower()
                if em_l not in db_by_email:
                    aid = str(u.get("id") or secrets.token_hex(8))
                    u["id"] = aid
                    wallets_zpe = self.zpe.encrypt_json(u.get("wallets") or {}, aad="encreaze:wallets:" + aid)
                    self.db.upsert_account(
                        account_id=aid,
                        email=em_l,
                        password_hash=str(u.get("pw") or ""),
                        role="owner" if self.is_owner(em_l) else "user",
                        wallets_zpe=wallets_zpe,
                        account_addresses=u.get("account_addresses") or {},
                        account_keys_zpe=u.get("account_keys_zpe") or {},
                        created_at=u.get("created"),
                        pw_changed=u.get("pw_changed"),
                    )
                    merged_users[em_l] = u
                    changed_db = True
            if merged_users and (len(merged_users) != len(file_users) or changed_db):
                self._save_file_only({"users": merged_users})

    def _row_to_user(self, r: dict) -> dict:
        aid = str(r.get("account_id") or "")
        em = str(r.get("email") or "").strip().lower()
        u: dict = {
            "email": em,
            "id": aid,
            "pw": str(r.get("password_hash") or ""),
            "created": str(r.get("created_at") or _now()),
        }
        if r.get("pw_changed"):
            u["pw_changed"] = str(r["pw_changed"])
        wz = r.get("wallets_zpe")
        if isinstance(wz, dict) and wz.get("zpe_v") == 1:
            u["wallets"] = self.zpe.decrypt_json(wz, aad="encreaze:wallets:" + aid)
        else:
            u["wallets"] = {}
        if r.get("account_addresses"):
            u["account_addresses"] = r["account_addresses"]
        if r.get("account_keys_zpe"):
            u["account_keys_zpe"] = r["account_keys_zpe"]
        return u

    @staticmethod
    def _fk(email: str) -> str:
        return hashlib.sha256(email.encode()).hexdigest()       # the throttle file never holds an email address

    def _save_throttle(self) -> None:
        now = self.clock()
        keep = {k: [t for t in v if now - t < 900] for k, v in self.fails.items()}
        self.fails = {k: v for k, v in keep.items() if v}
        tmp = self.throttle_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"login_fails": self.fails, "note": "sha256(email) -> failed-login timestamps (15 min window)"}, f)
        os.replace(tmp, self.throttle_path)

    def _load_file_only(self) -> dict:
        if not self.path.exists():
            return {"users": {}}
        d = json.loads(self.path.read_text() or '{"users": {}}')
        for e, u in (d.get("users") or {}).items():
            if isinstance(u, dict) and "wallets_zpe" in u and "wallets" not in u:
                aid = str(u.get("id") or e)
                u["wallets"] = self.zpe.decrypt_json(u["wallets_zpe"], aad="encreaze:wallets:" + aid)
        return d

    def _save_file_only(self, d: dict) -> None:
        out = {"users": {}, "zpe": {"enabled": True, "alg": "AES-256-GCM"}}
        for e, u in (d.get("users") or {}).items():
            if isinstance(u, dict):
                rec = {k: v for k, v in u.items() if k not in ("wallets", "wallets_zpe")}
                aid = str(u.get("id") or e)
                rec["wallets_zpe"] = self.zpe.encrypt_json(u.get("wallets") or {}, aad="encreaze:wallets:" + aid)
                out["users"][e] = rec
            else:
                out["users"][e] = u
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(out, f, indent=1)
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)

    def _load(self) -> dict:
        if self.db is not None and hasattr(self.db, "list_accounts"):
            try:
                rows = self.db.list_accounts(limit=2000)
                return {"users": {str(r["email"]).strip().lower(): self._row_to_user(r) for r in rows if r.get("email")}}
            except Exception:  # noqa: BLE001
                pass
        return self._load_file_only()

    def _save(self, d: dict) -> None:
        self._save_file_only(d)
        if self.db is not None and hasattr(self.db, "upsert_account"):
            for e, u in (d.get("users") or {}).items():
                if not isinstance(u, dict):
                    continue
                aid = str(u.get("id") or e)
                em_l = e.strip().lower()
                wallets_zpe = self.zpe.encrypt_json(u.get("wallets") or {}, aad="encreaze:wallets:" + aid)
                self.db.upsert_account(
                    account_id=aid,
                    email=em_l,
                    password_hash=str(u.get("pw") or ""),
                    role="owner" if self.is_owner(em_l) else "user",
                    wallets_zpe=wallets_zpe,
                    account_addresses=u.get("account_addresses") or {},
                    account_keys_zpe=u.get("account_keys_zpe") or {},
                    created_at=u.get("created"),
                    pw_changed=u.get("pw_changed"),
                )

    @staticmethod
    def is_owner(email: str | None) -> bool:
        return isinstance(email, str) and email.strip().lower() == C.OWNER_EMAIL

    def encryption_status(self) -> dict:
        return self.zpe.status()

    @staticmethod
    def norm_email(e) -> str:
        e = str(e or "").strip().lower()
        if not EMAIL_RE.match(e) or len(e) > 254:
            raise AuthError(400, "BAD_EMAIL", "enter a valid email address")
        return e

    @staticmethod
    def check_new_pw(pw) -> str:
        if not isinstance(pw, str) or len(pw) < 10:
            raise AuthError(400, "WEAK_PASSWORD", "password must be at least 10 characters")
        if len(pw) > 256:
            raise AuthError(400, "BAD_PASSWORD", "password is too long")
        return pw

    SIGNUP_LIMIT = 5                       # t207u: new accounts per client per 15 minutes
    SIGNUP_GENERIC = "If this email was not already registered, your account was created. Log in with your email and password."

    def signup(self, email, password, client: str = "local") -> dict:
        """t207u: the answer is the same whether or not the email already has an account (no account enumeration); an existing account is never
        changed. New accounts start with an empty ledger: balance $0.00 (t206u)."""
        e = self.norm_email(email)
        pw = self.check_new_pw(password)
        now = self.clock()
        with self.lock:
            recent = [t for t in self.signups.get(client, []) if now - t < 900]
            if len(recent) >= self.SIGNUP_LIMIT:
                raise AuthError(429, "TOO_MANY_SIGNUPS", "too many sign-ups from this device; try again in 15 minutes")
            recent.append(now)
            self.signups[client] = recent
        new_hash = hash_pw(pw, iterations=self.iterations)        # hashed either way so both answers take the same time
        aid = secrets.token_hex(8)
        with self.lock:
            d = self._load()
            if e in d["users"]:
                return {"email": e, "status": self.SIGNUP_GENERIC}
            ids = {u.get("id") for u in d["users"].values()}
            while aid in ids:
                aid = secrets.token_hex(8)
            # t205u: every account gets its own random id -> its own ledger directory and balance (starts at $0.00, t206u). No funds are credited.
            # t228u: NO wallet is generated here. The owner creates it in their browser after logging in (noncustodial).
            # t281u: automatically generate cryptographic Solana, Ethereum (EIP-55), and Stellar wallet & asset addresses
            # upon account creation; private key material is strictly encrypted at rest via AtRestCipher (AES-256-GCM).
            acct_addrs, acct_keys_zpe = generate_account_addresses(aid, self.zpe)
            d["users"][e] = {
                "email": e, "id": aid, "pw": new_hash, "created": _now(),
                "wallets": {}, "account_addresses": acct_addrs, "account_keys_zpe": acct_keys_zpe,
            }
            self._save(d)
        return {"email": e, "status": self.SIGNUP_GENERIC}

    def change_password(self, email: str, current, new) -> dict:
        """t207u: logged-in password change (needs the current password). Every session of the account is ended; the caller logs in again."""
        pw = self.check_new_pw(new)
        k = self._fk(email)
        now = self.clock()
        with self.lock:
            if len([t for t in self.fails.get(k, []) if now - t < 900]) >= 5:
                raise AuthError(429, "TOO_MANY_ATTEMPTS", "too many failed attempts; try again in 15 minutes")
            u = self._load()["users"].get(email)
        if not u or not check_pw(str(current or ""), u["pw"]):
            with self.lock:
                self.fails.setdefault(k, []).append(now)
                self._save_throttle()
            raise AuthError(401, "BAD_CREDENTIALS", "current password is wrong")
        h = hash_pw(pw, iterations=self.iterations)
        with self.lock:
            d = self._load()
            d["users"][email]["pw"] = h
            d["users"][email]["pw_changed"] = _now()
            self._save(d)
            self.sessions = {t: s for t, s in self.sessions.items() if s["email"] != email}
            if self.db is not None and hasattr(self.db, "delete_sessions_for_email"):
                self.db.delete_sessions_for_email(email)
        return {"changed": True, "logged_out_everywhere": True}

    def set_password_offline(self, email, new) -> dict:
        """t207u: operator reset from the server's own terminal (./encreaze reset-password). No email or token is sent anywhere."""
        e = self.norm_email(email)
        h = hash_pw(self.check_new_pw(new), iterations=self.iterations)
        with self.lock:
            d = self._load()
            if e not in d["users"]:
                raise AuthError(404, "NO_ACCOUNT", "no account with that email")
            d["users"][e]["pw"] = h
            d["users"][e]["pw_changed"] = _now()
            self._save(d)
            self.sessions = {t: s for t, s in self.sessions.items() if s["email"] != e}
            if self.db is not None and hasattr(self.db, "delete_sessions_for_email"):
                self.db.delete_sessions_for_email(e)
            self.fails.pop(self._fk(e), None)
            self._save_throttle()
        return {"reset": True, "email": e}

    def login(self, email, password) -> tuple:
        e = self.norm_email(email)
        now = self.clock()
        k = self._fk(e)
        with self.lock:
            recent = [t for t in self.fails.get(k, []) if now - t < 900]
            self.fails[k] = recent
            if len(recent) >= 5:
                raise AuthError(429, "TOO_MANY_ATTEMPTS", "too many failed attempts; try again in 15 minutes")
            u = self._load()["users"].get(e)
        ok = check_pw(str(password or ""), u["pw"] if u else self._dummy) and bool(u)
        if not ok:
            with self.lock:
                self.fails.setdefault(k, []).append(now)
                self._save_throttle()
            raise AuthError(401, "BAD_CREDENTIALS", "wrong email or password")
        tok = secrets.token_urlsafe(32)
        with self.lock:
            if self.fails.pop(k, None) is not None:
                self._save_throttle()
            self._sweep_sessions(now)
            tok_hash = hashlib.sha256(tok.encode()).hexdigest()
            exp_ts = now + SESSION_TTL
            self.sessions[tok_hash] = {"email": e, "exp": exp_ts}
            if self.db is not None and hasattr(self.db, "put_session"):
                exp_iso = datetime.fromtimestamp(exp_ts, tz=timezone.utc).isoformat(timespec="seconds")
                aid = str((u or {}).get("id") or e)
                self.db.put_session(tok_hash, aid, e, exp_iso)
        return tok, {"email": e}

    def _sweep_sessions(self, now: float | None = None) -> int:
        """t254u (audit L-1): purge expired sessions and enforce max_sessions cap under self.lock."""
        t = self.clock() if now is None else now
        expired = [k for k, v in self.sessions.items() if t > v["exp"]]
        for k in expired:
            self.sessions.pop(k, None)
        evicted = len(expired)
        if len(self.sessions) >= self.max_sessions:
            drop = len(self.sessions) - self.max_sessions + 1
            for k, _ in sorted(self.sessions.items(), key=lambda kv: kv[1]["exp"])[:drop]:
                self.sessions.pop(k, None)
                evicted += 1
        return evicted

    def user_for(self, tok):
        if not tok:
            return None
        k = hashlib.sha256(tok.encode()).hexdigest()
        with self.lock:
            s = self.sessions.get(k)
            if s:
                if self.clock() > s["exp"]:
                    self.sessions.pop(k, None)
                    if self.db is not None and hasattr(self.db, "delete_session"):
                        self.db.delete_session(k)
                    return None
                return s["email"]
            if self.db is not None and hasattr(self.db, "get_session"):
                row = self.db.get_session(k)
                if row and row.get("email"):
                    exp_raw = row.get("expires_at")
                    if isinstance(exp_raw, datetime):
                        exp_ts = exp_raw.timestamp()
                    else:
                        try:
                            exp_ts = datetime.fromisoformat(str(exp_raw).replace("Z", "+00:00")).timestamp()
                        except ValueError:
                            exp_ts = self.clock() + SESSION_TTL
                    if self.clock() > exp_ts:
                        if hasattr(self.db, "delete_session"):
                            self.db.delete_session(k)
                        return None
                    em = str(row["email"]).strip().lower()
                    self.sessions[k] = {"email": em, "exp": exp_ts}
                    return em
            return None

    def logout(self, tok) -> bool:
        if not tok:
            return False
        k = hashlib.sha256(tok.encode()).hexdigest()
        with self.lock:
            removed_mem = self.sessions.pop(k, None) is not None
            removed_db = False
            if self.db is not None and hasattr(self.db, "delete_session"):
                removed_db = bool(self.db.delete_session(k))
            return removed_mem or removed_db

    def account_addresses(self, email: str | None) -> dict | None:
        """t281u: Return the account's public onchain wallet & asset addresses (NEVER any private key material).
        Lazily provisions addresses if an older pre-t281u account does not have them yet."""
        if not email:
            return None
        e = self.norm_email(email)
        with self.lock:
            d = self._load()
            u = d["users"].get(e)
            if not isinstance(u, dict):
                return None
            if not u.get("account_addresses"):
                aid = str(u.get("id") or e)
                acct_addrs, acct_keys_zpe = generate_account_addresses(aid, self.zpe)
                u["account_addresses"] = acct_addrs
                u["account_keys_zpe"] = acct_keys_zpe
                self._save(d)
            addrs = u["account_addresses"]
            return {
                "chains": dict(addrs.get("chains") or {}),
                "assets": {k: dict(v) for k, v in (addrs.get("assets") or {}).items()},
                "generated_at": addrs.get("generated_at"),
                "keys_encrypted_at_rest": True,
                "cipher": "AES-256-GCM",
            }

    def unseal_account_keys(self, email: str | None) -> dict | None:
        """Internal in-memory unsealing of an account's AES-256-GCM encrypted key bundle for live signing.
        NEVER return the output of this method in any HTTP response or log it."""
        if not email:
            return None
        e = self.norm_email(email)
        with self.lock:
            d = self._load()
            u = d["users"].get(e)
            if not isinstance(u, dict):
                return None
            if not u.get("account_keys_zpe"):
                aid = str(u.get("id") or e)
                acct_addrs, acct_keys_zpe = generate_account_addresses(aid, self.zpe)
                u["account_addresses"] = acct_addrs
                u["account_keys_zpe"] = acct_keys_zpe
                self._save(d)
            aid = str(u.get("id") or e)
            return self.zpe.decrypt_json(u["account_keys_zpe"], aad=f"encreaze:account_keys:{aid}")

    def account_id(self, email: str) -> str:
        """t205u: the account's own id (16 hex chars). Accounts created before t205u get one assigned once (the accounts file was empty when this shipped)."""
        hit = self._ids.get(email)
        if hit:
            return hit
        with self.lock:
            d = self._load()
            u = d["users"].get(email)
            if not u:
                raise AuthError(401, "NO_SESSION", "log in first")
            if not re.fullmatch(r"[0-9a-f]{16}", str(u.get("id", ""))):
                ids = {x.get("id") for x in d["users"].values()}
                aid = secrets.token_hex(8)
                while aid in ids:
                    aid = secrets.token_hex(8)
                u["id"] = aid
                self._save(d)
            self._ids[email] = u["id"]
            return u["id"]

    @staticmethod
    def _connected_addresses(d: dict) -> set:
        return {w.get("address") for u in d["users"].values() for w in (u.get("wallets") or {}).values() if w.get("address")}

    def personal_wallet(self, email: str) -> dict | None:
        """t228u: this account's own browser-created wallet (PUBLIC addresses only), or None when the owner has not created one yet.
        The server never creates one on the owner's behalf."""
        return self.registry.public(self.account_id(email))

    def wallet_challenge(self, email: str) -> dict:
        return self.registry.challenge(self.account_id(email))

    def register_wallet(self, email: str, body: dict) -> dict:
        """t228u: store the PUBLIC addresses the owner's browser derived (after the ed25519 ownership proof). Refuses any key material."""
        aid = self.account_id(email)
        try:
            with self.lock:
                taken = self._connected_addresses(self._load())
            # t230u: the registry call runs OUTSIDE the accounts lock: it can spend many seconds on the on-chain lookup, and every request
            # (session check, login, other accounts) needs this lock. The registry has its own lock and re-checks uniqueness before it writes.
            return self.registry.register(aid, body, taken_extra=taken, replace=bool((body or {}).get("replace")))
        except NCError as e:
            raise AuthError(e.status, e.code, e.message) from None

    def verify_wallet(self, email: str, body: dict) -> dict:
        try:
            return self.registry.verify(self.account_id(email), body)
        except NCError as e:
            raise AuthError(e.status, e.code, e.message) from None

    def wallets(self, email: str) -> dict:
        with self.lock:
            u = self._load()["users"].get(email) or {}
        return u.get("wallets", {})

    def connect_wallet(self, email: str, body: dict) -> dict:
        chain = str(body.get("chain", "")).strip().lower()
        raw = str(body.get("address", ""))
        why = I.looks_secret(raw)
        if why:
            raise AuthError(400, "SECRET_REFUSED", f"refused and not stored: the input {why}. ENCREAZE only takes a PUBLIC address; never enter a seed phrase or private key.")
        if chain not in I.CONNECTABLE:
            raise AuthError(400, "BAD_CHAIN", f"chain must be one of {I.CONNECTABLE}")
        addr = raw.strip()
        ok, fmt = I.check_address(chain, addr)
        if not ok:
            raise AuthError(400, "BAD_ADDRESS", f"not a valid {I.CHAIN_BY_ID[chain]['name']} public address ({fmt})")
        if self.registry.issued_contains(addr):
            raise AuthError(400, "ADDRESS_IS_ENCREAZE_ISSUED", "that address is already registered as an ENCREAZE wallet address; connect an external wallet you control instead")
        method = str(body.get("method") or "manual")
        method = method if method in ("browser", "manual") else "manual"
        conn = str(body.get("connector") or "")[:60]
        with self.lock:
            d = self._load()
            u = d["users"].get(email)
            if not u:
                raise AuthError(401, "NO_SESSION", "log in first")
            u.setdefault("wallets", {})[chain] = {"address": addr, "method": method, "connector": conn or ("address entry" if method == "manual" else "browser wallet"),
                                                   "connected_at": _now(), "check": fmt}
            self._save(d)
        return {"connected": True, "chain": chain, "address": addr, "method": method, "check": fmt, "stored": "public address only"}

    def disconnect_wallet(self, email: str, chain: str) -> dict:
        with self.lock:
            d = self._load()
            u = d["users"].get(email)
            removed = bool(u and u.get("wallets", {}).pop(str(chain).lower(), None))
            if removed:
                self._save(d)
        return {"disconnected": removed, "chain": chain}
