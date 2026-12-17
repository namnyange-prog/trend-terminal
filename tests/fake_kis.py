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
        q = o["left"]; o["filled"] += q; o["left"] = 0; o["avg"] = p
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
            if ok: s._fill(o, p)
            return {"odno": o["odno"], "orgno": "06010", "time": ""}
    def match(s):                          # 가격이 바뀐 뒤 남은 주문 체결
        with s.lock:
            for o in s.orders:
                if o["left"] > 0 and not o["orig"] and o["code"] not in s.locked:
                    p = s.px[o["code"]]
                    if (o["side"] == "buy" and o["price"] >= p) or (o["side"] == "sell" and o["price"] <= p): s._fill(o, p)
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
