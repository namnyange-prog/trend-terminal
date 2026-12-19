# -*- coding: utf-8 -*-
"""가짜 증권사(시험용). 실제 주문·네트워크 없음."""
import os, sys, json, datetime as dt, pathlib, threading
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tools"))
import autotrade as A
from kis import KISError

class FakeKIS:
    def __init__(s):
        s.lock = threading.Lock()
        s.cash = 100_000_000.0; s.hold = {}
        s.px = {"133690": 150000, "411060": 30000, "153130": 110000, "069500": 40000}
        s.sd = {}; s.oprc = {}; s.orders = []; s.n = 0; s.locked = set(); s.reject = set(); s.cancel_fail = set(); s.open = True
        s.us_px = 300.0; s.rate = 1400.0; s.us_hold = 0; s.usd = 0.0; s.us_orders = []; s.us_fail = False; s.us_fillable = True; s.margin = True
        s.us_hidden = False; s.us_cancel_stuck = False      # 시험: 주문 목록에 안 보임 / 취소가 안 먹힘
        s.us_partial = 0; s.us_fill_on_cancel = 0             # 시험: 주문 때 이만큼만 체결 / 취소가 닿기 직전에 이만큼 더 체결
    def token(s): return "t"
    def renew(s): return None
    def price(s, c):
        p = s.px.get(c, 1000)
        op = s.oprc.get(c, p) if s.open else 0
        return {"prpr": p, "oprc": op, "hgpr": 0, "lwpr": 0, "sdpr": s.sd.get(c, p), "name": ""}
    def balance(s):
        with s.lock:
            pend = {}
            for o in s.orders:
                if o["side"] == "sell" and o["left"] > 0 and not o["orig"]: pend[o["code"]] = pend.get(o["code"], 0) + o["left"]
            H = {c: {"qty": q, "sellable": q - pend.get(c, 0), "avg": s.px[c], "price": s.px[c], "value": q * s.px[c], "name": c} for c, q in s.hold.items() if q > 0}
            st = sum(h["value"] for h in H.values())
            return {"holdings": H, "cash": s.cash, "cash_d2": s.cash, "stocks": st, "total": st + s.cash}
    def buyable(s, code="153130", price=0):
        with s.lock:
            res = sum(o["left"] * o["price"] for o in s.orders if o["side"] == "buy" and o["left"] > 0 and not o["orig"])
            return max(s.cash - res, 0)
    def holidays(s, d): raise KISError("X", "모의 미지원")
    def _fill(s, o, p):
        q = min(o["left"], getattr(s, "partial", 0) or o["left"])      # partial = 모의투자처럼 한 번에 몇 주씩만 체결
        o["avg"] = (o["avg"] * o["filled"] + p * q) / (o["filled"] + q); o["filled"] += q; o["left"] -= q
        if o["side"] == "buy": s.cash -= q * p; s.hold[o["code"]] = s.hold.get(o["code"], 0) + q
        else: s.cash += q * p; s.hold[o["code"]] -= q
    def order(s, code, side, qty, price=0, market=False):
        with s.lock:
            if code in s.reject: raise KISError("APBK0919", "주문 거부(시험)")
            s.n += 1; p = s.px[code]
            o = {"odno": f"O{s.n}", "orgno": "06010", "code": code, "side": side, "qty": qty, "filled": 0, "avg": 0, "left": qty,
                 "cancelled": False, "orig": "", "price": price or p}
            s.orders.append(o)
            ok = (code not in s.locked) and (market or (side == "buy" and price >= p) or (side == "sell" and price <= p))
            o["market"] = market
            if ok: s._fill(o, p)
            return {"odno": o["odno"], "orgno": "06010", "time": ""}
    def match(s):                          # 가격이 바뀐 뒤 남은 주문 체결
        with s.lock:
            for o in s.orders:
                if o["left"] > 0 and not o["orig"] and o["code"] not in s.locked:
                    p = s.px[o["code"]]
                    if o.get("market") or (o["side"] == "buy" and o["price"] >= p) or (o["side"] == "sell" and o["price"] <= p): s._fill(o, p)
    def cancel(s, odno, orgno):
        with s.lock:
            for o in s.orders:
                if o["odno"] == odno:
                    if o["code"] in s.cancel_fail: raise KISError("APBK1234", "취소 실패(시험)")
                    if o["left"] > 0:
                        s.n += 1; s.orders.append({"odno": f"O{s.n}", "orgno": "06010", "code": o["code"], "side": o["side"], "qty": o["left"],
                                                   "filled": 0, "avg": 0, "left": 0, "cancelled": True, "orig": odno, "price": 0})
                        o["left"] = 0
            return {}
    def fills(s, day=None):
        with s.lock: return [dict(o) for o in s.orders]
    # 미국(통합증거금: 원화 예수금으로 사고, 판 돈은 달러로 남음)
    def us_price(s, sym, excd="NAS"):
        if s.us_fail: raise KISError("NET", "끊김(시험)")
        return {"last": s.us_px, "base": s.us_px, "ok": "1"}
    def us_balance(s):
        if s.us_fail: raise KISError("NET", "끊김(시험)")
        with s.lock:
            pend = sum(o["left"] for o in s.us_orders if o["side"] == "sell" and o["left"] > 0)
            h = {"MSTR": {"qty": s.us_hold, "sellable": s.us_hold - pend, "avg": 0, "price": s.us_px, "value_usd": s.us_hold * s.us_px}} if s.us_hold else {}
            return {"holdings": h, "usd_cash": s.usd, "rate": s.rate}
    def us_buyable(s, sym, price):
        if not s.margin: return int(s.usd // price)
        res = sum(o["left"] * o["price"] for o in s.orders if o["side"] == "buy" and o["left"] > 0 and not o["orig"])
        return int((s.usd * s.rate + max(s.cash - res, 0)) // (price * s.rate))
    def us_order(s, sym, side, qty, price):
        with s.lock:
            s.n += 1
            o = {"odno": f"U{s.n}", "code": sym, "side": side, "qty": qty, "filled": 0, "avg": 0.0, "left": qty, "price": price, "status": "", "reject": ""}
            s.us_orders.append(o)
            if s.us_fillable and ((side == "buy" and price >= s.us_px) or (side == "sell" and price <= s.us_px)):
                s._us_fill(o, min(qty, s.us_partial) if s.us_partial else qty)
            return {"odno": o["odno"], "orgno": "", "time": ""}
    def _us_fill(s, o, q):
        q = min(q, o["left"])
        if q <= 0: return
        o["filled"] += q; o["left"] -= q; o["avg"] = s.us_px
        if o["side"] == "buy":
            usd_use = min(s.usd, q * s.us_px); s.usd -= usd_use; s.cash -= (q * s.us_px - usd_use) * s.rate; s.us_hold += q
        else:
            s.us_hold -= q; s.usd += q * s.us_px
    def us_cancel(s, sym, odno, qty):
        with s.lock:
            if s.us_cancel_stuck: return {}
            for o in s.us_orders:
                if o["odno"] == odno:
                    s._us_fill(o, s.us_fill_on_cancel)        # 취소가 닿기 전에 체결된 몫(실제 장에서 흔함)
                    o["left"] = 0
            return {}
    def us_fills(s, day):
        with s.lock: return [] if s.us_hidden else [dict(o) for o in s.us_orders]

def make(home, clock=None):
    os.environ.update(AUTOTRADE_HOME=home, KIS_ENV="paper", KIS_APP_KEY="x", KIS_APP_SECRET="y", KIS_CANO="12345678")
    A.HOME = pathlib.Path(home)
    if clock is not None:
        A.now_kst = lambda: clock[0]; A.today = lambda: clock[0].date()
    A.time.sleep = lambda s: None
    if clock is not None: A.time.time = lambda: clock[0].timestamp()
    tr = A.Trader(); tr.kis = FakeKIS(); msgs = []
    tr.S.st["halt"] = False
    tr.tell = lambda t: msgs.append(t)
    tr.poll_commands = lambda: None
    return tr, msgs

def plan_file(tr, asof, plan):
    (tr.S.d / "plans" / f"{asof}.json").write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
