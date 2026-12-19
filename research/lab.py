"""포트폴리오 연구 도구: 한국 돌파 몫(백테스트 일별 자산) + 미국 자산(나스닥100·MSTR·TQQQ·SOXL) 원화 기준 조합.

자료: GitHub Actions 실행 기록의 덤프(수정 종가, 2026-12-17까지). 레버리지 ETF 상장 전 구간은 기초 지수의 일별 수익 ×L − 비용으로 합성.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

D = Path(__file__).resolve().parent / "data"
P = json.load(open(D / "prices.json"))
KR = {nm: json.load(open(D / f"{nm}.json")) for nm in ("kr2000", "kr2014a", "kr2014b")}
KEY = "B:E1|ABC|M|XTM|1|V|L4|I:GLEM|S:EN0|DDT|RG:BS2|YB7H|NOM"
LONG = KR["kr2000"]["assets_long"]

# 미국 3개월 국채 금리(연평균, %): 합성 레버리지의 차입 비용. (공개 통계의 연평균을 반올림해 적음)
TBILL = {1995: 5.5, 1996: 5.0, 1997: 5.1, 1998: 4.8, 1999: 4.6, 2000: 5.8, 2001: 3.4, 2002: 1.6, 2003: 1.0, 2004: 1.4, 2005: 3.2,
         2006: 4.7, 2007: 4.4, 2008: 1.4, 2009: 0.15, 2010: 0.14, 2011: 0.05, 2012: 0.09, 2013: 0.06, 2014: 0.03, 2015: 0.05,
         2016: 0.32, 2017: 0.93, 2018: 1.94, 2019: 2.06, 2020: 0.36, 2021: 0.04, 2022: 2.02, 2023: 5.07, 2024: 4.97, 2025: 4.1, 2026: 3.7}


def ser(rows) -> pd.Series:
    s = pd.Series({pd.Timestamp(d): float(v) for d, v in rows}).sort_index()
    return s[~s.index.duplicated()].dropna()


def px(k: str) -> pd.Series:
    return ser(P[k]) if k in P else ser(LONG[k])


def fx() -> pd.Series:
    """원/달러: 2003-12 전은 FRED(DEXKOUS), 뒤는 야후."""
    a, b = ser(LONG["fdr:FRED:DEXKOUS"]), px("KRW=X")
    a = a[a.index < b.index[0]]
    return pd.concat([a, b]).sort_index()


def kr_cash() -> pd.Series:
    """원화 쉬는 돈: 단기채 ETF(153130), 그 전은 한국 3개월 금리로 매일 이자."""
    etf = px("153130.KS")
    r = ser(LONG["fdr:FRED:IR3TIB01KRM156N"])
    days = pd.bdate_range("1995-01-02", etf.index[0])
    rate = r.reindex(r.index.union(days)).ffill().reindex(days) / 100
    acc = (1 + rate.shift(1).fillna(rate.iloc[0]) / 252).cumprod()
    acc = acc / acc.iloc[-1] * etf.iloc[0]
    return pd.concat([acc[acc.index < etf.index[0]], etf]).sort_index()


def splice(actual: pd.Series, proxy: pd.Series) -> pd.Series:
    """actual 상장 전은 proxy의 수익률로 거꾸로 이어 붙임."""
    actual = actual.dropna()
    p = proxy[proxy.index <= actual.index[0]].dropna()
    if p.empty:
        return actual
    head = p / p.iloc[-1] * actual.iloc[0]
    return pd.concat([head[head.index < actual.index[0]], actual]).sort_index()


def synth_lev(under: pd.Series, L: float, fee: float, spread: float) -> pd.Series:
    """일별 L배: r = L·r_u − (L−1)·(국채+spread)/252 − fee/252."""
    r = under.pct_change().fillna(0.0)
    rf = pd.Series([TBILL.get(d.year, 2.0) / 100 for d in r.index], index=r.index)
    rl = L * r - (L - 1) * (rf + spread) / 252 - fee / 252
    return (1 + rl).cumprod() * 100


def ndx_tr() -> pd.Series:
    """나스닥100 총수익(달러): QQQ 수정 종가, 1999-03 전은 ^NDX + 배당 0.6%/년."""
    q = px("QQQ")
    n = px("^NDX")
    n = n * np.exp(np.arange(len(n)) * 0.006 / 252)
    return splice(q, n)


def assets_usd() -> dict:
    nd = ndx_tr()
    sox = px("SOXX")
    out = {"QQQ": nd, "SOXX": sox, "MSTR": px("MSTR")}
    out["TQQQ_syn"] = synth_lev(nd, 3, 0.0095, 0.004)
    out["SOXL_syn"] = synth_lev(sox, 3, 0.0095, 0.004)
    out["QLD_syn"] = synth_lev(nd, 2, 0.0095, 0.004)
    out["TQQQ"] = splice(px("TQQQ"), out["TQQQ_syn"])
    out["SOXL"] = splice(px("SOXL"), out["SOXL_syn"])
    out["QLD"] = splice(px("QLD"), out["QLD_syn"])
    return out


def to_krw(usd: pd.Series, f: pd.Series) -> pd.Series:
    f2 = f.reindex(f.index.union(usd.index)).ffill().reindex(usd.index)
    return (usd * f2).dropna()


def kr_sleeve(nm: str = "kr2000") -> pd.Series:
    d = KR[nm]
    x = d["details"][KEY]
    return pd.Series(x["daily"], index=pd.to_datetime(d["dates_daily"]), dtype=float)


def ndx_krw(f: pd.Series) -> pd.Series:
    """국내 상장 나스닥100(133690, 환노출) — 상장 전은 QQQ×원/달러 − 보수 0.07%."""
    q = to_krw(ndx_tr(), f)
    q = q * np.exp(-np.arange(len(q)) * 0.0007 / 252)
    return splice(px("133690.KS"), q)


# ─────────────────────────── 몫(sleeve) 규칙 ───────────────────────────
def target_frac(sig_px: pd.Series, rule: dict, vol_px: pd.Series | None = None) -> pd.Series:
    """규칙에 따른 몫 안 위험자산 비율(0~1), 신호일 종가 기준(아직 지연 없음).
    rule: ma(이평 길이, 0이면 없음), vol_tgt(0이면 없음), vol_n."""
    f = pd.Series(1.0, index=sig_px.index)
    ma = rule.get("ma", 0)
    if ma:
        sma = sig_px.rolling(ma, min_periods=ma).mean()
        up = sig_px > sma
        if rule.get("ma_buf"):                               # 이평 위·아래 완충(±buf) — 들락날락 줄이기
            b = rule["ma_buf"]
            st, out = False, []
            for p_, s_ in zip(sig_px.values, sma.values):
                if s_ == s_:
                    if not st and p_ > s_ * (1 + b):
                        st = True
                    elif st and p_ < s_ * (1 - b):
                        st = False
                out.append(st)
            up = pd.Series(out, index=sig_px.index)
        f = f.where(up, 0.0).where(sma.notna(), 0.0)
    vt = rule.get("vol_tgt", 0)
    if vt:
        n = rule.get("vol_n", 60)
        vp = sig_px if vol_px is None else vol_px.reindex(vol_px.index.union(sig_px.index)).ffill().reindex(sig_px.index)
        vol = vp.pct_change().rolling(n, min_periods=n).std() * np.sqrt(252)
        f = f * (vt / vol).clip(upper=1.0).fillna(0.0)
    return f


def simulate(weights: dict, rules: dict, start: str, end: str | None = None, kr_nm: str = "kr2000", lag: int = 1,
             band: float = 0.10, us_cost: float = 0.004, dom_cost: float = 0.0003, tax: float = 0.0,
             monthly: bool = True, data: dict | None = None) -> dict:
    """원화 포트폴리오 모의.
    weights: {'KR':0.7,'NDX':0.15,'MSTR':0.15,'TQQQ':..,'SOXL':..} (합 1). 'NDX'는 국내 상장 나스닥100(항상 보유).
    rules: 미국 몫별 규칙 {'MSTR': {'ma':200,'vol_tgt':0.9,'sig':'krw'|'usd'|'under'}, ...}. 규칙이 꺼지면 그 몫은 원화 단기채.
    lag: 신호 → 체결 지연(미국 거래일). 1 = 신호 다음 날 장에서 맞춤(지금 실행기와 같음).
    tax: 미국 몫 해마다 실현 이익 × 세율(근사: 그해 몫 순이익에 부과, 손실은 이월 안 함)."""
    data = data or DATA
    cash = data["cash"]
    kr = data["kr"][kr_nm]
    idx = pd.bdate_range(start, end or "2026-12-17")
    idx = idx[(idx >= max(kr.index[0], pd.Timestamp(start)))]
    if end:
        idx = idx[idx <= pd.Timestamp(end)]
    lvl = {"KR": kr, "CASH": cash, "NDX": data["ndx_krw"]}
    for k in weights:
        if k not in lvl:
            lvl[k] = data["krw"][k]
    L = {k: v.reindex(v.index.union(idx)).ffill().reindex(idx) for k, v in lvl.items()}
    R = {k: v.pct_change().fillna(0.0).values for k, v in L.items()}
    # 미국 몫 목표 비율(지연 반영)
    F = {}
    for k in weights:
        if k in ("KR", "NDX", "CASH"):
            continue
        ru = rules.get(k, {})
        sig = ru.get("sig", "krw")
        if sig == "krw":
            sp = data["krw"][k]
        elif sig == "usd":
            sp = data["usd"][k]
        else:
            sp = data["usd"][ru["under"]]
        fr = target_frac(sp, ru, data["krw"][k] if ru.get("vol_on", "self") == "self" else None).shift(lag)
        F[k] = fr.reindex(fr.index.union(idx)).ffill().reindex(idx).fillna(0.0).values
    n = len(idx)
    keys = list(weights)
    val = {k: 0.0 for k in keys}           # 몫 금액(원)
    risk = {k: 0.0 for k in keys}          # 몫 안 위험자산 금액(미국 몫)
    eq = np.zeros(n)
    tot = 1.0
    month = idx.month.values
    year = idx.year.values
    yr_pnl = {k: 0.0 for k in keys}
    turn = 0.0
    trades = {k: 0 for k in keys}
    expo = np.zeros(n)

    def rebal_all(total):
        nonlocal turn
        for k in keys:
            new = total * weights[k]
            turn += abs(new - val[k]) / max(total, 1e-12)
            val[k] = new

    rebal_all(1.0)
    for k in F:
        risk[k] = val[k] * F[k][0]
    for i in range(n):
        if i > 0:
            for k in keys:
                if k in F:
                    rr = risk[k] * R[k][i]
                    cc = (val[k] - risk[k]) * R["CASH"][i]
                    risk[k] += rr
                    val[k] += rr + cc
                    yr_pnl[k] += rr + cc
                else:
                    val[k] *= 1 + R[k][i]
            tot = sum(val.values())
            if year[i] != year[i - 1] and tax:                     # 해마다 미국 몫 이익에 세금(근사)
                for k in F:
                    if yr_pnl[k] > 0:
                        t_ = yr_pnl[k] * tax
                        val[k] -= t_
                        risk[k] -= t_ * (risk[k] / val[k]) if val[k] > 0 else 0
                    yr_pnl[k] = 0.0
                tot = sum(val.values())
            if monthly and month[i] != month[i - 1]:              # 월초 리밸런싱(몫 사이)
                fr_ = {k: (risk[k] / val[k] if val[k] > 0 else 0.0) for k in F}
                old = dict(val)
                rebal_all(tot)
                for k in keys:
                    if k in F:
                        risk[k] = val[k] * fr_[k]
                    c = abs(val[k] - old[k]) * dom_cost
                    val[k] -= c
                    if k in F:
                        risk[k] = val[k] * fr_[k]
        # 미국 몫: 목표 비율에 맞추기(신호 꺼짐 → 전부, 아니면 band 넘게 틀어졌을 때)
        for k in F:
            if val[k] <= 0:
                continue
            cur = risk[k] / val[k]
            tgt = F[k][i]
            if (tgt <= 0 < risk[k]) or abs(tgt - cur) > band or (i == 0):
                d_ = abs(tgt - cur) * val[k]
                if d_ > 0:
                    val[k] -= d_ * us_cost
                    trades[k] += 1
                risk[k] = val[k] * tgt
        tot = sum(val.values())
        eq[i] = tot
        expo[i] = (val.get("KR", 0) + val.get("NDX", 0) + sum(risk[k] for k in F)) / tot
    e = pd.Series(eq, index=idx)
    return {"eq": e, "trades": trades, "turn": turn, "expo": float(expo.mean())}


def metrics(e: pd.Series, cash: pd.Series | None = None) -> dict:
    e = e.dropna()
    yrs = (e.index[-1] - e.index[0]).days / 365.25
    cagr = (e.iloc[-1] / e.iloc[0]) ** (1 / yrs) - 1
    r = e.pct_change().dropna()
    vol = r.std() * np.sqrt(252)
    rf = 0.0
    if cash is not None:
        c = cash.reindex(cash.index.union(e.index)).ffill().reindex(e.index)
        rf = (c.iloc[-1] / c.iloc[0]) ** (1 / yrs) - 1
    dd = e / e.cummax() - 1
    mdd = dd.min()
    y = e.resample("YE").last()
    yr = y.pct_change()
    yr.iloc[0] = y.iloc[0] / e.iloc[0] - 1
    ulcer = np.sqrt((dd ** 2).mean())
    # 가장 긴 물속 기간(일)
    under = (dd < 0).astype(int).values
    longest = cur = 0
    for u in under:
        cur = cur + 1 if u else 0
        longest = max(longest, cur)
    return {"cagr": cagr * 100, "vol": vol * 100, "sharpe": (cagr - rf) / vol if vol > 0 else np.nan, "mdd": mdd * 100,
            "calmar": cagr / -mdd if mdd < 0 else np.nan, "worst_yr": yr.min() * 100, "ulcer": ulcer * 100,
            "uw_days": int(longest)}


def build_data() -> dict:
    f = fx()
    usd = assets_usd()
    krw = {k: to_krw(v, f) for k, v in usd.items()}
    return {"fx": f, "usd": usd, "krw": krw, "cash": kr_cash(), "ndx_krw": ndx_krw(f),
            "kr": {nm: kr_sleeve(nm) for nm in KR}}


DATA = build_data()
