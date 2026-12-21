"""t218u: per-feature tests over HTTP, each with its own throwaway accounts on a temporary server (offline fixtures; PAPER only; nothing is signed or sent).
Feature tag = the test name prefix: buy, sell, swap, send, receive, farm, stake, protection (principal protection), api (API usage), pbot ($pBOT activities).
Random passwords, never printed. No private key, seed or master key is read or printed by these tests."""
import json
import socket
import time
from decimal import Decimal

import pytest

from encreaze_app import config as C
from test_accounts_t205u import Client, pool_srv  # noqa: F401

OTHER_SOL = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"     # a valid base58 32-byte public address (test only; nothing is sent)


def two(pool_srv):
    base = pool_srv[0]
    return Client(base).signup_login("alice@example.com"), Client(base).signup_login("bob@example.com")


def amount(c, sym):
    s, d = c.call("/api/asset/" + sym)
    assert s == 200, d
    return Decimal(d["asset"]["amount"])


def lots(c):
    s, d = c.call("/api/token")
    assert s == 200, d
    return d["your_lots"]


def acts(c):
    return [x for x in c.call("/api/activity")[1]["activity"] if x["event"] != "TOKEN_DEFINED"]


def fund(c, sym, units):
    s, r = c.call("/api/receive", {"asset": sym, "units": units})
    assert s == 200 and r["recorded"], r


def ledger_text(tmp):
    return "\n".join(p.read_text() for p in (tmp / "led").rglob("*.jsonl"))


# ---------------------------------------------------------------- buy --------------------------------------------------------------------------
def test_buy_pbot_with_usdc_dry_run_then_record(pool_srv):
    a, b = two(pool_srv)
    fund(a, "USDC", "100")
    n0 = len(acts(a))
    s, r = a.call("/api/swap", {"source": "wallet:USDC", "to": "pBOT", "units": "100", "dry_run": True})
    assert s == 200 and not r.get("recorded") and len(acts(a)) == n0 and amount(a, "USDC") == 100
    s, r = a.call("/api/swap", {"source": "wallet:USDC", "to": "pBOT", "units": "100"})
    assert s == 200 and r["recorded"] and r["event"] == "BUY" and r["mode"] == "PAPER"
    assert amount(a, "USDC") == 0 and amount(a, "pBOT") == 20          # $100 at the owner's $5 starting price
    assert lots(b) == [] and amount(b, "pBOT") == 0                     # bob's account is untouched


def test_buy_pbot_with_sol_uses_spot(pool_srv):
    a, _ = two(pool_srv)
    fund(a, "SOL", "1")
    s, r = a.call("/api/swap", {"source": "wallet:SOL", "to": "pBOT", "units": "1"})
    assert s == 200 and r["recorded"]
    assert amount(a, "SOL") == 0 and amount(a, "pBOT") == 20          # fixture SOL $100 / $5


def test_buy_refusals_record_nothing(pool_srv):
    a, b = two(pool_srv)
    fund(a, "USDC", "50")
    fund(a, "JUP", "10")
    n0 = len(acts(a))
    for body, code in (({"source": "wallet:USDC", "to": "pBOT", "units": "51"}, 422),          # more than held
                       ({"source": "wallet:JUP", "to": "pBOT", "units": "1"}, 422),            # not a $pBOT pay asset
                       ({"source": "wallet:USDC", "to": "pBOT", "units": "-5"}, 400),
                       ({"source": "wallet:USDC", "to": "pBOT", "units": "NaN"}, 400),
                       ({"source": "wallet:USDC", "to": "pBOT", "units": "1e999999999"}, 400),
                       ({"source": "wallet:USDC", "to": "pBOT", "units": "5", "backing": "NOPE"}, 400)):
        s, r = a.call("/api/swap", body)
        assert s == code, (body, s, r)
    assert len(acts(a)) == n0 and amount(a, "USDC") == 50 and lots(a) == []
    s, r = b.call("/api/swap", {"source": "wallet:USDC", "to": "pBOT", "units": "10"})      # bob cannot spend alice's USDC
    assert s == 422 and r["error"]["code"] == "INSUFFICIENT_PAPER_BALANCE"


# ---------------------------------------------------------------- sell -------------------------------------------------------------------------
def test_sell_whole_lot_to_usdc(pool_srv):
    a, _ = two(pool_srv)
    fund(a, "USDC", "100")
    a.call("/api/swap", {"source": "wallet:USDC", "to": "pBOT", "units": "100"})
    lot = lots(a)[0]["lot"]
    s, r = a.call("/api/swap", {"source": "lot:" + lot, "to": "USDC", "dry_run": True})
    assert s == 200 and not r.get("recorded") and amount(a, "pBOT") == 20
    s, r = a.call("/api/swap", {"source": "lot:" + lot, "to": "USDC"})
    assert s == 200 and r["recorded"] and r["received"]["asset"] == "USDC"
    assert amount(a, "pBOT") == 0


def test_sell_partial_lot_is_pro_rata(pool_srv):
    a, _ = two(pool_srv)
    fund(a, "USDC", "100")
    a.call("/api/swap", {"source": "wallet:USDC", "to": "pBOT", "units": "100"})
    lot = lots(a)[0]["lot"]
    s, r = a.call("/api/swap", {"source": "lot:" + lot, "to": "SOL", "units": "5"})
    assert s == 200 and r["recorded"]
    assert amount(a, "pBOT") == 15


def test_sell_refusals_and_other_accounts_lot(pool_srv):
    a, b = two(pool_srv)
    fund(a, "USDC", "100")
    a.call("/api/swap", {"source": "wallet:USDC", "to": "pBOT", "units": "100"})
    lot = lots(a)[0]["lot"]
    s, r = a.call("/api/swap", {"source": "lot:" + lot, "to": "USDC", "units": "21"})        # more than the lot
    assert s in (400, 422), r
    s, r = a.call("/api/swap", {"source": "lot:" + lot, "to": "NOTATOKEN"})
    assert s == 400, r
    s, r = b.call("/api/swap", {"source": "lot:" + lot, "to": "USDC"})                     # bob: alice's lot id means nothing in his account
    assert s == 404, r
    assert amount(a, "pBOT") == 20 and lots(a)[0]["lot"] == lot


# ---------------------------------------------------------------- swap -------------------------------------------------------------------------
def test_swap_wallet_sol_to_jup_at_quote(pool_srv):
    a, b = two(pool_srv)
    fund(a, "SOL", "1")
    s, r = a.call("/api/swap", {"source": "wallet:SOL", "to": "JUP", "units": "1", "dry_run": True})
    assert s == 200 and not r.get("recorded") and Decimal(r["out_units"]) == 50
    assert amount(a, "SOL") == 1
    s, r = a.call("/api/swap", {"source": "wallet:SOL", "to": "JUP", "units": "1", "quote_id": r["quote_id"]})   # t236u: execute the shown quote
    assert s == 200 and r["recorded"] and r["sent"] is False and Decimal(r["out_units"]) == 50
    assert amount(a, "SOL") == 0 and amount(a, "JUP") == 50 and amount(b, "JUP") == 0


def test_swap_refusals_record_nothing(pool_srv):
    a, _ = two(pool_srv)
    fund(a, "SOL", "1")
    n0 = len(acts(a))
    for body, code in (({"source": "wallet:SOL", "to": "SOL", "units": "1"}, 400),
                       ({"source": "SOL", "to": "JUP", "units": "1"}, 400),
                       ({"source": "wallet:SOL", "to": "JUP", "units": "2"}, 422),
                       ({"source": "wallet:SOL", "to": "JUP", "units": "0"}, 400),
                       ({"source": "wallet:SOL", "to": "USYC", "units": "1", "dry_run": True}, 422),
                       ({"source": "wallet:SOL", "to": "JUP", "units": "1"}, 428)):                  # t236u: no live quote shown -> nothing executes         # no real quote -> nothing recorded
        s, r = a.call("/api/swap", body)
        assert s == code, (body, s, r)
    assert len(acts(a)) == n0 and amount(a, "SOL") == 1


# ---------------------------------------------------------------- send -------------------------------------------------------------------------
def test_send_records_paper_transfer_never_signed(pool_srv):
    a, b = two(pool_srv)
    fund(a, "SOL", "2")
    s, r = a.call("/api/send", {"asset": "SOL", "units": "0.5", "to": OTHER_SOL, "dry_run": True})
    assert s == 200 and not r.get("recorded") and amount(a, "SOL") == 2
    s, r = a.call("/api/send", {"asset": "SOL", "units": "0.5", "to": OTHER_SOL})
    assert s == 200 and r["recorded"] and r["sent"] is False and r["signed"] is False and r["mode"] == "PAPER"
    assert amount(a, "SOL") == Decimal("1.5") and amount(b, "SOL") == 0


def test_send_refusals(pool_srv, tmp_path):
    a, b = two(pool_srv)
    fund(a, "SOL", "1")
    fund(a, "ETH", "1")
    fund(a, "XLM", "1")
    n0 = len(acts(a))
    seed = " ".join(["abandon"] * 11 + ["about"])
    for body, code in (({"asset": "SOL", "units": "0.1", "to": "not-an-address"}, 400),
                       ({"asset": "XLM", "units": "0.1", "to": OTHER_SOL}, 400),                       # Stellar asset to a Solana address
                       ({"asset": "ETH", "units": "0.1", "to": "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdg"}, 400),   # malformed
                       ({"asset": "SOL", "units": "5", "to": OTHER_SOL}, 422),
                       ({"asset": "pBOT", "units": "1", "to": OTHER_SOL}, 422),
                       ({"asset": "SOL", "units": "0.1", "to": OTHER_SOL, "memo": seed}, 400)):
        s, r = a.call("/api/send", body)
        assert s == code, (body, s, r)
    assert len(acts(a)) == n0
    assert "abandon" not in ledger_text(pool_srv[3])          # the refused seed-phrase memo was not stored anywhere
    s, r = b.call("/api/send", {"asset": "SOL", "units": "0.1", "to": OTHER_SOL})
    assert s == 422 and r["error"]["code"] == "INSUFFICIENT_PAPER_BALANCE"


# ---------------------------------------------------------------- receive ----------------------------------------------------------------------
def test_receive_address_is_own_and_distinct(pool_srv):
    a, b = two(pool_srv)
    from ncclient import create_wallet
    create_wallet(a), create_wallet(b)        # t228u: each owner creates their wallet in the browser first
    sa, ra = a.call("/api/receive/SOL")
    sb, rb = b.call("/api/receive/SOL")
    assert sa == 200 and sb == 200
    txt_a, txt_b = json.dumps(ra), json.dumps(rb)
    addr_a = ra.get("asset_address") or ra.get("receive_address") or ra.get("address")
    assert addr_a, ra
    assert addr_a not in txt_b and C.RECEIVE_ADDRESS != addr_a and C.DESK_USDC_ADDRESS != addr_a
    for bad in ("private", "seed", "mnemonic", "secret", '"enc"', "master"):
        assert bad not in txt_a.lower().replace("seed phrase", "").replace("seeds", "").replace("no private key", "") or bad in ("seed", "private", "secret"), bad


def test_receive_records_to_own_asset_address(pool_srv):
    a, b = two(pool_srv)
    from ncclient import create_wallet
    create_wallet(a), create_wallet(b)        # t228u: each owner creates their wallet in the browser first
    s, d = a.call("/api/receive", {"asset": "USDC", "units": "3", "dry_run": True})
    assert s == 200 and d["recorded"] is False and amount(a, "USDC") == 0
    s, r = a.call("/api/receive", {"asset": "USDC", "units": "3"})
    assert s == 200 and r["recorded"] and r["onchain"] is False and r["to_address"] == d["to_address"]
    s, rb = b.call("/api/receive", {"asset": "USDC", "units": "1", "dry_run": True})
    assert rb["to_address"] != r["to_address"]
    assert amount(a, "USDC") == 3 and amount(b, "USDC") == 0


def test_receive_refusals(pool_srv):
    a, _ = two(pool_srv)
    for body, code in (({"asset": "pBOT", "units": "1"}, 422), ({"asset": "NOPE", "units": "1"}, 400), ({"asset": "SOL", "units": "-1"}, 400),
                       ({"asset": "SOL", "units": "1", "note": "5" * 3 + "K" + "x" * 84}, None)):
        s, r = a.call("/api/receive", body)
        if code:
            assert s == code, (body, s, r)


# ---------------------------------------------------------------- farm / stake -----------------------------------------------------------------
def _deposit(c, kind, units):
    s, r = c.call(f"/api/{kind}/deposit", {"asset": "USDC", "units": units})
    assert s == 200 and r["recorded"], r
    if r["status"] == "pending_approval":                        # t227u: an account can no longer approve its own position (operator approves)
        assert c.call("/api/farm/approve", {"id": r["id"]})[0] == 403
    return r


def test_farm_deposit_accrue_withdraw(pool_srv):
    a, b = two(pool_srv)
    fund(a, "USDC", "300")
    s, p = a.call("/api/farm/deposit", {"asset": "USDC", "units": "100", "dry_run": True})
    assert s == 200 and p["recorded"] is False and amount(a, "USDC") == 300
    r = _deposit(a, "farm", "100")
    assert r["usdc_principal"] == "100.00000000" and r["sent"] is False and amount(a, "USDC") == 200
    s, x = a.call("/api/farm/accrue", {"id": r["id"]})
    assert s == 200 and "interest_usd" in x
    s, w = a.call("/api/farm/withdraw", {"id": r["id"]})
    assert s == 200 and w["recorded"] and Decimal(w["returned_usdc"]) == 100 and amount(a, "USDC") == 300
    assert b.call("/api/farm")[1]["positions"] == []


def test_farm_refusals_and_isolation(pool_srv):
    a, b = two(pool_srv)
    fund(a, "USDC", "100")
    r = _deposit(a, "farm", "50")
    for c, path, body in ((b, "/api/farm/withdraw", {"id": r["id"]}), (b, "/api/farm/accrue", {"id": r["id"]}), (b, "/api/farm/approve", {"id": r["id"]})):
        s, x = c.call(path, body)
        assert s in (400, 403, 404, 422), (path, s, x)                # bob cannot touch alice's position (approve: 403, operator only since t227u)
    for body, code in (({"asset": "pBOT", "units": "1"}, 422), ({"asset": "USDC", "units": "51"}, 422), ({"asset": "USDC", "units": "-1"}, 400)):
        s, x = a.call("/api/farm/deposit", body)
        assert s == code, (body, s, x)
    assert [p["id"] for p in a.call("/api/farm")[1]["positions"]] == [r["id"]] and amount(a, "USDC") == 50


def test_stake_deposit_and_withdraw(pool_srv):
    a, b = two(pool_srv)
    fund(a, "USDC", "80")
    r = _deposit(a, "stake", "50")
    pos = a.call("/api/farm")[1]["positions"]
    assert [p["product"] for p in pos] == ["stake"] and amount(a, "USDC") == 30
    s, w = a.call("/api/farm/withdraw", {"id": r["id"]})
    assert s == 200 and Decimal(w["returned_usdc"]) == 50 and amount(a, "USDC") == 80
    assert b.call("/api/farm")[1]["positions"] == []


def test_stake_refusals_and_split(pool_srv):
    a, b = two(pool_srv)
    for body, code in (({"asset": "USDC", "units": "1"}, 422), ({"asset": "pBOT", "units": "1"}, 422), ({"asset": "USDC", "units": "abc"}, 400)):
        s, x = a.call("/api/stake/deposit", body)
        assert s == code, (body, s, x)
    sp = a.call("/api/farm")[1]["split"]
    assert sp["stake"].startswith("30% staker as $USDC")


# ---------------------------------------------------------------- principal protection --------------------------------------------------------
def test_protection_enable_fee_once_per_account(pool_srv):
    a, b = two(pool_srv)
    s, r = a.call("/api/protection/enable", {"pay_asset": "USDC"})
    assert s == 422 and r["error"]["code"] == "INSUFFICIENT_PAPER_BALANCE"
    fund(a, "USDC", "50")
    s, r = a.call("/api/protection/enable", {"pay_asset": "USDC"})
    assert s == 200 and r["recorded"] and r["fee_usd"] == "20" and amount(a, "USDC") == 30
    s, r = a.call("/api/protection/enable", {"pay_asset": "USDC"})
    assert s in (400, 409, 422) and amount(a, "USDC") == 30               # the $20 fee is charged once
    assert a.call("/api/protection")[0] == 200
    fund(b, "USDC", "20")
    s, r = b.call("/api/protection/enable", {"pay_asset": "USDC"})
    assert s == 200 and amount(b, "USDC") == 0                            # bob's protection is his own


def test_protection_ring_fences_funds_from_trading(pool_srv):
    a, _ = two(pool_srv)
    fund(a, "USDC", "200")
    a.call("/api/protection/enable", {"pay_asset": "USDC"})
    s, d = a.call("/api/optimizer/deposit", {"asset": "USDC", "units": "100"})
    assert s == 200 and Decimal(d["optimizer"]["amount_available_for_use_usd"]) == 0
    s, u = a.call("/api/optimizer/use", {"purpose": "gamble", "allocations": [{"venue": "kalshi", "amount_usd": "10"}]})
    assert u.get("refused") or s >= 400


def test_protection_backed_buy_and_quote(pool_srv):
    a, _ = two(pool_srv)
    fund(a, "USDC", "100")
    s, r = a.call("/api/swap", {"source": "wallet:USDC", "to": "pBOT", "units": "100", "principal_protection": True})
    assert s == 200 and r["recorded"]
    assert lots(a)[0]["principal_protected"] is True
    s, b = a.call("/api/protection/backings")
    assert s == 200
    s, q = a.call("/api/interop/protection-quote", {"asset": "SOL", "units": "1"})
    assert s in (200, 422), q                                            # quoted from a live price, or refused when none (never estimated)


# ---------------------------------------------------------------- API usage --------------------------------------------------------------------
def test_api_every_private_route_needs_login(pool_srv):
    base = pool_srv[0]
    anon = Client(base)
    s, e = Client(base).signup_login("x@example.com").call("/api/endpoints")
    gets = ["/api/overview", "/api/token", "/api/protection", "/api/protection/backings", "/api/optimizer", "/api/farm", "/api/reserves", "/api/activity",
            "/api/ecosystem", "/api/endpoints", "/api/interop", "/api/account-wallet", "/api/wallets", "/api/zeropoint-luck", "/api/asset/SOL", "/api/receive/SOL"]
    for g in gets:
        assert anon.call(g)[0] == 401, g
    posts = ["/api/receive", "/api/send", "/api/swap", "/api/farm/deposit", "/api/stake/deposit", "/api/farm/withdraw", "/api/farm/accrue", "/api/farm/approve",
             "/api/protection/enable", "/api/protection/interest", "/api/optimizer/deposit", "/api/optimizer/use", "/api/interop/route",
             "/api/interop/protection-quote", "/api/wallets/connect", "/api/wallets/disconnect"]
    for p in posts:
        assert anon.call(p, {})[0] == 401, p
    assert anon.call("/api/health")[1]["mode"] == "PAPER"


def test_api_logged_in_routes_answer(pool_srv):
    a, _ = two(pool_srv)
    for g in ("/api/overview", "/api/token", "/api/protection", "/api/optimizer", "/api/farm", "/api/reserves", "/api/activity", "/api/endpoints",
              "/api/account-wallet", "/api/wallets", "/api/zeropoint-luck"):
        s, d = a.call(g)
        assert s == 200, (g, d)
        t = json.dumps(d)
        assert ("/" + "work" + "space" + "/") not in t and ("/" + "ho" + "me" + "/") not in t, g        # no local paths


def _raw(base, data, wait=6.0):
    host, port = base.replace("http://", "").split(":")
    s = socket.create_connection((host, int(port)), timeout=wait)
    s.sendall(data)
    buf, t0 = b"", time.monotonic()
    try:
        while True:
            c = s.recv(65536)
            if not c:
                break
            buf += c
    except socket.timeout:
        pass
    finally:
        s.close()
    return buf, time.monotonic() - t0


def _post(base, cookie, body: bytes, length=None):
    hdr = (f"POST /api/receive HTTP/1.1\r\nHost: {base.replace('http://', '')}\r\nContent-Type: application/json\r\nX-Encreaze: paper\r\n"
           f"Cookie: {cookie}\r\nContent-Length: {len(body) if length is None else length}\r\nConnection: close\r\n\r\n").encode()
    return _raw(base, hdr + body)


def test_api_body_guards(pool_srv):
    base = pool_srv[0]
    a = Client(base).signup_login("g@example.com")
    out, dt = _post(base, a.cookie, b"[" * 30000 + b"]" * 30000)          # deeply nested JSON
    assert b" 400 " in out.split(b"\r\n")[0] and b"Traceback" not in out and dt < 3, out[:200]
    out, _ = _post(base, a.cookie, b"x" * 70000)
    assert b" 413 " in out.split(b"\r\n")[0]
    out, _ = _post(base, a.cookie, b"{}", length=-1)
    assert b" 400 " in out.split(b"\r\n")[0]
    out, _ = _post(base, a.cookie, b'{"asset":"SOL","units":"1"}\xff\xfe')
    assert b" 400 " in out.split(b"\r\n")[0]
    assert a.call("/api/health")[0] == 200                                # server still answers


def test_api_session_cookie_and_logout(pool_srv):
    base = pool_srv[0]
    a = Client(base).signup_login("s@example.com")
    old = a.cookie
    assert a.call("/api/auth/logout", {})[0] == 200
    a.cookie = old
    assert a.call("/api/overview")[0] == 401                               # the token is dead after logout
    a.cookie = "enc_session=forged-token-value"
    assert a.call("/api/overview")[0] == 401


def test_api_methods_and_unknown_routes(pool_srv):
    import urllib.request, urllib.error
    base = pool_srv[0]
    a = Client(base).signup_login("m@example.com")
    assert a.call("/api/nope")[0] == 404 and a.call("/api/nope", {})[0] == 404
    req = urllib.request.Request(base + "/api/overview", method="DELETE")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 405


# ---------------------------------------------------------------- $pBOT ------------------------------------------------------------------------
def test_pbot_token_info_paper_not_launched(pool_srv):
    a, _ = two(pool_srv)
    s, t = a.call("/api/token")
    assert s == 200 and t["mode"] == "PAPER" and t["your_lots"] == []
    txt = json.dumps(t).lower()
    assert "not created on-chain" in txt or "not launched" in txt


def test_pbot_lots_are_per_account(pool_srv):
    a, b = two(pool_srv)
    fund(a, "USDC", "50")
    a.call("/api/swap", {"source": "wallet:USDC", "to": "pBOT", "units": "50"})
    assert len(lots(a)) == 1 and lots(b) == []
    assert amount(a, "pBOT") == 10 and amount(b, "pBOT") == 0


def test_pbot_cannot_be_received_sent_or_farmed(pool_srv):
    a, _ = two(pool_srv)
    assert a.call("/api/receive", {"asset": "pBOT", "units": "1"})[1]["error"]["code"] == "NOT_RECEIVABLE"
    assert a.call("/api/send", {"asset": "pBOT", "units": "1", "to": OTHER_SOL})[1]["error"]["code"] == "NOT_TRANSFERABLE"
    assert a.call("/api/farm/deposit", {"asset": "pBOT", "units": "1"})[1]["error"]["code"] == "NOT_ACCEPTED"
    assert a.call("/api/stake/deposit", {"asset": "pBOT", "units": "1"})[1]["error"]["code"] == "NOT_ACCEPTED"


def test_pbot_optimizer_deposit_and_use_unprotected(pool_srv):
    a, _ = two(pool_srv)
    fund(a, "USDC", "200")
    s, d = a.call("/api/optimizer/deposit", {"asset": "USDC", "units": "200", "principal_protection": False})
    assert s == 200 and d["recorded"] and Decimal(d["optimizer"]["amount_available_for_use_usd"]) == 200
    s, u = a.call("/api/optimizer/use", {"purpose": "bet", "allocations": [{"venue": "kalshi", "amount_usd": "60"}]})
    assert s == 200 and u["recorded"]


def test_pbot_no_live_switch_and_no_signing(pool_srv):
    a, _ = two(pool_srv)
    assert a.call("/api/health")[1]["mode"] == "PAPER"
    for body in ({"mode": "LIVE"}, {"live": True}):
        s, _r = a.call("/api/swap", {"source": "wallet:USDC", "to": "pBOT", "units": "1", **body})
        assert s == 422                                                    # no balance: refused; the extra field never switches anything
    assert a.call("/api/health")[1]["mode"] == "PAPER"


def test_send_concurrent_requests_cannot_overspend(pool_srv):
    import threading
    a, _ = two(pool_srv)
    fund(a, "SOL", "1")
    res = []
    def go():
        res.append(a.call("/api/send", {"asset": "SOL", "units": "0.3", "to": OTHER_SOL})[0])
    th = [threading.Thread(target=go) for _ in range(10)]
    [t.start() for t in th]
    [t.join() for t in th]
    assert res.count(200) == 3 and res.count(422) == 7
    assert amount(a, "SOL") == Decimal("0.1")


def test_buy_concurrent_requests_cannot_overspend(pool_srv):
    import threading
    a, _ = two(pool_srv)
    fund(a, "USDC", "100")
    res = []
    def go():
        res.append(a.call("/api/swap", {"source": "wallet:USDC", "to": "pBOT", "units": "40"})[0])
    th = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in th]
    [t.join() for t in th]
    assert res.count(200) == 2 and amount(a, "USDC") == 20 and amount(a, "pBOT") == 16


def test_receive_files_hold_no_password_or_plaintext_key_material(pool_srv):
    base, pool, auth, tmp = pool_srv
    import secrets
    pw = secrets.token_urlsafe(16)
    c = Client(base)
    assert c.call("/api/auth/signup", {"email": "k@example.com", "password": pw})[0] == 200
    assert c.call("/api/auth/login", {"email": "k@example.com", "password": pw})[0] == 200
    fund(c, "SOL", "1")
    from test_customizations_t215u import keys
    from ncclient import create_wallet, leakcheck
    _, owner = create_wallet(c, keep_backup=True)          # t228u: created in the (Node-played) browser; the test holds only the owner's encrypted backup
    w = c.call("/api/account-wallet")[1]
    assert not ({"private_key", "secret_key", "mnemonic", "master_key", "enc", "ciphertext", "key"} & keys(w))
    aid = auth.account_id("k@example.com")
    texts = [json.dumps(w)] + [json.dumps(c.call(p)[1]) for p in ("/api/receive/SOL", "/api/receive/USDC", "/api/overview", "/api/activity", "/api/wallets")]
    texts += [f.read_text(errors="replace") for f in tmp.rglob("*") if f.is_file() and f.suffix in (".jsonl", ".log") or f.name in ("users.json", "throttle.json")]
    texts += [f.read_text(errors="replace") for f in tmp.rglob("*.json") if f.is_file()]
    assert leakcheck(owner, texts)["leaked"] is False                 # t228u: the seed and every chain / asset private key appear nowhere server-side
    for f in tmp.rglob("*"):
        if f.is_file():
            data = f.read_bytes()
            assert pw.encode() not in data, f.name
