"""백테스트: 앱의 종목 선정 규칙을 과거의 매 거래일에 그대로 다시 적용하고, 그 후보로 매매법(진입·청산·시장 필터·
분할 매수·등급 제한) 변형을 포트폴리오 단위로 모의 매매해 비교합니다.

미래 정보 없음: 날짜 t의 후보·피벗·손절·등급은 t 종가까지의 자료만으로 계산합니다(스캐너와 같은 함수·같은 320봉 창).
체결: 돌파 확인형은 다음 날 시가, 매수 스톱형은 다음 날 피벗(갭이면 시가), 종가형은 돌파일 종가.
손절: 장중 저가가 손절가에 닿으면 손절가(시가가 이미 아래면 시가). 같은 날 목표가·손절이 함께 닿으면 손절로 봅니다(보수적).
규칙 매도(이평 이탈 등)는 종가로 판단해 다음 날 시가에 팝니다. 비용(수수료·세금·슬리피지)을 매수·매도마다 뺍니다.

한계: 실적 등급은 과거 시점 자료가 없어 넣지 않았습니다(차트 등급만). 두 시장 모두 지금 상장된 종목만 있어
상장폐지된 종목이 빠집니다(생존 편향 → 성과가 실제보다 좋게 나올 수 있음).

사용: python tools/backtest.py --market us|kr [--start 2012-01-01] [--quick]
결과: 실행 기록에 'BT_DUMP <조각>/<수> <base64(gzip(json))>' 줄과 사람이 읽는 요약을 찍습니다.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import itertools
import json
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
import multiprocessing as mp
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import trend_screener as ts  # noqa: E402

LB, RB, WIN, RECOVER, KEEP, MAX_SPAN = 5, 3, 320, 0.5, 6, 400
BUY_ZONE, NEAR_ZONE, MAX_STOP, MIN_STOP, STOP_BUF, DRY, BRK_VOL = 0.05, 0.05, 0.08, 0.03, 0.005, 0.8, 1.40
RISK, MAX_POS, MAX_HEAT = 1.0, 6, 6.0
MULT = {"상승 확인": 1.0, "상승 시도(FTD 후)": 0.5, "압력 받는 상승": 0.5, "조정": 0.0}
CAP = {"상승 확인": 1.0, "상승 시도(FTD 후)": 0.5, "압력 받는 상승": 0.5, "조정": 0.0}
GRADE_MULT = {"A": 1.0, "B": 0.75, "C": 0.5, "D": 0.0}
IS_END = pd.Timestamp("2021-12-31")
T0 = time.time()


def say(msg: str) -> None:
    print(f"[{time.time() - T0:6.0f}s] {msg}", flush=True)


# ─────────────────────────────── 자료 ───────────────────────────────
def load_us(start: str, cache: Path) -> dict:
    uni = ts.load_universe("us", cache)
    syms = list(dict.fromkeys(uni["yf"].astype(str)))
    pp = cache / f"bt_us_{start}.pkl"
    if pp.exists():
        panel = pd.read_pickle(pp)
        say(f"가격 캐시 사용: {panel['Close'].shape}")
    else:
        say(f"미국 {len(syms):,}개 종목 일봉 받는 중({start}~)")
        panel, perm = ts.yf_download_ex(syms, start, label="가격")
        pd.to_pickle(panel, pp)
    ix, _ = ts.yf_download_ex(["^IXIC", "^GSPC", "SPY", "QQQ", "^IRX"], start, chunk=5, max_rounds=3)
    idx = {k: pd.DataFrame({"Close": ix["Close"][s], "Volume": ix["Volume"][s]}).dropna(subset=["Close"])
           for k, s in (("NASDAQ", "^IXIC"), ("SP500", "^GSPC"))}
    bench = ix["Close"]["SPY"].dropna()
    mk = pd.Series("us", index=panel["Close"].columns)
    ia = {k: ix["Close"][k].dropna() for k in ("SPY", "QQQ") if k in ix["Close"].columns}
    rf = (ix["Close"]["^IRX"].dropna() / 100) if "^IRX" in ix["Close"].columns else None
    return {"panel": panel, "idx": idx, "bench": bench, "bench_name": "SPY(배당 포함)", "mkt": mk, "excl": None, "ia": ia, "rf": rf}


def load_kr_delisted(start: str, cache: Path, current_codes: set) -> tuple:
    """상장폐지된 코스피·코스닥 보통주(스팩·이전상장 제외)의 일봉을 네이버 시세(FinanceDataReader)로 받습니다.
    생존 편향을 없애려는 것: 상폐 전까지의 시세(정리매매 포함)가 후보·매매에 그대로 들어갑니다. 열 이름은 'D:코드'."""
    pp = cache / f"bt_kr_delisted_{start}.pkl"
    if pp.exists():
        say("상장폐지 종목 캐시 사용")
        return pd.read_pickle(pp)
    import FinanceDataReader as fdr
    from concurrent.futures import ThreadPoolExecutor
    dl = fdr.StockListing("KRX-DELISTING")
    dl["DelistingDate"] = pd.to_datetime(dl["DelistingDate"], errors="coerce")
    keep = (dl["Market"].isin(["KOSPI", "KOSDAQ"]) & (dl["DelistingDate"] >= pd.Timestamp(start) + pd.Timedelta(days=200))
            & dl["Kind"].astype(str).eq("보통주") & dl["SecuGroup"].astype(str).eq("주권")
            & ~dl["Name"].astype(str).str.contains("스팩|기업인수목적", regex=True)
            & ~dl["Reason"].astype(str).str.contains("이전상장", regex=False)
            & ~dl["Symbol"].astype(str).isin(current_codes))
    dl = dl[keep].drop_duplicates("Symbol", keep="last")
    say(f"상장폐지 대상 {len(dl):,}종목 받는 중(네이버)")
    rows = list(dl[["Symbol", "DelistingDate", "Market"]].itertuples(index=False))

    def one(r):
        try:
            x = fdr.DataReader(str(r.Symbol), start)
            if x is None or x.empty:
                return None
            x = x[x.index <= r.DelistingDate]
            if len(x) < 60 or not {"Open", "High", "Low", "Close", "Volume"}.issubset(x.columns):
                return None
            return "D:" + str(r.Symbol), x[["Open", "High", "Low", "Close", "Volume"]].astype(float), r.Market
        except Exception:  # noqa: BLE001
            return None
    got = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for k, res in enumerate(ex.map(one, rows), 1):
            if res is not None:
                got.append(res)
            if k % 200 == 0:
                say(f"  {k}/{len(rows)} (받음 {len(got)})")
    panel = {f: pd.DataFrame({nm: x[f] for nm, x, _ in got}) for f in ("Open", "High", "Low", "Close", "Volume")}
    mk = pd.Series({nm: m_ for nm, _, m_ in got})
    say(f"상장폐지 종목 시세 {len(got):,}개 확보")
    pd.to_pickle((panel, mk), pp)
    return panel, mk


def load_kr(start: str, cache: Path, delisted: bool = False) -> dict:
    """한국: 지금 상장된 종목(우선주·스팩·관리종목 등은 목록 단계에서 제외)을 야후에서 받습니다.
    (상장폐지 종목까지 든 한국거래소 공개 연도 파일 저장소가 없어져, 미국과 같은 생존 편향이 있습니다)"""
    uni = ts.load_universe("kr", cache)
    syms = list(dict.fromkeys(uni["yf"].astype(str)))
    pp = cache / f"bt_kr_{start}.pkl"
    if pp.exists():
        panel = pd.read_pickle(pp)
        say(f"가격 캐시 사용: {panel['Close'].shape}")
    else:
        say(f"한국 {len(syms):,}개 종목 일봉 받는 중({start}~, 야후)")
        panel, perm = ts.yf_download_ex(syms, start, label="가격")
        pd.to_pickle(panel, pp)
    m = uni.drop_duplicates("yf").set_index("yf")["mkt"].astype(str)
    mk = pd.Series({c: ("KOSPI" if m.get(c, "") == "KOSPI" else "KOSDAQ") for c in panel["Close"].columns})
    if delisted:
        codes = {str(c).split(".")[0] for c in panel["Close"].columns}
        dpan, dmk = load_kr_delisted(start, cache, codes)
        if len(dmk):
            ix_ = panel["Close"].index
            panel = {f: pd.concat([panel[f], dpan[f].reindex(ix_)], axis=1) for f in ("Open", "High", "Low", "Close", "Volume")}
            mk = pd.concat([mk, dmk.map(lambda x: "KOSPI" if x == "KOSPI" else "KOSDAQ")])
            say(f"현재 상장 + 상장폐지 합계 {panel['Close'].shape[1]:,}종목")
    idx = {}
    for key, nm, ysym in (("KOSPI", "ks11", "^KS11"), ("KOSDAQ", "kq11", "^KQ11")):
        d = None
        try:
            d = ts.krx_index(nm, start, cache)
        except Exception as e:  # noqa: BLE001
            say(f"지수 {key} 공개 자료 실패: {e!r}")
        if d is None or d.empty or "Volume" not in d.columns:
            p, _ = ts.yf_download_ex([ysym], start, chunk=1)
            d = pd.DataFrame({"Close": p["Close"][ysym], "Volume": p["Volume"][ysym]})
        idx[key] = d.dropna(subset=["Close"])
        say(f"지수 {key}: {len(idx[key])}일, 열 {list(idx[key].columns)}")
    bench = idx["KOSPI"]["Close"]
    ia = {}
    try:
        e, _ = ts.yf_download_ex(["069500.KS", "153130.KS"], start, chunk=2)
        ia["K200"] = e["Close"]["069500.KS"].dropna()
        if "153130.KS" in e["Close"].columns and e["Close"]["153130.KS"].notna().sum() > 500:
            ia["KBOND"] = e["Close"]["153130.KS"].dropna()
    except Exception as ex_:  # noqa: BLE001
        say(f"KODEX 200 실패: {ex_!r}")
    ia["KQ"] = idx["KOSDAQ"]["Close"].dropna()
    assets = {}
    try:
        tick = ["133690.KS", "360750.KS", "143850.KS", "132030.KS", "148070.KS", "261240.KS", "114800.KS", "KRW=X", "SPY", "QQQ", "GC=F", "TLT", "IEF"]
        e2, _ = ts.yf_download_ex(tick, start, chunk=len(tick))
        for t_ in tick:
            if t_ in e2["Close"].columns and e2["Close"][t_].notna().sum() > 200:
                assets[t_] = e2["Close"][t_].dropna()
        say(f"다자산 시세: { {k: (str(v.index[0].date()), len(v)) for k, v in assets.items()} }")
    except Exception as ex_:  # noqa: BLE001
        say(f"다자산 시세 실패: {ex_!r}")
    say(f"여유 자산: { {k: len(v) for k, v in ia.items()} }")
    long_ = {}
    try:
        tl = ["SPY", "^GSPC", "KRW=X", "GC=F", "^KS11", "IEF", "QQQ", "^NDX", "BTC-USD", "ETH-USD", "BTC-KRW", "ETH-KRW",
              # 알트코인: 망하거나 크게 밀린 코인(LUNA·FTT·EOS·WAVES 등)도 넣어 생존 편향을 줄임
              "XRP-USD", "LTC-USD", "BCH-USD", "ADA-USD", "XLM-USD", "EOS-USD", "TRX-USD", "XMR-USD", "DASH-USD", "ETC-USD",
              "NEO-USD", "MIOTA-USD", "BNB-USD", "LINK-USD", "DOGE-USD", "SOL-USD", "AVAX-USD", "DOT-USD", "MATIC-USD",
              "UNI7083-USD", "LUNA1-USD", "FTT-USD", "ATOM-USD", "ALGO-USD", "XTZ-USD", "VET-USD", "FIL-USD", "ICP-USD",
              "SHIB-USD", "NEAR-USD", "HBAR-USD", "ZEC-USD", "WAVES-USD", "BSV-USD", "XEM-USD", "OMG-USD", "QTUM-USD",
              "ICX-USD", "ZIL-USD", "BAT-USD", "LSK-USD", "STEEM-USD", "BTG-USD", "XVG-USD", "SC-USD", "DGB-USD", "MSTR", "IBIT", "COIN"]
        e3, _ = ts.yf_download_ex(tl, "1990-01-01", chunk=20)
        for t_ in tl:
            if t_ in e3["Close"].columns and e3["Close"][t_].notna().sum() > 200:
                long_[t_] = e3["Close"][t_].dropna()
    except Exception as ex_:  # noqa: BLE001
        say(f"장기 시세 실패: {ex_!r}")
    try:
        import FinanceDataReader as fdr_
        for sym_ in ("FRED:DEXKOUS", "KS11", "USD/KRW", "KS200", "FRED:IR3TIB01KRM156N"):
            try:
                x_ = fdr_.DataReader(sym_, "1990-01-01")
                col_ = "Close" if "Close" in x_.columns else x_.columns[0]
                long_["fdr:" + sym_] = pd.to_numeric(x_[col_], errors="coerce").dropna()
            except Exception as ex2:  # noqa: BLE001
                say(f"FDR {sym_} 실패: {ex2!r}")
    except Exception as ex_:  # noqa: BLE001
        say(f"FDR 없음: {ex_!r}")
    say(f"장기 시세: { {k: (str(v.index[0].date()), len(v)) for k, v in long_.items()} }")
    # 긴 기간(2000~): 원/달러(야후 2003-12~) 앞을 FRED 현물 환율로, 단기채 ETF(153130) 상장 전을 3개월 금리(−0.3%p)로 이어 붙임
    try:
        dex = long_.get("fdr:FRED:DEXKOUS")
        if dex is not None and "KRW=X" in assets:
            k_ = assets["KRW=X"]; f_ = k_.index[0]
            pre = dex[dex.index < f_]
            if len(pre) > 20:
                pre = pre * float(k_.iloc[0]) / float(dex[dex.index <= f_].iloc[-1])
                assets["KRW=X"] = pd.concat([pre, k_]).sort_index()
                say(f"원/달러 앞부분 FRED로 이어 붙임: {assets['KRW=X'].index[0].date()}~")
        ir = long_.get("fdr:FRED:IR3TIB01KRM156N")
        if ir is not None and "KBOND" in ia:
            kb = ia["KBOND"]; f_ = kb.index[0]
            days = idx["KOSPI"].index
            days = days[(days >= pd.Timestamp(start)) & (days < f_)]
            if len(days) > 20:
                ann = ir.sort_index().reindex(ir.index.union(days)).ffill().reindex(days).fillna(ir.iloc[0]) / 100
                g = np.cumprod(1 + np.maximum(ann.values - 0.003, 0) / 252)
                syn = pd.Series(g / g[-1] * float(kb.iloc[0]), index=days)
                ia["KBOND"] = pd.concat([syn, kb]).sort_index()
                say(f"단기채 앞부분 3개월 금리로 이어 붙임: {ia['KBOND'].index[0].date()}~")
    except Exception as ex_:  # noqa: BLE001
        say(f"긴 기간 이어 붙이기 실패: {ex_!r}")
    return {"panel": panel, "idx": idx, "bench": bench, "bench_name": "코스피 지수(배당 제외)", "mkt": mk, "excl": None, "ia": ia, "rf": None,
            "assets": assets, "assets_long": long_}


# ─────────────────────────────── 시장 상태(날짜별) ───────────────────────────────
def market_state_series(df: pd.DataFrame, ftd_pct: float = 1.25, year: int = 252) -> pd.Series:
    """ts.market_state와 같은 규칙을 날짜마다 기록합니다(마지막 값 = ts.market_state(df)['state'])."""
    df = df.dropna(subset=["Close"])
    c = df["Close"].astype(float).values
    n = len(c)
    out = np.array(["알 수 없음"] * n, dtype=object)
    if n < 70:
        return pd.Series(out, index=df.index)
    cs = pd.Series(c, index=df.index)
    sma50 = cs.rolling(50).mean().values
    vol = df["Volume"].astype(float).values if "Volume" in df.columns else None
    has_vol = vol is not None and np.nan_to_num(vol).astype(bool).mean() > 0.8
    if not has_vol:       # 거래량 없는 지수: 이동평균 기준(ts._ma_state)을 날짜마다
        for t in range(200, n):
            out[t] = ts._ma_state(cs.iloc[:t + 1])
        return pd.Series(out, index=df.index)
    scale = 1.0
    chg = np.r_[np.nan, c[1:] / c[:-1] - 1]
    is_dd = np.r_[False, (chg[1:] <= -0.002 * scale) & (vol[1:] > vol[:-1])]
    roll_hi = cs.rolling(round(year / 4), min_periods=20).max().values
    mode, rally_low, rally_day = "up", np.nan, 0
    last_ftd = reset_t = None
    dd_days: list = []
    for t in range(60, n):
        if is_dd[t]:
            dd_days.append(t)
        dd_days = [d for d in dd_days if t - d < 25]
        active = [d for d in dd_days if c[d:t + 1].max() < c[d] * (1 + 0.05 * scale) and (reset_t is None or d > reset_t)]
        cnt = len(active)
        draw = c[t] / roll_hi[t] - 1
        if mode == "up":
            if c[t] < sma50[t] and (cnt >= 6 or draw <= -0.08 * scale):
                mode, rally_low, rally_day = "corr", c[t], 0
        else:
            if np.isnan(rally_low) or c[t] < rally_low:
                rally_low, rally_day = c[t], 0
            elif rally_day == 0:
                if c[t] > c[t - 1]:
                    rally_day = 1
            else:
                rally_day += 1
                if rally_day >= 4 and chg[t] >= ftd_pct * scale / 100 and vol[t] > vol[t - 1]:
                    mode, last_ftd, reset_t = "up", t, t
            if mode == "corr" and c[t] > sma50[t] and draw >= -0.03 * scale:
                mode, reset_t = "up", t
        if mode == "corr":
            st = "조정"
        elif c[t] >= sma50[t] and cnt <= 4:
            st = "상승 확인"
        elif last_ftd is not None and reset_t == last_ftd and t - last_ftd <= 25 and c[t] < sma50[t]:
            st = "상승 시도(FTD 후)"
        else:
            st = "압력 받는 상승"
        out[t] = st
    return pd.Series(out, index=df.index)


# ─────────────────────────────── 베이스(날짜별, 스캐너와 같은 320봉 창) ───────────────────────────────
def _swing_highs(h: np.ndarray) -> np.ndarray:
    s = pd.Series(h)
    left_max = s.shift(1).rolling(LB, min_periods=LB).max().values
    right_max = s[::-1].shift(1).rolling(RB, min_periods=RB).max()[::-1].values
    with np.errstate(invalid="ignore"):
        return np.flatnonzero((h > left_max) & (h >= right_max))


def base_at(h, lo, ph, t):
    """ts.analyze_base(h[t-319:t+1], lo[...])와 같은 결과(창 안의 스윙 고점만, t-3까지 확정된 것만)."""
    w0 = max(0, t - (WIN - 1))
    if t - w0 + 1 < LB + RB + 10:
        return None
    a = np.searchsorted(ph, w0 + LB)
    b = np.searchsorted(ph, t - RB, side="right")
    cur_h, cur_bar, base_start, base_high, depths = np.nan, -1, -1, np.nan, []
    for k in ph[a:b]:
        v = h[k]
        if base_high != base_high or v > base_high:
            cur_h, cur_bar, base_start, base_high, depths = v, k, k, v, []
            continue
        span = min(k - cur_bar - 1, MAX_SPAN)
        if span <= 0:
            continue
        seg = lo[k - span:k]
        trough = np.nanmin(seg) if seg.size else np.nan
        if trough != trough:
            continue
        if v >= trough + RECOVER * (cur_h - trough):
            depths.append((cur_h - trough) / cur_h)
            depths = depths[-KEEP:]
            cur_h, cur_bar = v, k
    if cur_bar < 0:
        return None
    tail = lo[cur_bar + 1:t + 1]
    low_since = np.nanmin(tail) if tail.size and not np.all(np.isnan(tail)) else np.nan
    cur_depth = (cur_h - low_since) / cur_h if low_since == low_since else 0.0
    return cur_h, low_since, depths + [cur_depth], t - base_start


_G: dict = {}


def _base_init(H, L, POOL) -> None:
    """spawn 방식(윈도우) 작업 프로세스: 넘겨받은 배열을 _G에."""
    _G.update(H=H, L=L, POOL=POOL)


def _base_job(cols: list) -> list:
    H, L, POOL = _G["H"], _G["L"], _G["POOL"]
    out = []
    for j in cols:
        h_full, l_full = H[:, j], L[:, j]
        valid = np.flatnonzero(~np.isnan(h_full))
        if valid.size < 60:
            continue
        hc, lc = h_full[valid], l_full[valid]
        ph = _swing_highs(hc)
        days = np.flatnonzero(POOL[:, j])
        if not days.size:
            continue
        pos = np.searchsorted(valid, days)
        for t_full, tc in zip(days, pos):
            if tc >= valid.size or valid[tc] != t_full:
                continue
            r = base_at(hc, lc, ph, tc)
            if r is None:
                continue
            piv, low_since, contr, blen = r
            out.append((int(t_full), int(j), float(piv), float(low_since), bool(ts.vcp_shape_ok(contr)), int(blen),
                        float(ts.vcp_sequence(contr)[0]) if contr else np.nan, float(contr[-1]) if contr else np.nan))
    return out


# ─────────────────────────────── 후보(날짜×종목) ───────────────────────────────
def build_candidates(D: dict, market: str, sim_start: pd.Timestamp, workers: int) -> dict:
    P = D["panel"]
    raw_close = P["Close"].astype(float)
    lastv = np.array([raw_close.iloc[:, k].last_valid_index() for k in range(raw_close.shape[1])], dtype=object)
    lastv = np.array([raw_close.index.get_loc(x) if x is not None else -1 for x in lastv])
    C = raw_close.ffill(limit=3)
    H = P["High"].reindex_like(C).astype(float).fillna(C)
    L = P["Low"].reindex_like(C).astype(float).fillna(C)
    O = P["Open"].reindex_like(C).astype(float)
    V = P["Volume"].reindex_like(C).astype(float).fillna(0)
    O = O.where(O > 0).fillna(C)
    say(f"자료: {C.shape[0]:,}일 × {C.shape[1]:,}종목 ({C.index[0].date()}~{C.index[-1].date()})")
    fr = ts.tt_frames(C, H, L, 252)
    rs = (fr["rs_raw"].rank(axis=1, pct=True) * 98 + 1).round()
    if market == "us":
        liquid = (C >= 10) & (V.rolling(50).mean() >= 300_000)
    else:
        liquid = (C * V).rolling(50).mean() >= 50e8
    pool = fr["price_ok"] & (rs >= 70) & liquid & C.notna()
    if D.get("excl") is not None:
        pool = pool & ~D["excl"].reindex(C.columns).fillna(True).values[None, :]
    pool.loc[pool.index < sim_start - pd.Timedelta(days=5)] = False
    say(f"트렌드 템플릿+RS70+유동성 통과: 하루 평균 {pool.sum(axis=1)[pool.index >= sim_start].mean():.0f}종목, 총 {int(pool.values.sum()):,}건")
    _G.update(H=H.values, L=L.values, POOL=pool.values)
    cols = list(range(C.shape[1]))
    chunks = [cols[i::workers * 8] for i in range(workers * 8)]
    rows = []
    t1 = time.time()
    if workers > 1:
        if "fork" in mp.get_all_start_methods() and os.environ.get("TT_MP") != "spawn":
            ex = ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("fork"))
        else:                                          # 윈도우: fork가 없어 새 프로세스에 자료를 한 번 넘겨 줌(메모리 때문에 최대 4개)
            ex = ProcessPoolExecutor(max_workers=min(workers, 4), mp_context=mp.get_context("spawn"),
                                     initializer=_base_init, initargs=(_G["H"], _G["L"], _G["POOL"]))
        with ex:
            for part in ex.map(_base_job, chunks):
                rows += part
    else:
        for ch in chunks:
            rows += _base_job(ch)
    say(f"베이스 분석 {len(rows):,}건 ({time.time() - t1:.0f}초)")
    cand = pd.DataFrame(rows, columns=["t", "j", "pivot", "low_since", "q2", "base_len", "seq0", "lastc"])
    t, j = cand["t"].values, cand["j"].values
    Cv, Vv = C.values, V.values
    avg50p = V.shift(1).rolling(50).mean().values
    vol10 = V.shift(1).rolling(10).mean().values
    min10 = V.shift(1).rolling(10).min().values
    r10 = (H.rolling(10).max() / L.rolling(10).min() - 1).values
    r20 = (H.rolling(20).max() / L.rolling(20).min() - 1).values
    ret1m = (C / C.shift(21) - 1).values
    hi52 = fr["hi52"].values
    close = Cv[t, j]
    prev = Cv[np.maximum(t - 1, 0), j]
    with np.errstate(invalid="ignore", divide="ignore"):
        cand["close"] = close
        cand["dist"] = close / cand["pivot"].values - 1
        cand["rs"] = rs.values[t, j]
        cand["vol_today"] = Vv[t, j] / avg50p[t, j]
        cand["q3"] = (vol10[t, j] / avg50p[t, j] <= DRY) | (min10[t, j] / avg50p[t, j] <= 0.5)
        cand["pinned"] = (r10[t, j] < 0.02) | (r20[t, j] < 0.025)
        cand["surge"] = (ret1m[t, j] > 0.35) if market == "kr" else False
        cand["prox"] = np.clip(100 * (1 - (1 - close / hi52[t, j]) / 0.25), 0, 100)
        cand["crossed"] = (prev <= cand["pivot"].values) & (cand["pivot"].values < close)
    d = cand["dist"].values
    status = np.where(d > BUY_ZONE, "chase", np.where(d >= 0, "zone", np.where(d >= -NEAR_ZONE, "near", "wait")))
    cand["status"] = status
    entry = np.where(status == "zone", close, cand["pivot"].values)
    stop_nat = cand["low_since"].values * (1 - STOP_BUF)
    cap_stop, floor_stop = entry * (1 - MAX_STOP), entry * (1 - MIN_STOP)
    cand["plan_entry"] = entry
    cand["stop"] = np.minimum(np.maximum(stop_nat, cap_stop), floor_stop)
    q1 = ~(stop_nat < cap_stop)
    q4 = cand["rs"].values >= 80
    k = q1.astype(int) + cand["q2"].values.astype(int) + cand["q3"].values.astype(int) + q4.astype(int)
    grade = np.where(k == 4, "A", np.where(k == 3, "B", np.where(k == 2, "C", "D")))
    grade = np.where(cand["pinned"].values, "D", grade)
    cand["grade"] = grade
    w = ts.SCORE_WEIGHTS[market]
    setup = 100 * (q1.astype(int) + cand["q2"].values.astype(int) + cand["q3"].values.astype(int)) / 3
    cand["score"] = (w["rs"] * cand["rs"].values + w["setup"] * setup + w["prox"] * cand["prox"].values + w["fund"] * 50) / sum(w.values())
    cand["date"] = C.index[t]
    # 시장 상태(신호일 종가 기준)
    st = {k2: market_state_series(v).reindex(C.index).ffill() for k2, v in D["idx"].items()}
    if market == "us":
        keys = list(st)
        sv = np.stack([st[k2].fillna("알 수 없음").values for k2 in keys], axis=1)
        mv = np.vectorize(lambda x: MULT.get(x, 0.5))(sv)
        worst = sv[np.arange(len(sv)), mv.argmin(axis=1)]
        cand["mstate"] = worst[t]
        cand["mmult"] = mv.min(axis=1)[t]
    else:
        mk = D["mkt"].reindex(C.columns).values
        smap = {k2: s.values for k2, s in st.items()}
        ms = [smap["KOSPI" if mk[jj] == "KOSPI" else "KOSDAQ"][tt] for tt, jj in zip(t, j)]
        cand["mstate"] = ms
        cand["mmult"] = [MULT.get(s, 0.5) for s in ms]
    # 단순 시장 필터(M2): 지수 종가 > 200일선 (미국 S&P 500, 한국은 종목의 지수)
    up200 = {k2: (v["Close"] > v["Close"].rolling(200).mean()).reindex(C.index).ffill().fillna(False).values for k2, v in D["idx"].items()}
    if market == "us":
        cand["m2"] = up200["SP500"][t].astype(float)
    else:
        mk2 = D["mkt"].reindex(C.columns).values
        cand["m2"] = [float(up200["KOSPI" if mk2[jj] == "KOSPI" else "KOSDAQ"][tt]) for tt, jj in zip(t, j)]
    # ── 선정 특징(4차): Stage 1→2 신선도·이격·RS선·돌파일 강도
    sma200, sma150 = fr["sma200"], fr["sma150"]
    up200 = (sma200 > sma200.shift(21)).astype(float).where(sma200.notna())
    up150 = (sma150 > sma150.shift(21)).astype(float).where(sma150.notna())
    s12 = (up200.rolling(126, min_periods=60).min() == 0).values      # 6개월 안에 200일선이 내려가거나 평평했음 → 막 Stage 2
    s6 = (up150.rolling(63, min_periods=40).min() == 0).values        # 3개월 안에 150일선이 평평/하락 → 더 이른 Stage 2
    po = fr["price_ok"].values.astype(np.int32)
    age = np.zeros_like(po)
    for x in range(1, po.shape[0]):
        age[x] = (age[x - 1] + 1) * po[x]
    if market == "us":
        ic = D["idx"]["SP500"]["Close"].reindex(C.index).ffill().values[:, None]
        rsl = C.values / ic
    else:
        mkc = D["mkt"].reindex(C.columns).values
        ik = D["idx"]["KOSPI"]["Close"].reindex(C.index).ffill().values
        iq = D["idx"]["KOSDAQ"]["Close"].reindex(C.index).ffill().values
        rsl = C.values / np.where((mkc == "KOSPI")[None, :], ik[:, None], iq[:, None])
    rsl = pd.DataFrame(rsl, index=C.index)
    rl_hi = (rsl >= rsl.rolling(252, min_periods=200).max() * 0.995).values
    with np.errstate(invalid="ignore", divide="ignore"):
        cand["s12"] = s12[t, j]
        cand["s6"] = s6[t, j]
        cand["age"] = age[t, j]
        cand["ext"] = close / sma200.values[t, j] - 1
        cand["l52"] = close / fr["lo52"].values[t, j] - 1
        cand["rl"] = rl_hi[t, j]
        rng = (H.values[t, j] - L.values[t, j])
        cand["rng"] = np.where(rng > 0, (close - L.values[t, j]) / rng, 0.5)
    up_ = C > C.shift(1)
    dn_ = C < C.shift(1)
    upv = V.where(up_, 0.0).rolling(50, min_periods=30).sum()
    dnv = V.where(dn_, 0.0).rolling(50, min_periods=30).sum()
    udv = (upv / dnv.where(dnv > 0)).values
    liq50 = (C * V).rolling(50, min_periods=30).mean().values
    c1_ = C.shift(1)
    tc5 = (c1_.rolling(5).max() / c1_.rolling(5).min() - 1).values
    rsd = (rs - rs.shift(21)).values
    with np.errstate(invalid="ignore", divide="ignore"):
        cand["ud"] = np.nan_to_num(udv[t, j], nan=1.0)
        cand["liq"] = liq50[t, j]
        cand["tc"] = tc5[t, j]
        cand["rsd"] = np.nan_to_num(rsd[t, j], nan=0.0)
    if market == "kr":
        mk_all = D["mkt"].reindex(C.columns).values
        cand["mk"] = mk_all[j]
    else:
        cand["mk"] = "us"
    cand["sym"] = C.columns[j]
    cand = cand[(cand["date"] >= sim_start)].reset_index(drop=True)
    vc = cand["status"].value_counts().to_dict()
    say(f"후보 {len(cand):,}건 · 상태 {vc} · 돌파 {int(cand['crossed'].sum()):,}건(거래량 확인 {int((cand['crossed'] & (cand['vol_today'] >= BRK_VOL)).sum()):,})")
    ema21 = C.ewm(span=21, adjust=False).mean()
    arrays = {"O": O.values, "H": H.values, "L": L.values, "C": C.values, "V": V.values, "sma50": fr["sma50"].values, "sma150": fr["sma150"].values,
              "sma20": C.rolling(20).mean().values,
              "ema21": ema21.values, "avg50p": avg50p}
    states = {k2: s for k2, s in st.items()}
    di = C.index
    wk = pd.Series(di.isocalendar().week.values.astype(np.int64) * 10000 + di.isocalendar().year.values.astype(np.int64), index=di)
    mo = pd.Series(di.month + di.year * 100, index=di)
    reb = {"W": set(np.flatnonzero(wk.values != np.r_[wk.values[1:], -1])),
           "M": set(np.flatnonzero(mo.values != np.r_[mo.values[1:], -1]))}
    if market == "us":
        cap_day = np.array([min(CAP.get(st[k2].iloc[x] if st[k2].iloc[x] == st[k2].iloc[x] else "", 0.5) for k2 in st) for x in range(len(di))])
    else:
        cap_day = np.array([max(CAP.get(st[k2].iloc[x] if st[k2].iloc[x] == st[k2].iloc[x] else "", 0.5) for k2 in st) for x in range(len(di))])
    return {"cand": cand, "arr": arrays, "dates": C.index, "syms": C.columns, "states": states,
            "pool_daily": pool.sum(axis=1), "pool_m": pool.values, "rsraw_m": fr["rs_raw"].values.astype("float32"),
            "reb": reb, "cap_day": cap_day, "lastv": lastv,
            "cap_by": {k2: np.array([CAP.get(v if v == v else "", 0.5) for v in s.values]) for k2, s in st.items()}}


# ─────────────────────────────── 모의 매매 ───────────────────────────────
ENTRY = {"E1": "돌파+거래량 확인 → 다음 날 시가", "E2": "피벗 매수 스톱(장중 돌파 즉시)",
         "E3": "돌파+거래량 확인 → 그날 종가", "E4": "돌파(거래량 무관) → 다음 날 시가"}
EXIT = {"XA": "앱 규칙(2R 본전·+20% 절반·8주 규칙·50일선 대량 이탈)", "X50": "50일선 종가 이탈", "X21": "21일 지수이평 종가 이탈",
        "XT20": "+20% 전량 익절(8주 규칙)", "XTR": "고점 대비 −10% 종가 추적", "XH2R": "2R에 절반 익절·본전·50일선",
        "XTM": "10일 안에 +5% 못 가면 정리·50일선", "XMM": "주봉 MA of MA(20,20) 적색이면 청산(손절 없음)",
        "XMMT": "주봉 MA of MA(20,20) 초록→적색 전환 시 청산(손절 없음)",
        "XTMM": "XTM, +20% 넘으면 주봉 MA of MA 전환까지 보유", "XTMMB": "XTMM + 끌고 가기부터 본전 손절",
        "XTMM30": "XTM, +30% 넘으면 주봉 MA of MA 전환까지 보유", "X50M": "50일선, +20% 넘으면 주봉 MA of MA 전환까지 보유", "XTR20": "고점 대비 −20% 종가 추적", "X150": "150일선 종가 이탈",
        "XTM150": "10일 안에 +5% 못 가면 정리·150일선", "XTMR": "10일 안에 +5% 못 가면 정리·고점 −20%",
        "XTM20": "10일 안에 +5% 못 가면 정리·20일선", "XTM21E": "10일 안에 +5% 못 가면 정리·21일 지수이평"}
GRADES = {"A": {"A"}, "AB": {"A", "B"}, "ABC": {"A", "B", "C"}}


class Book:
    def __init__(self, start_cash: float, cb: float, cs: float):
        self.cash, self.cb, self.cs = start_cash, cb, cs
        self.pos: dict = {}
        self.trades: list = []


def _gr(cur, base):
    """전년 동기 대비 증가율. 기준이 0 이하에서 흑자 전환이면 9.99(통과), 둘 다 적자면 −9.99."""
    if cur is None or base is None:
        return None
    if base <= 0:
        return 9.99 if cur > 0 else -9.99
    return cur / base - 1


def prepare_fund(S: dict, cache: Path, market: str = "kr", es: set | None = None, first_year: int = 2015, quiet: bool = False) -> None:
    """후보마다 신호일 이전에 공시된 최신 분기 실적의 전년 동기 대비 증가율을 붙입니다(공시일 다음 날부터 사용)."""
    sys.path.insert(0, str(ROOT / "tools"))
    syms = [str(x) for x in S["syms"]]
    if market == "us":
        code = syms
    else:
        code = [x[2:] if x.startswith("D:") else x.split(".")[0] for x in syms]
    used = sorted({c["j"] for e in (es or {"E1"}) for lst in S["cbd"].get(e, {}).values() for c in lst})   # 매수 신호가 난 종목만
    if market == "us":
        import sec_hist
        hist = sec_hist.load(cache, [code[j] for j in used], show_check=not quiet)
    else:
        import dart_hist
        hist = dart_hist.load(cache, [code[j] for j in used], first_year=first_year, show_check=not quiet)
    per = {}
    for j, c in enumerate(code):
        recs = hist.get(c)
        if not recs:
            continue
        qd = {(r[1], r[2]): r for r in recs}
        rows = []
        for r in recs:
            if r[0] == "00000000":
                continue
            y, q = r[1], r[2]
            b = qd.get((y - 1, q))
            pq = (y, q - 1) if q > 1 else (y - 1, 4)
            p_, pb = qd.get(pq), qd.get((pq[0] - 1, pq[1]))
            eg = _gr(r[4], b[4] if b else None)
            sg = _gr(r[3], b[3] if b else None)
            ng = _gr(r[5], b[5] if b else None)
            egp = _gr(p_[4] if p_ else None, pb[4] if pb else None)
            if eg is None:
                continue
            avail = pd.Timestamp(r[0]) + pd.Timedelta(days=1)
            rows.append((avail, eg, -9.99 if sg is None else sg, -9.99 if ng is None else ng, -9.99 if egp is None else egp))
        if rows:
            rows.sort(key=lambda x: x[0])
            per[j] = (np.array([x[0] for x in rows], dtype="datetime64[ns]"), rows)
    dates = S["dates"].values
    n_c = n_f = 0
    seen = set()
    for e, d in S["cbd"].items():
        for t, lst in d.items():
            for c in lst:
                if id(c) in seen:
                    continue
                seen.add(id(c))
                n_c += 1
                x = per.get(c["j"])
                c["fd"] = False
                if x is None:
                    continue
                k = int(np.searchsorted(x[0], dates[t], side="right")) - 1
                if k < 0 or (dates[t] - x[0][k]) > np.timedelta64(200, "D"):
                    continue
                _, c["eg"], c["sg"], c["ng"], c["egp"] = x[1][k]
                c["fd"] = True
                n_f += 1
    say(f"실적: 종목 {len(per):,}/{len(code):,}개 자료 · 후보 신호 {n_f:,}/{n_c:,}건에 최신 분기 실적 붙음")


def prepare_sectors(S: dict, cache: Path, market: str = "kr") -> None:
    """앱의 '섹터 점유율'과 같은 방식: 날마다 후보(트렌드 템플릿+RS70+유동성 통과) 중 섹터별 종목 수를 세어 상위 섹터를 고릅니다.
    섹터는 트레이딩뷰 분류(지금 상장 종목). 상장폐지 종목은 한국거래소 업종명 → 지금 상장 종목에서 그 업종이 가장 많이 속한
    트레이딩뷰 섹터로 옮겨 붙입니다(빠뜨리면 상폐 종목이 아예 매매 대상에서 빠져 결과가 좋게 나옴)."""
    import collections
    syms = [str(x) for x in S["syms"]]
    code = [x[2:] if x.startswith("D:") else (x.split(".")[0] if market == "kr" else x) for x in syms]
    secmap = ts.load_sectors(market, cache) or {}
    tv = {c: (secmap.get(ts._sector_key(c)) or [None])[0] for c in code}
    say(f"섹터: 트레이딩뷰 분류 {sum(v is not None for v in tv.values()):,}/{len(code):,}종목")
    dl_ind = {}
    try:
        if market != "kr":
            raise RuntimeError("미국은 상장폐지 목록 없음")
        import FinanceDataReader as fdr
        dl = fdr.StockListing("KRX-DELISTING")
        dl_ind = dict(zip(dl["Symbol"].astype(str), dl["Industry"].astype(str)))
    except Exception as ex_:  # noqa: BLE001
        say(f"  상장폐지 업종 목록 실패: {ex_!r}")
    # 한국거래소 업종(상폐 목록) → 앱의 트레이딩뷰 섹터. 앞에서부터 먼저 맞는 낱말로 정함(통신장비를 통신보다 먼저)
    KW = [("통신장비", "전자·반도체"), ("반도체", "전자·반도체"), ("IT부품", "전자·반도체"), ("정보기기", "전자·반도체"), ("전기·전자", "전자·반도체"),
          ("전기전자", "전자·반도체"), ("소프트웨어", "소프트웨어·IT"), ("IT서비스", "소프트웨어·IT"), ("컴퓨터", "소프트웨어·IT"),
          ("인터넷", "소프트웨어·IT"), ("디지털", "소프트웨어·IT"), ("제약", "제약·바이오"), ("의약", "제약·바이오"), ("의료", "제약·바이오"),
          ("바이오", "제약·바이오"), ("운송장비", "자동차·내구재"), ("운수장비", "자동차·내구재"), ("자동차", "자동차·내구재"),
          ("기계", "산업재"), ("기타제조", "산업재"), ("화학", "화학·소재"), ("종이", "화학·소재"), ("비금속", "금속·광물"),
          ("금속", "금속·광물"), ("철강", "금속·광물"), ("광업", "금속·광물"), ("음식료", "필수소비재"), ("섬유", "필수소비재"),
          ("농림", "필수소비재"), ("전기·가스", "유틸리티"), ("전기가스", "유틸리티"), ("건설", "산업 서비스"), ("운송", "운송"),
          ("운수", "운송"), ("방송", "통신"), ("통신", "통신"), ("유통", "유통"), ("금융", "금융"), ("은행", "금융"), ("증권", "금융"),
          ("보험", "금융"), ("부동산", "금융"), ("오락", "소비자 서비스"), ("출판", "소비자 서비스"), ("서비스", "기업 서비스")]

    def kw_map(txt):
        txt = txt if isinstance(txt, str) else ""
        for k_, v_ in KW:
            if k_ in txt:
                return v_
        return None
    sec, filled, miss = [], 0, collections.Counter()
    for x, c in zip(syms, code):
        t_ = tv.get(c)
        if t_ is None and x.startswith("D:"):
            t_ = kw_map(dl_ind.get(c, ""))
            if t_ is None:
                miss[dl_ind.get(c, "?")] += 1
            filled += t_ is not None
        sec.append(t_ or ts.NO_SECTOR)
    n_d = sum(x.startswith("D:") for x in syms)
    say(f"  상장폐지 {n_d}종목 중 업종으로 섹터 붙임 {filled} (못 붙임 {dict(miss.most_common(6))})")
    names = sorted(set(sec))
    sid = np.array([names.index(x) for x in sec])
    S["sec_names"], S["sec_id"] = names, sid
    pool = S["pool_m"]
    onehot = np.zeros((len(syms), len(names)), dtype=np.float32)
    onehot[np.arange(len(syms)), sid] = 1
    cnt = pool.astype(np.float32) @ onehot
    base = (~np.isnan(S["arr"]["C"])).astype(np.float32) @ onehot
    un = names.index(ts.NO_SECTOR) if ts.NO_SECTOR in names else -1
    if un >= 0:
        cnt[:, un] = -1
    S["sectop"] = {}
    for K in (1, 2, 3):
        rk = np.argsort(-cnt, axis=1)[:, :K]
        m = np.zeros_like(cnt, dtype=bool)
        np.put_along_axis(m, rk, True, axis=1)
        S["sectop"][str(K)] = m & (cnt > 0)
        share = np.where(cnt > 0, cnt, 0)
        ratio = np.where((cnt >= 3) & (base > 0), (share / np.maximum(share.sum(1, keepdims=True), 1)) / (base / np.maximum(base.sum(1, keepdims=True), 1)), -1)
        rk2 = np.argsort(-ratio, axis=1)[:, :K]
        m2 = np.zeros_like(cnt, dtype=bool)
        np.put_along_axis(m2, rk2, True, axis=1)
        S["sectop"][f"{K}R"] = m2 & (ratio > 0)
    top = pd.Series([names[k] for k in np.argmax(cnt, axis=1)], index=S["dates"])
    say(f"  1위 섹터 분포(전 기간 일수): {top[top.index >= S['dates'][0]].value_counts().head(8).to_dict()}")


def _u01(i: int, j: int, seed: int) -> float:
    """(날짜, 종목, 시드)로 정해지는 0~1 난수(재현 가능)."""
    h = (i * 0x9E3779B1 ^ j * 0x85EBCA77 ^ seed * 0xC2B2AE3D) & 0xFFFFFFFF
    h ^= h >> 15
    h = (h * 0x2C1B3C6D) & 0xFFFFFFFF
    h ^= h >> 12
    h = (h * 0x297A2D39) & 0xFFFFFFFF
    h ^= h >> 15
    return h / 4294967296


def simulate(cfg: dict, S: dict, log_trades: bool = False) -> dict:
    A = S["arr"]
    O, H, L, C, V = A["O"], A["H"], A["L"], A["C"], A["V"]
    sma50, ema21, avg50p, sma150 = A["sma50"], A["ema21"], A["avg50p"], A["sma150"]
    sma20 = A.get("sma20")
    MP = cfg.get("MP", MAX_POS)
    RK = cfg.get("RK")
    LEV = float(cfg.get("LEV", 1.0))
    RISK_T = RK if RK else MAX_HEAT / MP
    HEAT_CAP = RISK_T * MP * LEV
    RISK_CAP = max(2.5, RISK_T * 1.5) * LEV
    CWM = float(cfg.get("CW") or cfg.get("CWM", 1.0))   # 한 종목 한도 배수(CW2 = 코스피 40%·코스닥 25%)
    WP, RANK, MB = cfg.get("WP", False), cfg.get("RANK", "S"), cfg.get("MB", 0)
    IDLE = cfg.get("IDLE")
    SEL = sel_fn(cfg.get("SEL", ""))
    DDM, MX = cfg.get("DD", ""), cfg.get("MX", 0)
    TD, TP, RG, CX = int(cfg.get("TD", 10)), float(cfg.get("TP", 0.05)), cfg.get("RG", ""), float(cfg.get("CX", 0.0))
    lastv = S["lastv"]
    NOM = bool(cfg.get("NOM", 0))           # 신용 없이: 총 투자 비중 100% 이내, 빌리지 않음
    BX = float(cfg.get("BX", 0) or 0)       # 실제 신용 한도(총 투자 비중 상한, 예: 1.5 = 자산의 150%까지) — NOM보다 우선
    BORROW = (BX - 1) if BX else (0.0 if NOM else (LEV - 1))
    GROSS = BX if BX else (1.0 if NOM else LEV)
    eq_peak, eq_hist = S["start_cash"], []
    PLAN = bool(cfg.get("PLAN"))           # 실거래용: 마지막 날 상태와 다음 거래일 주문 계획을 함께 돌려줌
    SC_ = cfg.get("SC", "")                # 섹터 점유율 상위 K개 섹터만 매수: '2'(종목 수), '2R'(평소 대비 쏠림)
    LMs = cfg.get("LM", "")                # 지정가 매수: 피벗×(1+x%) 또는 C(신호일 종가)
    LM_ = None if not LMs else ("C" if LMs == "C" else float(LMs) / 100)
    MSs = cfg.get("MS", "")                # 무작위 미체결 비율 'xx' 또는 'xx_s'(시드)
    MS_ = float(MSs.split("_")[0]) / 100 if MSs else 0.0
    MS_SEED = int(MSs.split("_")[1]) if MSs and "_" in MSs else 1
    BE = cfg.get("BE", "")                  # 본절 손절: 'BE10'(장중 고가 +10%), 'BE1.5R'(+1.5R), 끝에 C = 종가 기준, + = 본절+0.5%(비용 몫)
    if BE:
        _b = BE[2:].rstrip("+C")
        BE_R, BE_THR = _b.endswith("R"), float(_b.rstrip("R"))
        BE_C, BE_BUF = "C" in BE, (0.005 if "+" in BE else 0.0)

        def be_hit(p_, px_):
            return px_ >= (p_["avg"] + BE_THR * p_["R0"] if BE_R else p_["avg"] * (1 + BE_THR / 100))
    YB = cfg.get("YB", "")                  # 연간 손실 한도: 올해 수익이 −x% 밑이면 새 진입 크기 줄임(H 절반, Q 4분의 1, S 멈춤), 1월에 초기화
    yb_thr = float(YB[:-1]) / 100 if YB else 0.0
    yb_mult = {"H": 0.5, "Q": 0.25, "S": 0.0}.get(YB[-1:], 1.0) if YB else 1.0
    yr_eq0 = S["start_cash"]
    if MX:
        if S.get("mkt_of") is not None:
            capj = [S["cap_by"]["KOSPI" if mk_ == "KOSPI" else "KOSDAQ"] for mk_ in S["mkt_of"]]
        else:
            capj = None
    if IDLE:
        nm, _, md = IDLE.partition("~")
        ia_r, ia_up = S["ia_ret"][nm], S["ia_up"][nm]
    fin_m, fin_e = S["fin_m"], S["fin_e"]

    def w_idle(t):
        if md == "":
            return 1.0
        up = bool(ia_up[t])
        if md == "T":
            return 1.0 if up else 0.0
        if md == "H":
            return 1.0 if up else -1.0
        if md == "2T":
            return 2.0 if up else 0.0
        return 1.0
    dates = S["dates"]
    n = len(dates)
    E, X, M, P, G = cfg["E"], cfg["X"], cfg["M"], cfg["P"], GRADES[cfg["G"]]
    cand_by_day = S["cbd"][E]
    E1LIKE = E in ("E1", "E4") or E.startswith("W") or E.startswith("E1W")
    i0 = S["i0"]
    bk = Book(S["start_cash"], S["cb"] + (0.0005 if IDLE else 0.0) + CX, S["cs"] + (0.0005 if IDLE else 0.0) + CX)
    w_prev = 0.0
    eq_curve = np.full(n, np.nan)
    eq_prev = bk.cash
    pending_exit: dict = {}
    exposure_days = 0
    expo_max, expo_over = 0.0, 0

    def px(a, i, j):
        x = a[i, j]
        return C[i, j] if x != x else x

    def sell(j, i, price, qty, reason):
        p = bk.pos[j]
        qty = min(qty, p["qty"])
        bk.cash += qty * price * (1 - bk.cs)
        p["realized"] += qty * (price * (1 - bk.cs))
        p["qty"] -= qty
        p["sold"] += qty
        if p["qty"] <= 0:
            cost = p["cost"]
            ret = p["realized"] / cost - 1 if cost > 0 else 0.0
            R0 = p["R0"]
            rmult = (p["realized"] - cost) / (p["bought"] * R0) if R0 > 0 and p["bought"] > 0 else np.nan
            bk.trades.append({"sym": str(S["syms"][j]), "in": str(dates[p["i_in"]].date()), "out": str(dates[i].date()),
                              "days": int(i - p["i_in"]), "ret": float(ret), "r": float(rmult), "why": reason, "g": p["g"],
                              "e": round(float(p["avg"]), 4), "x": round(float(price), 4), "stop0": round(float(p["stop0"]), 4)}
                             if log_trades else {"ret": float(ret), "r": float(rmult), "days": int(i - p["i_in"]), "why": reason})
            del bk.pos[j]
            pending_exit.pop(j, None)

    def buy(j, i, price, qty):
        p = bk.pos[j]
        cost = qty * price * (1 + bk.cb)
        bk.cash -= cost
        p["cost"] += cost
        p["avg"] = (p["avg"] * p["qty"] + price * qty) / (p["qty"] + qty)
        p["qty"] += qty
        p["bought"] += qty

    def ddm_parts(i, rg_ok):
        """새 진입 크기 배수의 구성(낙폭 관리·연간 손실 한도·돌파 성공률). i = 진입하는 날."""
        parts = {}
        if DDM in ("DD1", "DD4"):
            dd_ = eq_prev / eq_peak - 1
            parts[DDM] = 1.0 if dd_ > -0.08 else (0.5 if dd_ > -0.15 else 0.25)
            if DDM == "DD4" and len(eq_hist) >= 50 and eq_prev < sum(eq_hist[-50:]) / 50:
                parts[DDM] *= 0.5
        elif DDM == "DD2" and len(eq_hist) >= 50:
            parts[DDM] = 0.5 if eq_prev < sum(eq_hist[-50:]) / 50 else 1.0
        elif DDM == "DD3" and len(eq_hist) >= 50:
            parts[DDM] = 0.0 if eq_prev < sum(eq_hist[-50:]) / 50 else 1.0
        elif DDM == "DDT" and len(bk.trades) >= 5:
            parts[DDM] = 0.5 if sum(t_["ret"] for t_ in bk.trades[-10:]) < 0 else 1.0
        elif DDM in ("DDTE", "DDTV"):
            # DDT + 자산 곡선 100일 평균 아래면 절반(DDTE) / + 최근 20일 변동성이 연 20% 넘으면 그만큼 축소(DDTV)
            m_ = 0.5 if (len(bk.trades) >= 5 and sum(t_["ret"] for t_ in bk.trades[-10:]) < 0) else 1.0
            if DDM == "DDTE" and len(eq_hist) >= 100 and eq_prev < sum(eq_hist[-100:]) / 100:
                m_ *= 0.5
            if DDM == "DDTV" and len(eq_hist) >= 21:
                e_ = np.array(eq_hist[-21:], dtype=float)
                vol_ = float(np.std(np.diff(e_) / e_[:-1]) * np.sqrt(252))
                if vol_ > 0.20:
                    m_ *= max(0.25, 0.20 / vol_)
            parts[DDM] = m_
        elif DDM == "DDP":
            # 좋을 때만 크게: 최근 10건 손익 합과 자산 50일 평균으로 차가움 0.25 · 보통 0.5 · 뜨거움 1.0
            r10 = sum(t_["ret"] for t_ in bk.trades[-10:]) if len(bk.trades) >= 5 else 0.0
            up_ = len(eq_hist) < 50 or eq_prev >= sum(eq_hist[-50:]) / 50
            parts[DDM] = 0.25 if (r10 < 0 or not up_) else (1.0 if r10 >= 0.30 else 0.5)
        if YB:
            parts["YB"] = yb_mult if eq_prev / yr_eq0 - 1 < -yb_thr else 1.0
        if RG and rg_ok:
            if RG == "BR":
                parts[RG] = S["br"][i - 1]
            elif RG == "BS1":
                parts[RG] = 0.0 if S["bs"][i - 1] < 0.5 else 1.0
            elif RG == "BS2":
                parts[RG] = 0.5 if S["bs"][i - 1] < 0.5 else 1.0
        return parts

    def ddm_now(i, rg_ok):
        m_ = 1.0
        for v_ in ddm_parts(i, rg_ok).values():
            m_ *= v_
        return m_

    for i in range(i0, n):
        # 0) 밤사이: 쉬는 현금은 여유 자산 수익(어제 종가 기준 비중), 빌린 돈엔 이자
        if i > i0:
            if IDLE and bk.cash > 0:
                w = w_idle(i - 1)
                r = ia_r[i]
                eff = w * r - (max(w, 1.0) - 1.0) * fin_e[i] / 252 - ((0.009 / 252) if (w > 1 or w < 0) else 0.0)
                if w != w_prev:
                    eff -= 0.001 * abs(w - w_prev)
                bk.cash *= 1 + eff
                w_prev = w
            elif bk.cash < 0:
                bk.cash *= 1 + fin_m[i] / 252
        # 1) 시가: 시세가 끝난 종목(상장폐지) 정리 → 어제 종가로 정한 규칙 매도
        for j in list(bk.pos):
            if i > lastv[j]:
                sell(j, i, C[lastv[j], j], bk.pos[j]["qty"], "상장폐지")
        for j in list(pending_exit):
            if j in bk.pos:
                why, frac = pending_exit.pop(j)
                q = bk.pos[j]["qty"] if frac >= 1 else max(1, int(bk.pos[j]["qty"] * frac))
                sell(j, i, px(O, i, j), q, why)
        # 2) 새 진입(어제 신호 → 오늘 시가/장중, 또는 오늘 신호 → 오늘 종가)
        sig_i = i if E == "E3" else i - 1
        cands = cand_by_day.get(sig_i, ())
        if i == i0 and S.get("fresh_i0"):
            cands = ()                                # 실거래: 시작일 종가에 빈 계좌로 출발(그날 진입 없음)
        if cands and RANK == "RS":
            cands = sorted(cands, key=lambda c: -c["rs"])
        elif cands and RANK == "T":
            cands = sorted(cands, key=lambda c: c["lastc"])
        elif cands and RANK == "UD":
            cands = sorted(cands, key=lambda c: -c["ud"])
        if i > i0 and dates[i].year != dates[i - 1].year:
            yr_eq0 = eq_prev
        ddm = ddm_now(i, i > i0)
        if ddm <= 0:
            cands = ()
        if cands:
            heat = sum(max(0.0, (p["avg"] - p["stop"])) * p["qty"] for p in bk.pos.values()) / eq_prev * 100
            invested = sum(p["qty"] * (C[i - 1, jj] if C[i - 1, jj] == C[i - 1, jj] else p["avg"]) for jj, p in bk.pos.items())
            for c in cands:
                if len(bk.pos) >= MP:
                    break
                j = c["j"]
                if j in bk.pos or c["g"] not in G or (SEL and not SEL(c)) or i > lastv[j]:
                    continue
                if M == "2":
                    mm = capf = c["m2"]
                elif M:
                    mm, capf = c["mm"], c["cap"]
                else:
                    mm = capf = 1.0
                if mm <= 0:
                    continue
                if SC_ and not S["sectop"][SC_][i - 1, S["sec_id"][j]]:
                    continue                          # 어제 기준 섹터 점유율 상위 섹터가 아니면 매수 안 함
                o = px(O, i, j)
                if MS_ and _u01(i, j, MS_SEED) < MS_:
                    continue                          # 주문이 체결되지 않았다고 가정(무작위, 재현 가능)
                if E1LIKE and LM_ is not None:
                    lim = C[i - 1, j] if LM_ == "C" else c["piv"] * (1 + LM_)
                    if lim != lim:
                        continue
                    if o <= lim:
                        fill = o                      # 시가가 지정가 이하 → 시가 체결
                    elif L[i, j] <= lim:
                        fill = lim                    # 장중에 내려와 지정가 체결
                    else:
                        continue                      # 미체결
                    if fill <= c["stop"]:
                        continue
                elif E1LIKE:
                    if not (o <= c["piv"] * (1 + BUY_ZONE)) or o <= c["stop"]:
                        continue
                    fill = o
                elif E == "E2":
                    if not (H[i, j] >= c["piv"]) or o > c["piv"] * (1 + BUY_ZONE):
                        continue
                    fill = max(o, c["piv"])
                else:
                    fill = C[i, j]
                stop = c["stop"] if cfg.get("S", "V") == "V" else fill * (1 - (0.08 if cfg["S"] == "F8" else 0.12))
                if fill <= stop:
                    continue
                risk_pct = min(RISK_T * mm * GRADE_MULT[c["g"]] * LEV * (1.5 if MB and c["mm"] >= 1.0 else 1.0), RISK_CAP) * ddm
                ref = c["ent"]
                if P:
                    avg = ref * (0.5 + 0.3 * 1.025 + 0.2 * 1.05)
                    avg = max(avg, fill)
                else:
                    avg = fill
                per = avg - stop
                if per <= 0:
                    continue
                nsh = math.floor(eq_prev * risk_pct / 100 / per)
                nsh = min(nsh, math.floor(eq_prev * c["capw"] * CWM / 100 / avg))
                room = eq_prev * capf * GROSS - invested
                nsh = min(nsh, math.floor(max(room, 0) / avg))
                new_heat = nsh * per / eq_prev * 100
                if heat + new_heat > HEAT_CAP:
                    nsh = math.floor((HEAT_CAP - heat) / 100 * eq_prev / per)
                first = int(round(nsh * 0.5)) if P else nsh
                first = min(first, math.floor((bk.cash + BORROW * eq_prev) / (fill * (1 + bk.cb))))
                if first <= 0:
                    continue
                bk.pos[j] = {"qty": 0, "avg": 0.0, "cost": 0.0, "realized": 0.0, "sold": 0, "bought": 0, "i_in": i,
                             "stop": stop, "stop0": stop, "R0": fill - stop, "ref": ref, "plan": nsh, "g": c["g"],
                             "adds": [(int(round(nsh * 0.3)), ref * 1.025), (nsh - int(round(nsh * 0.5)) - int(round(nsh * 0.3)), ref * 1.05)] if P else [],
                             "peak": fill, "half": False, "eight": False, "be": False, "fill0": fill,
                             "wadds": [(max(1, int(round(nsh * 0.5))), fill * 1.10), (max(1, int(round(nsh * 0.5))), fill * 1.20)] if WP else [],
                             "wcap": c["capw"] * CWM}
                buy(j, i, fill, first)
                heat += first * (fill - stop) / eq_prev * 100
                invested += first * fill
        # 3) 장중: 손절 → 분할 추가 매수 → 목표가
        for j in list(bk.pos):
            p = bk.pos[j]
            if E == "E3" and p["i_in"] == i:
                continue                      # 종가에 산 날은 그날 장중 움직임이 이미 지나감
            o, h, lo_ = px(O, i, j), H[i, j], L[i, j]
            if lo_ != lo_:
                continue
            if lo_ <= p["stop"] and X not in ("XMM", "XMMT"):
                sell(j, i, min(o, p["stop"]) if p["i_in"] < i else p["stop"], p["qty"], "손절" if not p["be"] else "본전 손절")
                continue
            if p["adds"] and i - p["i_in"] <= 15:
                keep = []
                for q, lvl in p["adds"]:
                    if q > 0 and h >= lvl:
                        f = max(o, lvl)
                        q = min(q, math.floor((bk.cash + BORROW * eq_prev) / (f * (1 + bk.cb))))
                        if q > 0:
                            buy(j, i, f, q)
                    elif q > 0:
                        keep.append((q, lvl))
                p["adds"] = keep
            elif p["adds"]:
                p["adds"] = []
            if p["wadds"] and p["i_in"] < i:
                keep = []
                for q, lvl in p["wadds"]:
                    if h >= lvl:
                        f = max(o, lvl)
                        lim = math.floor(eq_prev * p["wcap"] * LEV / 100 / f) - p["qty"]
                        q = min(q, lim, math.floor((bk.cash + BORROW * eq_prev) / (f * (1 + bk.cb))))
                        if q > 0:
                            buy(j, i, f, q)
                            if WP != 2:
                                p["stop"] = max(p["stop"], p["fill0"])   # W2: 손절선을 올리지 않고 추가만
                    else:
                        keep.append((q, lvl))
                p["wadds"] = keep
            avg = p["avg"]
            if X in ("XT20", "XA") and not p["half"]:
                tgt = avg * 1.20
                if h >= tgt:
                    if i - p["i_in"] <= 15:
                        p["eight"] = True            # 3주 안에 +20%: 8주 보유(목표가 무시)
                    if not p["eight"] or i - p["i_in"] > 40:
                        f = max(o, tgt) if p["i_in"] < i else tgt
                        if X == "XT20":
                            sell(j, i, f, p["qty"], "+20% 익절")
                            continue
                        sell(j, i, f, max(1, p["qty"] // 2), "+20% 절반 익절")
                        if j not in bk.pos:
                            continue
                        p["half"] = True
            if X == "XTMB" and not p["be"] and h >= avg * 1.10:
                p["stop"], p["be"] = max(p["stop"], avg), True
            if BE and not BE_C and not p["be"] and be_hit(p, h):      # 오늘 고가로 판단 → 내일부터 본절(오늘 저가는 이미 위에서 봄)
                p["stop"], p["be"] = max(p["stop"], avg * (1 + BE_BUF)), True
            if X == "XTMP" and not p["half"]:
                tgt = avg * 1.20
                if h >= tgt:
                    f = max(o, tgt) if p["i_in"] < i else tgt
                    sell(j, i, f, max(1, p["qty"] // 3), "+20% 3분의 1 익절")
                    if j not in bk.pos:
                        continue
                    p["half"] = True
            if X == "XH2R" and not p["half"]:
                tgt = avg + 2 * p["R0"]
                if h >= tgt:
                    f = max(o, tgt) if p["i_in"] < i else tgt
                    sell(j, i, f, max(1, p["qty"] // 2), "2R 절반 익절")
                    if j not in bk.pos:
                        continue
                    p["half"] = True
                    p["stop"], p["be"] = max(p["stop"], avg), True
        # 4) 종가: 규칙 매도 판단(다음 날 시가), 추적값 갱신
        for j, p in bk.pos.items():
            c_ = C[i, j]
            if c_ != c_:
                continue
            p["peak"] = max(p["peak"], c_)
            avg = p["avg"]
            why = None
            if BE and BE_C and not p["be"] and be_hit(p, c_):
                p["stop"], p["be"] = max(p["stop"], avg * (1 + BE_BUF)), True
            if X == "XA":
                if not p["be"] and c_ >= avg + 2 * p["R0"]:
                    p["stop"], p["be"] = max(p["stop"], avg), True
                hold8 = p["eight"] and i - p["i_in"] <= 40
                if not hold8 and c_ < sma50[i, j] and V[i, j] >= BRK_VOL * avg50p[i, j]:
                    why = "50일선 대량 이탈"
            elif X == "X50" or X == "XH2R":
                if c_ < sma50[i, j]:
                    why = "50일선 이탈"
            elif X == "XT20":
                if not (p["eight"] and i - p["i_in"] <= 40) and c_ < sma50[i, j]:
                    why = "50일선 이탈"
            elif X == "X21":
                if c_ < ema21[i, j]:
                    why = "21일선 이탈"
            elif X == "XTR":
                if c_ < p["peak"] * 0.90:
                    why = "고점 −10%"
            elif X == "XTR20":
                if c_ < p["peak"] * 0.80:
                    why = "고점 −20%"
            elif X == "X150":
                if c_ < sma150[i, j]:
                    why = "150일선 이탈"
            elif X in ("XTMM", "XTMMB", "XTMM30", "X50M"):
                thr_ = 1.30 if X == "XTMM30" else 1.20
                if not p.get("run") and p["peak"] >= avg * thr_:
                    p["run"] = True                     # 끌고 가기 시작: 50일선·시간 손절 끔
                    if X == "XTMMB":
                        p["stop"], p["be"] = max(p["stop"], avg), True
                if p.get("run"):
                    cd_ = A["mmc"][i, j]
                    if cd_ == 0:
                        p["mmg"] = True
                    elif cd_ == 1 and p.get("mmg"):
                        why = "주봉 MA of MA 적색(수익 후)"
                elif X != "X50M" and i - p["i_in"] == TD and c_ < avg * (1 + TP):
                    why = "10일 시간 손절"
                elif c_ < sma50[i, j]:
                    why = "50일선 이탈"
            elif X in ("XMM", "XMMT"):
                cd_ = A["mmc"][i, j]
                if cd_ == 0:
                    p["mmg"] = True
                elif cd_ == 1 and (X == "XMM" or p.get("mmg")):
                    why = "주봉 MA of MA 적색"
            elif X in ("XTM", "XTM150", "XTMR", "XTME", "XTMB", "XTMP", "XTM20", "XTM21E"):
                if i - p["i_in"] == TD and c_ < avg * (1 + TP):
                    why = "10일 시간 손절"
                elif X in ("XTM", "XTMB", "XTMP") and c_ < sma50[i, j]:
                    why = "50일선 이탈"
                elif X == "XTME" and ((p["peak"] >= avg * 1.25 and c_ < ema21[i, j]) or c_ < sma50[i, j]):
                    why = "21일선 이탈(수익 후)" if c_ >= sma50[i, j] else "50일선 이탈"
                elif X == "XTM150" and c_ < sma150[i, j]:
                    why = "150일선 이탈"
                elif X == "XTM20" and c_ < sma20[i, j]:
                    why = "20일선 이탈"
                elif X == "XTM21E" and c_ < ema21[i, j]:
                    why = "21일 지수이평 이탈"
                elif X == "XTMR" and c_ < p["peak"] * 0.80:
                    why = "고점 −20%"
            if MX and not why:
                cj = S["cap_day"][i] if capj is None else capj[j][i]
                if cj <= 0:
                    why = "시장 조정 청산"
            if why and (i < n - 1 or PLAN):
                pending_exit[j] = (why, 1.0)
        mv = sum(p["qty"] * C[i, jj] for jj, p in bk.pos.items() if C[i, jj] == C[i, jj])
        eq = bk.cash + mv
        if bk.pos:
            exposure_days += mv / eq if eq > 0 else 0
            if eq > 0:
                ex_t = mv / eq
                expo_max = max(expo_max, ex_t)
                expo_over += ex_t > 1.0
        if eq <= 0:
            eq_curve[i:] = 1e-6
            bk.pos.clear()
            break
        eq_curve[i] = eq
        eq_prev = eq
        eq_peak = max(eq_peak, eq)
        eq_hist.append(eq)
    plan = None
    if PLAN:
        plan = _next_day_plan(cfg, S, bk, pending_exit, eq_prev, ddm_parts, yr_eq0, i0, n, CWM, NOM, LEV, RISK_T, RISK_CAP, HEAT_CAP, MP, G, M, MB)
    for j in list(bk.pos):        # 마지막 날 종가로 정리(성과 계산용)
        sell(j, n - 1, C[n - 1, j], bk.pos[j]["qty"], "기간 끝")
    return {"eq": eq_curve, "trades": bk.trades, "exposure": exposure_days / max(1, n - i0),
            "expo_max": expo_max, "expo_over": expo_over / max(1, n - i0), "plan": plan}


def _next_day_plan(cfg, S, bk, pending_exit, eq_prev, ddm_parts, yr_eq0, i0, n, CWM, NOM, LEV, RISK_T, RISK_CAP, HEAT_CAP, MP, G, M, MB) -> dict:
    """마지막 거래일 종가 기준 장부 상태와 다음 거래일 주문 계획(E1 돌파 매수·규칙 매도).
    비중은 이 전략 몫(슬리브) 평가액 대비 %라서 실제 계좌 금액과 무관합니다."""
    SEL = sel_fn(cfg.get("SEL", ""))
    A = S["arr"]
    C, sma50 = A["C"], A["sma50"]
    dates, syms = S["dates"], S["syms"]
    last = n - 1
    TD = int(cfg.get("TD", 10))

    def cl(j):
        x = C[last, j]
        return float(x) if x == x else float("nan")
    pos = []
    for j, p in bk.pos.items():
        held = last - p["i_in"]
        c_ = cl(j)
        pos.append({"sym": str(syms[j]), "qty": int(p["qty"]), "avg": round(float(p["avg"]), 2), "stop": round(float(p["stop"]), 2),
                    "in": str(dates[p["i_in"]].date()), "held": int(held), "close": c_, "sma50": round(float(sma50[last, j]), 2),
                    "w": round(p["qty"] * c_ / eq_prev * 100, 2), "ret": round((c_ / p["avg"] - 1) * 100, 2),
                    "tstop_in": int(TD - held) if held < TD else None, "exit": pending_exit.get(j, (None,))[0], "g": p["g"]})
    # 다음 거래일 새 진입: 시뮬레이션의 2) 단계와 같은 규칙(시가 매도 뒤 남는 자리·크기 배수·한도)
    nd = S.get("next_date")
    yr0 = eq_prev if (nd is not None and last >= 0 and pd.Timestamp(nd).year != dates[last].year) else yr_eq0
    # 시뮬레이션에선 시가 매도가 진입보다 먼저라 그 매매도 '최근 10번'에 들어감 → 오늘 종가로 추정해 넣고 계산
    est = []
    for j in pending_exit:
        p = bk.pos.get(j)
        if p and cl(j) == cl(j) and p["cost"] > 0:
            est.append({"ret": (p["realized"] + p["qty"] * cl(j) * (1 - bk.cs)) / p["cost"] - 1})
    bk.trades.extend(est)
    try:
        parts = ddm_parts(n, last >= 0)
    finally:
        del bk.trades[len(bk.trades) - len(est):]
    if "YB" in parts:
        yb = cfg.get("YB", "")
        parts["YB"] = ({"H": 0.5, "Q": 0.25, "S": 0.0}.get(yb[-1:], 1.0)
                       if eq_prev / yr0 - 1 < -float(yb[:-1]) / 100 else 1.0)
    ddm = 1.0
    for v_ in parts.values():
        ddm *= v_
    stay = {j: p for j, p in bk.pos.items() if j not in pending_exit}
    heat = sum(max(0.0, (p["avg"] - p["stop"])) * p["qty"] for p in stay.values()) / eq_prev * 100
    invested = sum(p["qty"] * (C[last, j] if C[last, j] == C[last, j] else p["avg"]) for j, p in stay.items())
    cash = bk.cash + sum(bk.pos[j]["qty"] * cl(j) * (1 - bk.cs) for j in pending_exit if j in bk.pos and cl(j) == cl(j))
    BORROW = 0.0 if NOM else (LEV - 1)
    slots = MP - len(stay)
    orders, backups, skipped = [], [], []
    N_BACKUP = 3

    def size(c, st):
        """시뮬레이션과 같은 크기 규칙(체결가 대신 지정가로 계산 = 보수적). st = (heat, invested, cash)."""
        heat, invested, cash = st
        mm, capf = (c["mm"], c["cap"]) if M else (1.0, 1.0)
        lim = c["piv"] * (1 + BUY_ZONE)
        per = lim - c["stop"]
        if per <= 0:
            return None
        risk_pct = min(RISK_T * mm * GRADE_MULT[c["g"]] * LEV * (1.5 if MB and c["mm"] >= 1.0 else 1.0), RISK_CAP) * ddm
        val = eq_prev * risk_pct / 100 / per * lim
        val = min(val, eq_prev * c["capw"] * CWM / 100)                 # 한 종목 한도(코스피 20%, 코스닥 12.5%)
        val = min(val, max(eq_prev * capf * (1.0 if NOM else LEV) - invested, 0.0))
        if heat + val / lim * per / eq_prev * 100 > HEAT_CAP:
            val = max(0.0, (HEAT_CAP - heat) / 100 * eq_prev / per * lim)
        val = min(val, max(cash + BORROW * eq_prev, 0.0) / (1 + bk.cb))
        if val <= 0:
            return None
        o = {"sym": str(syms[c["j"]]), "g": c["g"], "piv": round(c["piv"], 2), "limit": round(lim, 2), "stop": round(c["stop"], 2),
             "stop_pct": round((1 - c["stop"] / lim) * 100, 2), "w": round(val / eq_prev * 100, 2), "risk": round(risk_pct, 3),
             "close": cl(c["j"]), "mk": c.get("mk", "")}
        return o, (heat + val / lim * per / eq_prev * 100, invested + val, cash - val * (1 + bk.cb))
    st = (heat, invested, cash)
    hist = [st]
    cands = S["cbd"][cfg["E"]].get(last, ()) if ddm > 0 else ()
    for c in cands:
        sym = str(syms[c["j"]])
        if c["j"] in stay:
            continue
        if c["g"] not in G:
            skipped.append((sym, f"{c['g']}등급"))
            continue
        if SEL and not SEL(c):                      # 시뮬레이션과 같은 고르기 규칙(예: EN0 = 최근 분기 영업이익 감소 제외)
            skipped.append((sym, "실적 조건"))
            continue
        if (c["mm"] if M else 1.0) <= 0:
            skipped.append((sym, "시장 조정"))
            continue
        if len(orders) < slots:
            r_ = size(c, st)
            if r_ is None:
                skipped.append((sym, "한도 소진"))
                continue
            orders.append(r_[0])
            st = r_[1]
            hist.append(st)
        elif slots > 0 and len(backups) < N_BACKUP:
            # 예비: 앞 주문 하나가 안 사졌을 때(시가 > 지정가) 시뮬레이션은 다음 신호를 삼 → 그 경우의 크기
            r_ = size(c, hist[-2] if len(hist) >= 2 else hist[-1])
            if r_ is not None:
                backups.append(r_[0])
        else:
            skipped.append((sym, "자리 없음(최대 종목 수)"))
    yr_ret = eq_prev / yr0 - 1
    last10 = [t_["ret"] for t_ in bk.trades[-10:]]
    return {"asof": str(dates[last].date()) if last >= 0 else None, "next": str(pd.Timestamp(nd).date()) if nd is not None else None,
            "eq": float(eq_prev), "cash_w": round(bk.cash / eq_prev * 100, 2), "positions": pos, "orders": orders, "backups": backups, "skipped": skipped,
            "ddm": round(ddm, 4), "ddm_parts": {k: round(float(v), 4) for k, v in parts.items()}, "slots": int(slots),
            "ytd": round(yr_ret * 100, 2), "last10": round(sum(last10) * 100, 2), "n_trades": len(bk.trades),
            "bs": round(float(S["bs"][last]), 3) if last >= 0 else None, "trades": bk.trades[-20:]}


def simulate_rot(cfg: dict, S: dict, log_trades: bool = False) -> dict:
    """같은 선정(트렌드 템플릿+RS70+유동성)에서 RS 원점수 상위 N개를 동일 비중으로 들고, 주(W)·월(M) 마지막 거래일
    종가에 다시 골라 다음 날 시가에 바꿉니다. 이미 든 종목은 편입 조건을 지키고 순위가 B×N 안이면 유지(회전 줄이기).
    M: 시장 상태별 총 비중 상한(조정이면 전부 현금). SL: 매수가 대비 손절 %(0 = 없음, 장중 손절가)."""
    A = S["arr"]
    O, L, C = A["O"], A["L"], A["C"]
    POOL, RR = S["pool_m"], S["rsraw_m"]
    dates, i0 = S["dates"], S["i0"]
    n = len(dates)
    N, M, SL, B = cfg["N"], cfg["M"], cfg["SL"], cfg["B"]
    reb = S["reb"][cfg["F"]]
    cash, cb, cs = S["start_cash"], S["cb"], S["cs"]
    pos: dict = {}
    trades: list = []
    eq_curve = np.full(n, np.nan)
    target = None
    tcap = 1.0
    exposure = 0.0

    def px(a, i, j):
        x = a[i, j]
        return C[i, j] if x != x else x

    def sell(j, i, price, why):
        nonlocal cash
        p = pos.pop(j)
        cash += p["qty"] * price * (1 - cs)
        ret = p["qty"] * price * (1 - cs) / p["cost"] - 1
        trades.append({"sym": str(S["syms"][j]), "in": str(dates[p["i_in"]].date()), "out": str(dates[i].date()),
                       "days": int(i - p["i_in"]), "ret": float(ret), "r": np.nan, "why": why, "e": round(float(p["e"]), 4),
                       "x": round(float(price), 4)} if log_trades else
                      {"in": str(dates[p["i_in"]].date()), "ret": float(ret), "r": np.nan, "days": int(i - p["i_in"]), "why": why})

    for i in range(i0, n):
        if target is not None:
            for j in list(pos):
                if j not in target:
                    sell(j, i, px(O, i, j), "리밸런스 제외")
            eqo = cash + sum(p["qty"] * px(O, i, j) for j, p in pos.items())
            w = eqo * tcap / N
            for j in target:
                if j in pos:
                    continue
                o = px(O, i, j)
                if not (o > 0):
                    continue
                q = min(math.floor(w / o), math.floor(cash / (o * (1 + cb))))
                if q <= 0:
                    continue
                cash -= q * o * (1 + cb)
                pos[j] = {"qty": q, "e": o, "cost": q * o * (1 + cb), "i_in": i, "stop": o * (1 - SL / 100) if SL else -1}
            target = None
        if SL:
            for j in list(pos):
                p = pos[j]
                lo_ = L[i, j]
                if lo_ == lo_ and lo_ <= p["stop"]:
                    sell(j, i, min(px(O, i, j), p["stop"]) if p["i_in"] < i else p["stop"], "손절")
        if i in reb and i < n - 1:
            capf = S["cap_day"][i] if M else 1.0
            if capf <= 0:
                target = []
            else:
                mem = np.flatnonzero(POOL[i])
                if mem.size:
                    order = mem[np.argsort(-RR[i, mem], kind="stable")]
                    within = set(order[:B * N].tolist())
                    keep = [j for j in pos if j in within]
                    new = [int(j) for j in order if j not in pos][:max(0, N - len(keep))]
                    target = keep + new
                else:
                    target = []
            tcap = capf
        mv = sum(p["qty"] * C[i, j] for j, p in pos.items() if C[i, j] == C[i, j])
        eq = cash + mv
        exposure += mv / eq if eq > 0 else 0
        eq_curve[i] = eq
    for j in list(pos):
        sell(j, n - 1, C[n - 1, j], "기간 끝")
    return {"eq": eq_curve, "trades": trades, "exposure": exposure / max(1, n - i0)}


def prepare_mr(S: dict) -> None:
    """단기 되돌림 매매용 지표: RSI(2)(와일더), 5·10·200일선, 3일 수익률, 50일 평균 거래대금."""
    A = S["arr"]
    Cd = pd.DataFrame(A["C"])
    dlt = Cd.diff()
    au = dlt.clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
    ad = (-dlt).clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
    tot = au + ad
    rsi = (100 * au / tot.where(tot > 0)).fillna(50.0)
    S["mr"] = {"rsi2": rsi.values.astype("float32"), "sma5": Cd.rolling(5).mean().values.astype("float32"),
               "sma10": Cd.rolling(10).mean().values.astype("float32"),
               "sma200": Cd.rolling(200, min_periods=200).mean().values.astype("float32"),
               "r3": (Cd / Cd.shift(3) - 1).values.astype("float32"),
               "liq": (Cd * pd.DataFrame(A["V"])).rolling(50, min_periods=30).mean().values.astype("float32")}


def simulate_mr(cfg: dict, S: dict, log_trades: bool = False) -> dict:
    """단기 되돌림: 많이 빠진(과매도) 유동성 종목을 사서 며칠 안에 반등하면 팝니다.
    OS: R5·R10 = RSI(2) 5·10 미만, D3 = 3일 −10% 이하 / TR: 200 = 200일선 위만 / EX: MA5 = 종가 > 5일선, R70 = RSI(2) > 70
    MH: 최대 보유일 / SL: 손절 비율(0 = 없음) / NP: 최대 종목 수(동일 비중) / MODE: C = 신호일 종가 동시호가 매매, O = 다음 날 시가
    RG: M = 앱 시장 상태가 '조정'이면 신규 매수 쉼 / LQ: 50일 평균 거래대금 하한(억 원). 쉬는 현금은 단기채(KBOND)."""
    A = S["arr"]
    O, L, C = A["O"], A["L"], A["C"]
    mr = S["mr"]
    rsi, sma5, sma200, r3, liq = mr["rsi2"], mr["sma5"], mr["sma200"], mr["r3"], mr["liq"]
    dates, i0 = S["dates"], S["i0"]
    n = len(dates)
    lastv = S["lastv"]
    OS, TR, EX, MH, SL = cfg["OS"], cfg["TR"], cfg["EX"], int(cfg["MH"]), float(cfg["SL"])
    NP, MODE, RG, LQ = int(cfg["NP"]), cfg["MODE"], cfg["RG"], float(cfg["LQ"]) * 1e8
    cb, cs = S["cb"] + 0.0005, S["cs"] + 0.0005          # 단기채 파킹 매매 비용 포함
    ia_r = S["ia_ret"].get("KBOND") if cfg.get("IDLE", "KBOND") else None
    mko = S.get("mkt_of")
    if RG == "M":
        if mko is not None:
            capk, capq = S["cap_by"]["KOSPI"], S["cap_by"]["KOSDAQ"]
            is_kp = np.array([m_ == "KOSPI" for m_ in mko])
        else:
            capk = capq = S["cap_day"]
            is_kp = np.ones(C.shape[1], dtype=bool)
    cash = S["start_cash"]
    pos: dict = {}
    trades: list = []
    eq_curve = np.full(n, np.nan)
    pend_buy: list = []
    pend_sell: set = set()
    expo = 0.0

    def sell(j, i, price, why):
        nonlocal cash
        p_ = pos.pop(j)
        cash += p_["q"] * price * (1 - cs)
        ret = p_["q"] * price * (1 - cs) / p_["cost"] - 1
        trades.append({"in": str(dates[p_["i"]].date()), "out": str(dates[i].date()), "ret": float(ret), "r": np.nan,
                       "days": int(i - p_["i"]), "why": why, **({"sym": str(S["syms"][j])} if log_trades else {})})

    def cands(i):
        with np.errstate(invalid="ignore"):
            if OS == "R5":
                m = rsi[i] < 5
            elif OS == "R10":
                m = rsi[i] < 10
            else:
                m = r3[i] <= -0.10
            m = m & (liq[i] >= LQ) & (C[i] >= 1000)
            if TR == "200":
                m = m & (C[i] > sma200[i])
        idx = np.flatnonzero(m)
        if RG == "M" and idx.size:
            cp = np.where(is_kp[idx], capk[i], capq[i])
            idx = idx[cp > 0]
        if not idx.size:
            return idx
        key = r3[i, idx] if OS == "D3" else rsi[i, idx]
        return idx[np.argsort(key, kind="stable")]

    def buy(j, i, price):
        nonlocal cash
        eqv = cash + sum(p_["q"] * (C[i, jj] if C[i, jj] == C[i, jj] else p_["e"]) for jj, p_ in pos.items())
        q = math.floor(min(eqv / NP, cash) / (price * (1 + cb)))
        if q <= 0:
            return
        cash -= q * price * (1 + cb)
        pos[j] = {"q": q, "e": price, "i": i, "cost": q * price * (1 + cb), "stop": price * (1 - SL) if SL else -1.0}

    for i in range(i0, n):
        if i > i0 and ia_r is not None and cash > 0:
            cash *= 1 + ia_r[i]
        for j in list(pos):
            if i > lastv[j]:
                sell(j, i, C[lastv[j], j], "상장폐지")
        if MODE == "O":
            for j in list(pend_sell):
                if j in pos:
                    o = O[i, j] if O[i, j] == O[i, j] else C[i, j]
                    if o == o:
                        sell(j, i, o, "되돌림 청산")
            pend_sell = set()
            for j in pend_buy:
                if len(pos) >= NP:
                    break
                o = O[i, j]
                if j in pos or i > lastv[j] or not (o == o and o > 0):
                    continue
                buy(j, i, o)
            pend_buy = []
        if SL:
            for j in list(pos):
                p_ = pos[j]
                if p_["i"] == i:
                    continue
                lo = L[i, j]
                if lo == lo and lo <= p_["stop"]:
                    o = O[i, j]
                    sell(j, i, min(o, p_["stop"]) if o == o else p_["stop"], "손절")
        for j in list(pos):
            p_ = pos[j]
            if p_["i"] >= i:
                continue
            c_ = C[i, j]
            if c_ != c_:
                continue
            ex = (i - p_["i"] >= MH) or (EX == "MA5" and c_ > sma5[i, j]) or (EX == "R70" and rsi[i, j] > 70)
            if ex:
                if MODE == "C":
                    sell(j, i, c_, "되돌림 청산")
                else:
                    pend_sell.add(j)
        if i < n - 1:
            cd = cands(i)
            if MODE == "C":
                for j in cd:
                    if len(pos) >= NP:
                        break
                    if j in pos or i >= lastv[j]:
                        continue
                    buy(j, i, C[i, j])
            else:
                free = NP - len(pos) + len(pend_sell)
                pend_buy = [int(j) for j in cd if j not in pos][:max(0, free)]
        mv = sum(p_["q"] * C[i, jj] for jj, p_ in pos.items() if C[i, jj] == C[i, jj])
        eqv = cash + mv
        eq_curve[i] = eqv
        if eqv > 0:
            expo += mv / eqv
    for j in list(pos):
        sell(j, n - 1, C[n - 1, j], "기간 끝")
    return {"eq": eq_curve, "trades": trades, "exposure": expo / max(1, n - i0)}


def simulate_ix(cfg: dict, S: dict, log_trades: bool = False) -> dict:
    """지수(ETF) 하나를 L배로 들고, 추세(종가 > n일선) 또는 앱 시장 상태로 켜고 끕니다. 하락 구간엔 현금(C) 또는 1배 공매도(S).
    L배는 매일 수익 × L − 빌린 몫 이자 − 운용보수 0.9%/년(레버리지 ETF 방식, 매일 재조정). 신호는 종가, 다음 날 수익부터."""
    nm, L, F, B = cfg["A"], float(cfg["L"]), cfg["F"], cfg["B"]
    r = S["ia_ret"][nm]
    up = S["ia_up_n"][nm][F] if F not in ("BH", "M") else None
    dates, i0 = S["dates"], S["i0"]
    n = len(dates)
    eq = np.full(n, np.nan)
    v, w_prev, sw, expo = S["start_cash"], 0.0, 0, 0.0
    eq[i0] = v
    for i in range(i0 + 1, n):
        t = i - 1
        if F == "BH":
            on = True
        elif F == "M":
            on = S["cap_day"][t] > 0
        else:
            on = bool(up[t])
        w = L if on else (-1.0 if B == "S" else 0.0)
        eff = w * r[i] - (max(w, 1.0) - 1.0) * S["fin_e"][i] / 252 - ((0.009 / 252) if (w > 1 or w < 0) else 0.0)
        if w != w_prev:
            eff -= 0.001 * abs(w - w_prev)
            sw += 1
        v *= 1 + eff
        if v <= 0:
            eq[i:] = 1e-6
            break
        w_prev = w
        expo += 1.0 if w != 0 else 0.0
        eq[i] = v
    return {"eq": eq, "trades": [], "exposure": expo / max(1, n - i0), "switches": sw}


# ─────────────────────────────── 성과 지표 ───────────────────────────────
def metrics(eq: pd.Series, trades: list | None = None) -> dict:
    eq = eq.dropna()
    if len(eq) < 20:
        return {}
    r = eq.pct_change().dropna()
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    cagr = (eq.iloc[-1] / eq.iloc[0]) ** (1 / yrs) - 1 if yrs > 0 and eq.iloc[0] > 0 else np.nan
    dd = (eq / eq.cummax() - 1).min()
    sh = r.mean() / r.std() * math.sqrt(252) if r.std() > 0 else np.nan
    out = {"cagr": round(float(cagr) * 100, 2), "mdd": round(float(dd) * 100, 2), "sharpe": round(float(sh), 2),
           "mar": round(float(cagr / abs(dd)), 2) if dd < 0 else None, "total": round(float(eq.iloc[-1] / eq.iloc[0] - 1) * 100, 1)}
    if trades is not None:
        rets = np.array([t["ret"] for t in trades]) if trades else np.array([])
        if rets.size:
            win = rets[rets > 0]
            loss = rets[rets <= 0]
            rr = np.array([t["r"] for t in trades if t["r"] == t["r"]])
            out.update(trades=int(rets.size), win=round(float((rets > 0).mean()) * 100, 1),
                       avg_win=round(float(win.mean()) * 100, 2) if win.size else None,
                       avg_loss=round(float(loss.mean()) * 100, 2) if loss.size else None,
                       pf=round(float(win.sum() / -loss.sum()), 2) if loss.size and loss.sum() < 0 else None,
                       exp_r=round(float(rr.mean()), 2) if rr.size else None,
                       days=round(float(np.mean([t["days"] for t in trades])), 1))
        else:
            out.update(trades=0)
    return out


def _run_one(cfg: dict) -> dict:
    S = _G["S"]
    res = SIMS[cfg.get("fam", "B")](cfg, S, log_trades=True)
    eq = pd.Series(res["eq"], index=S["dates"]).iloc[S["i0"]:]
    tr = res["trades"]
    cut = str(IS_END.date())
    ins = eq[eq.index <= IS_END]
    oos = eq[eq.index >= ins.index[-1]] if len(ins) else eq
    return {"cfg": cfg, "full": metrics(eq, tr), "is": metrics(ins, [t for t in tr if t["in"] <= cut]),
            "oos": metrics(oos, [t for t in tr if t["in"] > cut]), "exposure": round(res["exposure"] * 100, 1), "yr": yearly(eq)}


def key_of(c: dict) -> str:
    if c.get("fam") == "M":
        return f"M:{c['OS']}|{c['TR']}|{c['EX']}|MH{c['MH']}|SL{c['SL']:g}|n{c['NP']}|{c['MODE']}|{c['RG']}|LQ{c['LQ']:g}"
    if c.get("fam") == "I":
        return f"I:{c['A']}|L{c['L']}|{c['F']}|{c['B']}"
    if c.get("fam") == "R":
        return f"R:N{c['N']}|{c['F']}|{'M' if c['M'] else '-'}|SL{c['SL']}|B{c['B']}"
    mm = "2" if c["M"] == "2" else ("M" if c["M"] else "-")
    mp = f"|n{c['MP']}" if c.get("MP", MAX_POS) != MAX_POS else ""
    k = f"B:{c['E']}|{c['G']}|{mm}|{c['X']}|{'P' if c['P'] else '1'}|{c.get('S', 'V')}{mp}"
    if c.get("RK"):
        k += f"|R{c['RK']:g}"
    if c.get("LEV", 1.0) != 1.0:
        k += f"|L{c['LEV']:g}"
    if c.get("IDLE"):
        k += f"|I:{c['IDLE']}"
    if c.get("WP"):
        k += "|W2" if c["WP"] == 2 else "|W"
    if c.get("RANK", "S") != "S":
        k += f"|{c['RANK']}"
    if c.get("MB"):
        k += "|MB"
    if c.get("SEL"):
        k += f"|S:{c['SEL']}"
    if c.get("DD"):
        k += f"|{c['DD']}"
    if c.get("MX"):
        k += "|MX"
    if int(c.get("TD", 10)) != 10 or float(c.get("TP", 0.05)) != 0.05:
        k += f"|TD{int(c.get('TD', 10))}-{float(c.get('TP', 0.05)):g}"
    if c.get("RG"):
        k += f"|RG:{c['RG']}"
    if c.get("CX"):
        k += f"|CX{c['CX']:g}"
    if c.get("SC"):
        k += f"|SC{c['SC']}"
    if c.get("LM"):
        k += f"|LM{c['LM']}"
    if c.get("MS"):
        k += f"|MS{c['MS']}"
    if c.get("YB"):
        k += f"|YB{c['YB']}"
    if c.get("BE"):
        k += f"|{c['BE']}"
    if c.get("NOM"):
        k += "|NOM"
    if c.get("CW"):
        k += f"|CW{c['CW']:g}"
    if c.get("BX"):
        k += f"|BX{c['BX']:g}"
    return k


def parse_key(k: str) -> dict:
    """key_of의 반대: 'B:E2|AB|M|XTM|1|V|n10|L2.5|S:T12+D30|DD1' → 설정."""
    if k.startswith("M:"):
        os_, tr, ex, mh, sl, np_, mode, rg, lq = k[2:].split("|")
        return {"fam": "M", "OS": os_, "TR": tr, "EX": ex, "MH": int(mh[2:]), "SL": float(sl[2:]), "NP": int(np_[1:]),
                "MODE": mode, "RG": rg, "LQ": float(lq[2:])}
    if k.startswith("I:"):
        a_, l_, f_, b_ = k[2:].split("|")
        return {"fam": "I", "A": a_, "L": int(l_[1:]), "F": f_, "B": b_}
    e, g, mm, x, pp, ss, *rest = k[2:].split("|")
    c = {"fam": "B", "E": e, "G": g, "M": "2" if mm == "2" else (mm == "M"), "X": x, "P": pp == "P", "S": ss}
    for t in rest:
        if t.startswith("n") and t[1:].isdigit():
            c["MP"] = int(t[1:])
        elif t.startswith("R") and t[1:2].isdigit():
            c["RK"], c["CWM"] = float(t[1:]), 1.6
        elif t.startswith("L") and t[1:2].isdigit():
            c["LEV"] = float(t[1:])
        elif t.startswith("I:"):
            c["IDLE"] = t[2:]
        elif t.startswith("S:"):
            c["SEL"] = t[2:]
        elif t in ("W",):
            c["WP"] = True
        elif t == "W2":
            c["WP"] = 2
        elif t in ("RS", "T", "UD"):
            c["RANK"] = t
        elif t == "MB":
            c["MB"] = 1
        elif t.startswith("DD"):
            c["DD"] = t
        elif t == "MX":
            c["MX"] = 1
        elif t.startswith("TD"):
            d_, p_ = t[2:].split("-")
            c["TD"], c["TP"] = int(d_), float(p_)
        elif t.startswith("RG:"):
            c["RG"] = t[3:]
        elif t.startswith("CX"):
            c["CX"] = float(t[2:])
        elif t.startswith("CW"):
            c["CW"] = float(t[2:])
        elif t.startswith("BX"):
            c["BX"] = float(t[2:])
        elif t == "NOM":
            c["NOM"] = 1
        elif t.startswith("YB"):
            c["YB"] = t[2:]
        elif t.startswith("BE") and t[2:3].replace(".", "").isdigit():
            c["BE"] = t
        elif t.startswith("LM"):
            c["LM"] = t[2:]
        elif t.startswith("SC"):
            c["SC"] = t[2:]
        elif t.startswith("MS"):
            c["MS"] = t[2:]
    return c


SIMS: dict = {}
SEL_TOK = {
    "S12": lambda c: c["s12"], "S6": lambda c: c["s6"], "NS12": lambda c: not c["s12"], "NS6": lambda c: not c["s6"],
    "A60": lambda c: c["age"] >= 60, "A120": lambda c: c["age"] >= 120,
    "F40": lambda c: c["age"] <= 40, "F120": lambda c: c["age"] <= 120,
    "X25": lambda c: c["ext"] <= 0.25, "X50": lambda c: c["ext"] <= 0.50,
    "L100": lambda c: c["l52"] <= 1.0,
    "RL": lambda c: c["rl"],
    "T8": lambda c: c["lastc"] <= 0.08, "T12": lambda c: c["lastc"] <= 0.12,
    "D30": lambda c: c["depth"] <= 0.30,
    "RS85": lambda c: c["rs"] >= 85, "RS90": lambda c: c["rs"] >= 90,
    # 실적(DART, 신호일 전에 공시된 최신 분기, 전년 동기 대비) — fd = 실적 자료 있음
    "FD": lambda c: c.get("fd", False),
    "EN0": lambda c: (not c.get("fd")) or c["eg"] >= 0,                    # 영업이익 감소 종목만 제외(자료 없으면 통과)
    "EG25": lambda c: c.get("fd", False) and c["eg"] >= 0.25,             # 영업이익 +25% 이상(흑자 전환 포함)
    "EGS": lambda c: c.get("fd", False) and c["eg"] >= 0.25 and c["sg"] >= 0.15,       # + 매출 +15% 이상
    "EGA": lambda c: c.get("fd", False) and c["eg"] >= 0.25 and c["sg"] >= 0.15 and c["eg"] > c["egp"],   # + 증가율 가속
    "EA": lambda c: c.get("fd", False) and c["eg"] >= 0.25 and c["eg"] > c["egp"],        # 영업이익 +25% 이상 + 가속(매출 조건 없음)
    "EG2": lambda c: c.get("fd", False) and c["eg"] >= 0.25 and c["egp"] >= 0.25,      # 2분기 연속 +25%
    "NG25": lambda c: c.get("fd", False) and c["ng"] >= 0.25,             # 순이익 +25% 이상
    "SB": lambda c: c["rng"] >= 0.75,
    "UD12": lambda c: c["ud"] >= 1.2, "UD15": lambda c: c["ud"] >= 1.5,
    "LQ100": lambda c: c["liq"] >= 100e8, "LQ300": lambda c: c["liq"] >= 300e8,
    "KP": lambda c: c["mk"] == "KOSPI", "KQ": lambda c: c["mk"] == "KOSDAQ",
    "P10": lambda c: c["prox"] >= 60, "V2": lambda c: c["vol"] >= 2.0,
    "TC5": lambda c: c["tc"] <= 0.05, "RSU": lambda c: c["rsd"] > 0,
}


def sel_fn(spec: str):
    toks = [x for x in spec.split("+") if x]
    if not toks:
        return None
    fs = [SEL_TOK[x] for x in toks]
    return lambda c: all(f(c) for f in fs)


def prepare(S: dict, start_cash: float, market: str) -> None:
    cand = S["cand"]
    dates = S["dates"]
    if market == "us":
        cb, cs = 0.0010, 0.0010
    else:
        cb, cs = 0.0012, 0.0032
    S.update(start_cash=start_cash, cb=cb, cs=cs)
    S["i0"] = int(np.searchsorted(dates, cand["date"].min())) if len(cand) else 0
    capw = {"us": 25.0, "KOSPI": 20.0, "KOSDAQ": 12.5}
    S["cap_w"] = capw
    ok = (cand["grade"] != "D") & ~cand["pinned"] & ~cand["surge"]
    vol_ok = cand["vol_today"] >= BRK_VOL
    sel = {"E1": ok & cand["crossed"] & vol_ok & (cand["status"] == "zone"),
           "E3": ok & cand["crossed"] & vol_ok & (cand["status"] == "zone"),
           "E4": ok & cand["crossed"] & (cand["status"] == "zone"),
           "E2": ok & (cand["status"] == "near")}
    mk = S.get("mkt_of")
    cbd = {}
    for e, mask in sel.items():
        sub = cand[mask].sort_values(["t", "score"], ascending=[True, False])
        d: dict = {}
        for r in sub.itertuples(index=False):
            cw = capw["us"] if market == "us" else capw.get(mk[r.j] if mk is not None else "KOSDAQ", 12.5)
            d.setdefault(int(r.t), []).append({"j": int(r.j), "piv": float(r.pivot), "stop": float(r.stop), "ent": float(r.plan_entry),
                                                "g": r.grade, "mm": float(r.mmult), "cap": CAP.get(r.mstate, 0.5), "capw": cw, "m2": float(r.m2), "rs": float(r.rs),
                                                "s12": bool(r.s12), "s6": bool(r.s6), "age": int(r.age), "ext": float(r.ext), "l52": float(r.l52),
                                                "rl": bool(r.rl), "lastc": float(r.lastc), "depth": float(r.seq0), "rng": float(r.rng),
                                                "ud": float(r.ud), "liq": float(r.liq), "tc": float(r.tc), "rsd": float(r.rsd),
                                                "mk": str(r.mk), "vol": float(r.vol_today), "prox": float(r.prox)})
        cbd[e] = d
        say(f"  진입 {e}: 신호 {int(mask.sum()):,}건 / {len(d):,}일")
    S["cbd"] = cbd
    n_ = len(dates)
    pdly = S["pool_daily"].reindex(dates).fillna(0)
    S["br"] = np.where(pdly.values >= pdly.rolling(50, min_periods=20).mean().fillna(0).values, 1.0, 0.5)
    Ca = S["arr"]["C"]
    num, den = np.zeros(n_), np.zeros(n_)
    brk = cand[sel["E1"]]
    for t0, j0, pv in zip(brk["t"].values, brk["j"].values, brk["pivot"].values):
        for k in range(1, 21):
            tt_ = t0 + k
            if tt_ >= n_:
                break
            cc = Ca[tt_, j0]
            if cc == cc:
                den[tt_] += 1
                num[tt_] += cc >= pv
    S["bs"] = np.where(den >= 5, num / np.maximum(den, 1), 1.0)
    # 주봉 MA of MA(20, 20): 주 마지막 거래일 종가 → 20주 평균 → 그 20주 평균. 적색 = 지난주보다 낮아짐(마감봉 기준)
    wk = pd.Series(dates).dt.to_period("W")
    wend = (wk != wk.shift(-1)).values
    Cw = pd.DataFrame(Ca).ffill(limit=5).values[wend]
    ma_ = pd.DataFrame(Cw).rolling(20, min_periods=20).mean()
    mm_ = ma_.rolling(20, min_periods=20).mean()
    red_ = (mm_ < mm_.shift(1)).values
    okk = (mm_.notna() & mm_.shift(1).notna()).values
    code = np.full(Ca.shape, -1, dtype=np.int8)
    code[wend] = np.where(okk, red_.astype(np.int8), -1)
    S["arr"]["mmc"] = code
    S["wend"] = wend
    say(f"  돌파 성공률(20일): 평균 {float(np.mean(S['bs'][S['i0']:])):.2f}, 50% 미만인 날 {float(np.mean(S['bs'][S['i0']:] < 0.5)) * 100:.0f}%")


BOK_RATE = [("2013-05-09", 2.50), ("2014-08-14", 2.25), ("2014-10-15", 2.00), ("2015-03-12", 1.75), ("2015-06-11", 1.50),
            ("2016-06-09", 1.25), ("2017-11-30", 1.50), ("2018-11-30", 1.75), ("2019-07-18", 1.50), ("2019-10-16", 1.25),
            ("2020-03-16", 0.75), ("2020-05-28", 0.50), ("2021-08-26", 0.75), ("2021-11-25", 1.00), ("2022-01-14", 1.25),
            ("2022-04-14", 1.50), ("2022-05-26", 1.75), ("2022-07-13", 2.25), ("2022-08-25", 2.50), ("2022-10-12", 3.00),
            ("2022-11-24", 3.25), ("2023-01-13", 3.50), ("2024-10-11", 3.25), ("2024-11-28", 3.00), ("2025-02-25", 2.75),
            ("2025-05-29", 2.50), ("2026-07-16", 2.75), ("2026-08-27", 3.00), ("2026-11-26", 3.25)]


# ── 와인스타인 Stage 1→2 전환 돌파 ──
# Stage 1 = 150일선(30주선)이 평평해지고 가격이 그 주변에서 횡보(아래에 머문 날도 있음).
# 전환 신호 = 그 횡보 구간 고점을 거래량을 실어 처음 종가로 넘는 날(150일선 상승 전환·맨스필드 RS>0 선택).
# 파라미터: W 횡보 길이(일), R 횡보 폭 상한(고/저-1), FL 150일선 평평함(W일 변화 절댓값 상한, None=무관),
#          BL 횡보 중 150일선 아래 마감 비율 하한(이미 Stage 2인 종목 제외), VK 거래량 배수, UP 150일선 상승, RSM 맨스필드 RS>0,
#          MS 손절 최대 폭, PD 앞선 하락(Stage 4) 요구: 횡보 시작 전 1년 고점이 횡보 고점보다 PD배 이상
STAGE = {
    "W1": dict(W=120, R=0.50, FL=0.10, BL=0.20, VK=1.5, UP=True, RSM=True, MS=0.08),
    "W2": dict(W=60, R=0.35, FL=0.08, BL=0.20, VK=1.5, UP=True, RSM=True, MS=0.08),
    "W3": dict(W=200, R=0.60, FL=0.15, BL=0.20, VK=1.5, UP=True, RSM=True, MS=0.08),
    "W4": dict(W=120, R=0.50, FL=0.10, BL=0.20, VK=2.0, UP=True, RSM=True, MS=0.08),
    "W5": dict(W=120, R=0.50, FL=0.10, BL=0.0, VK=1.5, UP=True, RSM=True, MS=0.08),
    "W6": dict(W=120, R=0.50, FL=0.10, BL=0.20, VK=1.5, UP=False, RSM=False, MS=0.08),
    "W7": dict(W=120, R=0.50, FL=0.10, BL=0.20, VK=1.5, UP=True, RSM=True, MS=0.12),
    "W8": dict(W=120, R=0.50, FL=None, BL=0.20, VK=1.5, UP=True, RSM=True, MS=0.08),
    "W9": dict(W=120, R=0.50, FL=0.10, BL=0.40, VK=1.5, UP=False, RSM=True, MS=0.08),
    "W10": dict(W=90, R=0.40, FL=0.10, BL=0.20, VK=1.5, UP=True, RSM=True, MS=0.08, PD=1.3),
    "W11": dict(W=250, R=0.80, FL=0.20, BL=0.30, VK=1.5, UP=True, RSM=True, MS=0.10),
    "W12": dict(W=120, R=0.50, FL=0.10, BL=0.20, VK=1.2, UP=True, RSM=True, MS=0.08),
    "W13": dict(W=120, R=0.50, FL=0.10, BL=0.20, VK=3.0, UP=False, RSM=False, MS=0.08),
    "W14": dict(W=120, R=0.30, FL=0.10, BL=0.20, VK=1.5, UP=False, RSM=False, MS=0.08),
    "W15": dict(W=60, R=0.35, FL=None, BL=0.20, VK=1.5, UP=False, RSM=False, MS=0.08),
    "W16": dict(W=120, R=9.99, FL=None, BL=0.0, VK=1.5, UP=False, RSM=False, MS=0.08),   # 대조군: 6개월 신고가 돌파(150일선 위)
}


def build_stage(S: dict, D: dict, market: str, names: list | None = None) -> None:
    """Stage 1→2 전환 신호를 S["cbd"][이름]에 넣습니다(E1과 같은 꼴: 다음 날 시가가 피벗×1.05 이하일 때 매수).
    'E1W?' = 기존 E1 신호 다음에 W? 신호를 이어 붙인 합본(같은 날 같은 종목은 한 번만)."""
    A = S["arr"]
    dates, syms = S["dates"], S["syms"]
    C = pd.DataFrame(A["C"], index=dates)
    H = pd.DataFrame(A["H"], index=dates)
    L = pd.DataFrame(A["L"], index=dates)
    V = pd.DataFrame(A["V"], index=dates)
    sma150 = pd.DataFrame(A["sma150"], index=dates)
    avg50 = V.rolling(50, min_periods=30).mean().shift(1)
    if market == "us":
        liquid = ((C >= 10) & (V.rolling(50).mean() >= 300_000)).values
        ic = D["idx"]["SP500"]["Close"].reindex(dates).ffill().values[:, None]
        rsl = pd.DataFrame(A["C"] / ic, index=dates)
    else:
        liquid = ((C * V).rolling(50).mean() >= 50e8).values
        mkc = D["mkt"].reindex(syms).values
        ik = D["idx"]["KOSPI"]["Close"].reindex(dates).ffill().values
        iq = D["idx"]["KOSDAQ"]["Close"].reindex(dates).ffill().values
        rsl = pd.DataFrame(A["C"] / np.where((mkc == "KOSPI")[None, :], ik[:, None], iq[:, None]), index=dates)
    mans = (rsl / rsl.rolling(252, min_periods=200).mean() - 1).values          # 맨스필드 RS(0 위 = 지수보다 강함)
    rsp = (pd.DataFrame(S["rsraw_m"], index=dates).rank(axis=1, pct=True) * 98 + 1).values
    up150 = (sma150 > sma150.shift(10)).values
    above150 = (C > sma150).values
    below = (C < sma150).astype(float).where(sma150.notna())
    vr = (V / avg50).values
    i0 = max(1, S["i0"] - 1)
    st = {k2: s.reindex(dates).ffill() for k2, s in S["states"].items()}
    if market == "us":
        keys = list(st)
        sv = np.stack([st[k2].fillna("알 수 없음").values for k2 in keys], axis=1)
        mv = np.vectorize(lambda x: MULT.get(x, 0.5))(sv)
        worst = sv[np.arange(len(sv)), mv.argmin(axis=1)]
        mstate_day = {"us": worst}
    else:
        mstate_day = {k2: v.values for k2, v in st.items()}
    up200i = {k2: (v["Close"] > v["Close"].rolling(200).mean()).reindex(dates).ffill().fillna(False).values for k2, v in D["idx"].items()}
    capw = S["cap_w"]
    mk = S.get("mkt_of")
    cache_w: dict = {}
    names = names or list(STAGE)
    for nm in names:
        P_ = STAGE[nm]
        W = P_["W"]
        if W not in cache_w:
            hiW = H.rolling(W, min_periods=W).max().shift(1)
            loW = L.rolling(W, min_periods=W).min().shift(1)
            cache_w[W] = (hiW.values, loW.values, (hiW / loW - 1).values,
                          (sma150.shift(1) / sma150.shift(1 + W) - 1).abs().values,
                          below.rolling(W, min_periods=W).mean().shift(1).values,
                          H.rolling(252, min_periods=200).max().shift(W + 1).values)
        hiW, loW, rngW, flW, blW, prehi = cache_w[W]
        with np.errstate(invalid="ignore"):
            sig = (A["C"] > hiW) & (rngW <= P_["R"]) & (vr >= P_["VK"]) & above150 & liquid & (blW >= P_["BL"])
            if P_.get("FL") is not None:
                sig &= flW <= P_["FL"]
            if P_.get("UP"):
                sig &= up150
            if P_.get("RSM"):
                sig &= mans > 0
            if P_.get("PD"):
                sig &= prehi >= hiW * P_["PD"]
        sig[:i0] = False
        tt, jj = np.nonzero(sig)
        d: dict = {}
        low10 = L.rolling(10, min_periods=5).min().values
        for t, j in zip(tt, jj):
            piv = float(hiW[t, j])
            close = float(A["C"][t, j])
            entry = close if close <= piv * (1 + BUY_ZONE) else piv
            stop_nat = float(low10[t, j]) * (1 - STOP_BUF)
            stop = min(max(stop_nat, entry * (1 - P_["MS"])), entry * (1 - MIN_STOP))
            q = int(rsp[t, j] >= 80) + int(vr[t, j] >= 2.0) + int(rngW[t, j] <= 0.30) + int(stop_nat >= entry * (1 - P_["MS"]))
            g = "A" if q >= 3 else ("B" if q == 2 else "C")
            if market == "us":
                ms_ = mstate_day["us"][t]
                m2 = float(up200i["SP500"][t])
                cw = capw["us"]
                mkn = "us"
            else:
                mkn = "KOSPI" if (mk is not None and mk[j] == "KOSPI") else "KOSDAQ"
                ms_ = mstate_day[mkn][t]
                m2 = float(up200i[mkn][t])
                cw = capw.get(mkn, 12.5)
            ms_ = ms_ if ms_ == ms_ else ""
            d.setdefault(int(t), []).append({"j": int(j), "piv": piv, "stop": float(stop), "ent": float(entry), "g": g,
                                             "mm": float(MULT.get(ms_, 0.5)), "cap": CAP.get(ms_, 0.5), "capw": cw, "m2": m2,
                                             "rs": float(rsp[t, j]), "mk": mkn, "vol": float(vr[t, j]), "s12": True, "s6": True,
                                             "age": 0, "ext": 0.0, "l52": 0.0, "rl": False, "lastc": 0.0, "depth": 0.0, "rng": 0.5,
                                             "ud": 1.0, "liq": 0.0, "tc": 0.0, "rsd": 0.0, "prox": 0.0})
        for t in d:
            d[t].sort(key=lambda c: -c["rs"])
        S["cbd"][nm] = d
        e1 = S["cbd"]["E1"]
        mg: dict = {}
        for t in set(e1) | set(d):
            seen, out = set(), []
            for c in list(e1.get(t, ())) + list(d.get(t, ())):
                if c["j"] not in seen:
                    seen.add(c["j"])
                    out.append(c)
            mg[t] = out
        S["cbd"]["E1" + nm] = mg
        say(f"  Stage 1→2 {nm} {P_}: 신호 {len(tt):,}건 / {len(d):,}일 · 등급 A {sum(c['g'] == 'A' for v in d.values() for c in v)}")


def prepare_idle(S: dict, D: dict, market: str) -> None:
    dates = S["dates"]
    S["ia_ret"], S["ia_up"], S["ia_up_n"] = {}, {}, {}
    for k, ser in (D.get("ia") or {}).items():
        c = ser.reindex(ser.index.union(dates)).ffill().reindex(dates)
        r = (c / c.shift(1) - 1).fillna(0.0).values
        S["ia_ret"][k] = r
        ups = {}
        for nn in (50, 100, 200):
            ma = c.rolling(nn, min_periods=nn).mean()
            ups[str(nn)] = (c > ma).fillna(False).values
        S["ia_up"][k] = ups["200"]
        S["ia_up_n"][k] = ups
        say(f"  여유 자산 {k}: 첫 값 {c.first_valid_index()}")
    if market == "kr":
        rs_ = pd.Series({pd.Timestamp(d_): r_ for d_, r_ in BOK_RATE}).sort_index()
        ann = rs_.reindex(rs_.index.union(dates)).ffill().reindex(dates).fillna(2.5).values / 100
        S["ia_ret"]["RATE"] = np.maximum(ann - 0.003, 0.0) / 252
        S["ia_up"]["RATE"] = np.ones(len(dates), dtype=bool)
        S["ia_up_n"]["RATE"] = {"50": S["ia_up"]["RATE"], "100": S["ia_up"]["RATE"], "200": S["ia_up"]["RATE"]}
    if market == "kr" and "KBOND" in S["ia_ret"] and D.get("assets"):
        A_ = D["assets"]
        n_ = len(dates)

        def r_of(ser):
            c = ser.reindex(ser.index.union(dates)).ffill().reindex(dates)
            return (c / c.shift(1) - 1).fillna(0.0).values
        b_ = D["bench"].reindex(D["bench"].index.union(dates)).ffill().reindex(dates)
        kbr = S["ia_ret"]["KBOND"]
        alt = {}
        if "KRW=X" in A_:
            rk = r_of(A_["KRW=X"])
            ru = rk
            if "261240.KS" in A_:          # KODEX 미국달러선물(상장 전은 원/달러 현물)
                f0 = A_["261240.KS"].index[0]
                ru = np.where(np.asarray(dates <= f0), rk, r_of(A_["261240.KS"]))
                ru = np.where(np.abs(ru) > 0.08, rk, ru)     # 하루 ±8% 넘는 잘못 찍힌 값(예: 2019-03-14)은 현물로 대체
            alt["USD"] = (ru, 0.154, 0.001)
            if "GC=F" in A_:               # 금(원화) ≈ KRX 금현물: 매매차익 비과세, 수수료 0.3%
                rg = (1 + r_of(A_["GC=F"])) * (1 + rk) - 1
                alt["GLD"] = (rg, 0.0, 0.003)
                alt["UG"] = ((ru + rg) / 2, 0.077, 0.002)
                alt["GLE"] = (rg, 0.154, 0.0015)   # 금 ETF(예: KRX금현물 ETF): 매매차익 15.4%, 수수료·호가 0.15%
            for nm_, tk_ in (("NDX", "QQQ"), ("IEF", "IEF"), ("TLT", "TLT")):     # 원화 환산 미국 자산 ≈ 국내 상장 ETF(과세 15.4%)
                if tk_ in A_:
                    alt[nm_] = ((1 + r_of(A_[tk_])) * (1 + rk) - 1, 0.154, 0.001)
        if "148070.KS" in A_:              # 한국 국고채 10년 ETF
            alt["KTB"] = (r_of(A_["148070.KS"]), 0.154, 0.001)
            if "SPY" in A_:                # S&P500(원화 환산) ≈ 국내 상장 미국S&P500 ETF: 매도 차익 15.4%
                alt["SPX"] = ((1 + r_of(A_["SPY"])) * (1 + rk) - 1, 0.154, 0.001)
        if "114800.KS" in A_:              # 절반 인버스 + 절반 단기채
            alt["IV"] = (r_of(A_["114800.KS"]) * 0.5 + kbr * 0.5, 0.077, 0.0005)
        ones = np.ones(n_, dtype=bool)
        own_up = {}                            # 대체 자산 자체가 100일선 위인지(가격 = 일수익 누적)
        for an, (ra, tx, sw) in alt.items():
            px_ = pd.Series(np.cumprod(1 + ra), index=dates)
            own_up[an] = (px_ > px_.rolling(100, min_periods=100).mean()).values
        for nn in (100, 200):
            ma_ = b_.rolling(nn, min_periods=nn).mean()
            dn0 = (b_ < ma_).fillna(False).values
            for an, (ra, tx, sw) in list(alt.items()) + [(a2 + "T", alt[a2]) for a2 in ("USD", "GLD", "SPX") if a2 in alt]:
                dn = dn0 & own_up[an[:-1]] if an.endswith("T") and an[:-1] in own_up and an not in alt else dn0
                out = np.zeros(n_)
                acc, inside = 1.0, False
                for t in range(1, n_):
                    if dn[t - 1]:              # 어제 종가에 코스피가 n일선 아래 → 오늘은 대체 자산
                        if not inside:
                            inside, acc = True, 1.0
                            out[t] = (1 - sw) * (1 + ra[t]) - 1
                        else:
                            out[t] = ra[t]
                        acc *= 1 + ra[t]
                    else:
                        if inside:                 # 대체 자산 정리: 구간 차익에 세금, 전환 비용
                            inside = False
                            g = acc - 1
                            keep = 1 - (tx * g / acc if g > 0 else 0.0) - sw
                            out[t] = keep * (1 + kbr[t]) - 1
                        else:
                            out[t] = kbr[t]
                nm_ = f"K{an}{nn}"
                S["ia_ret"][nm_] = out
                S["ia_up"][nm_] = ones
                S["ia_up_n"][nm_] = {"50": ones, "100": ones, "200": ones}
                say(f"  여유 자산 {nm_}: 코스피 {nn}일선 아래 비율 {dn.mean() * 100:.0f}%")
        # 대체 자산 자체가 n일선 위일 때만 보유, 아니면 단기채 — GLDO200·SPXO200·USDO200, GSO200 = 금·S&P 반반
        for an in ("GLD", "SPX", "USD"):
            if an not in alt:
                continue
            ra, tx, sw = alt[an]
            px_ = pd.Series(np.cumprod(1 + ra), index=dates)
            for nn in (100, 200):
                upa = (px_ > px_.rolling(nn, min_periods=nn).mean()).values
                out = np.zeros(n_)
                acc, inside = 1.0, False
                for t in range(1, n_):
                    if upa[t - 1]:
                        if not inside:
                            inside, acc = True, 1.0
                            out[t] = (1 - sw) * (1 + ra[t]) - 1
                        else:
                            out[t] = ra[t]
                        acc *= 1 + ra[t]
                    else:
                        if inside:
                            inside = False
                            g = acc - 1
                            out[t] = (1 - (tx * g / acc if g > 0 else 0.0) - sw) * (1 + kbr[t]) - 1
                        else:
                            out[t] = kbr[t]
                nm_ = f"{an}O{nn}"
                S["ia_ret"][nm_] = out
                S["ia_up"][nm_] = ones
                S["ia_up_n"][nm_] = {"50": ones, "100": ones, "200": ones}
                say(f"  여유 자산 {nm_}: 보유 비율 {upa.mean() * 100:.0f}%")
        # 한 달에 한 번(월말 종가)만 판단: 200일선 위면 다음 달 보유, 아니면 단기채 — GLDM·SPXM·USDM, GSM = 금·S&P 반반
        mend = np.r_[np.asarray(dates[1:].month != dates[:-1].month), True]
        hold_m = {}
        for an in ("GLD", "GLE", "SPX", "USD", "NDX", "IEF", "TLT", "KTB"):
            if an not in alt:
                continue
            ra, tx, sw = alt[an]
            px_ = pd.Series(np.cumprod(1 + ra), index=dates)
            up200 = (px_ > px_.rolling(200, min_periods=200).mean()).values
            hold = np.zeros(n_, dtype=bool)
            cur = False
            for t in range(n_):
                hold[t] = cur                 # t일 수익에 적용할 상태(직전 월말에 정함)
                if mend[t]:
                    cur = bool(up200[t])
            out = np.zeros(n_)
            acc, inside = 1.0, False
            for t in range(1, n_):
                if hold[t]:
                    if not inside:
                        inside, acc = True, 1.0
                        out[t] = (1 - sw) * (1 + ra[t]) - 1
                    else:
                        out[t] = ra[t]
                    acc *= 1 + ra[t]
                else:
                    if inside:
                        inside = False
                        g = acc - 1
                        out[t] = (1 - (tx * g / acc if g > 0 else 0.0) - sw) * (1 + kbr[t]) - 1
                    else:
                        out[t] = kbr[t]
            hold_m[an] = hold
            S.setdefault("idle_sig", {})[an] = (hold, up200)       # 실거래용: 이번 달 보유 여부, 마지막 날 200일선 위 여부
            S["ia_ret"][f"{an}M"] = out
            S["ia_up"][f"{an}M"] = ones
            S["ia_up_n"][f"{an}M"] = {"50": ones, "100": ones, "200": ones}
            say(f"  여유 자산 {an}M: 보유 비율 {hold.mean() * 100:.0f}%, 전환 {int(np.abs(np.diff(hold.astype(int))).sum())}회")
        if "GLDM" in S["ia_ret"] and "SPXM" in S["ia_ret"]:
            S["ia_ret"]["GSM"] = (S["ia_ret"]["GLDM"] + S["ia_ret"]["SPXM"]) / 2
            S["ia_up"]["GSM"] = ones
            S["ia_up_n"]["GSM"] = {"50": ones, "100": ones, "200": ones}
        # 여러 자산 섞기(각자 월 1회 200일선 판단, 같은 비중)
        baskets = {"GSUM": ("GLE", "SPX", "USD"), "GSNM": ("GLE", "SPX", "NDX"), "GBM": ("GLE", "IEF"),
                   "GSBM": ("GLE", "SPX", "IEF"), "GUBM": ("GLE", "USD", "IEF"), "GNUM": ("GLE", "NDX", "USD"),
                   "ALLM": ("GLE", "SPX", "NDX", "IEF", "TLT", "USD", "KTB")}
        for bn, mem in baskets.items():
            if all(f"{m}M" in S["ia_ret"] for m in mem):
                S["ia_ret"][bn] = sum(S["ia_ret"][f"{m}M"] for m in mem) / len(mem)
                S["ia_up"][bn] = ones
                S["ia_up_n"][bn] = {"50": ones, "100": ones, "200": ones}
        # 듀얼 모멘텀: 매월 말 6개월 수익 상위 K개(수익 > 0)만 보유, 나머지 몫은 단기채
        pool = [a_ for a_ in ("GLE", "SPX", "NDX", "IEF", "TLT", "USD") if a_ in alt]
        if len(pool) >= 4:
            pxs = {a_: pd.Series(np.cumprod(1 + alt[a_][0]), index=dates) for a_ in pool}
            mom = pd.DataFrame({a_: pxs[a_] / pxs[a_].shift(126) - 1 for a_ in pool})
            for K_ in (2, 3):
                outs = []
                for a_ in pool:
                    ra, tx, sw = alt[a_]
                    hold = np.zeros(n_, dtype=bool); cur = False
                    for t in range(n_):
                        hold[t] = cur
                        if mend[t]:
                            row = mom.iloc[t]
                            if row.notna().sum() >= K_:
                                top = row.dropna().sort_values(ascending=False).index[:K_]
                                cur = bool(a_ in top and row[a_] > 0)
                    out = np.zeros(n_); acc, inside = 1.0, False
                    for t in range(1, n_):
                        if hold[t]:
                            if not inside:
                                inside, acc = True, 1.0
                                out[t] = (1 - sw) * (1 + ra[t]) - 1
                            else:
                                out[t] = ra[t]
                            acc *= 1 + ra[t]
                        else:
                            if inside:
                                inside = False
                                g = acc - 1
                                out[t] = (1 - (tx * g / acc if g > 0 else 0.0) - sw) * (1 + kbr[t]) - 1
                            else:
                                out[t] = kbr[t]
                    outs.append(out)
                S["ia_ret"][f"DM{K_}"] = sum(outs) / K_ - (len(pool) - K_) / K_ * kbr
                S["ia_up"][f"DM{K_}"] = ones
                S["ia_up_n"][f"DM{K_}"] = {"50": ones, "100": ones, "200": ones}
            say(f"  여유 자산 바구니: {sorted(k for k in S['ia_ret'] if k.endswith('M') or k.startswith('DM'))}")
        for nn in (100, 200):
            if f"GLDO{nn}" in S["ia_ret"] and f"SPXO{nn}" in S["ia_ret"]:
                S["ia_ret"][f"GSO{nn}"] = (S["ia_ret"][f"GLDO{nn}"] + S["ia_ret"][f"SPXO{nn}"]) / 2
                S["ia_up"][f"GSO{nn}"] = ones
                S["ia_up_n"][f"GSO{nn}"] = {"50": ones, "100": ones, "200": ones}
        if "GLD" in alt:                       # 늘 금(KRX 금현물 근사, 비과세)
            S["ia_ret"]["GLDA"] = alt["GLD"][0]
            S["ia_up"]["GLDA"] = ones
            S["ia_up_n"]["GLDA"] = {"50": ones, "100": ones, "200": ones}
        if "USD" in alt:                       # 늘 달러(해마다 차익의 15.4% 세금으로 근사)
            ra, tx, sw = alt["USD"]
            out = np.zeros(n_)
            acc = 1.0
            for t in range(1, n_):
                if dates[t].year != dates[t - 1].year:
                    g = acc - 1
                    out[t] = (1 - (tx * g / acc if g > 0 else 0.0)) * (1 + ra[t]) - 1
                    acc = 1 + ra[t]
                else:
                    out[t] = ra[t]
                    acc *= 1 + ra[t]
            S["ia_ret"]["USDA"] = out
            S["ia_up"]["USDA"] = ones
            S["ia_up_n"]["USDA"] = {"50": ones, "100": ones, "200": ones}
            if "GLDA" in S["ia_ret"]:                 # 늘 달러·금 반반(UGA), 늘 금·단기채 반반(GKA)
                for nm_, v_ in (("UGA", (out + S["ia_ret"]["GLDA"]) / 2), ("GKA", (S["ia_ret"]["GLDA"] + kbr) / 2)):
                    S["ia_ret"][nm_] = v_
                    S["ia_up"][nm_] = ones
                    S["ia_up_n"][nm_] = {"50": ones, "100": ones, "200": ones}
    if market == "us" and D.get("rf") is not None:
        rf = D["rf"].reindex(D["rf"].index.union(dates)).ffill().reindex(dates).fillna(0.0).values
        S["fin_m"] = rf + 0.015     # 증권사 신용 이자(단기 국채 + 1.5%p)
        S["fin_e"] = rf + 0.005     # 레버리지 ETF 내부 조달(단기 국채 + 0.5%p)
    else:
        S["fin_m"] = np.full(len(dates), 0.08 if market == "kr" else 0.05)
        S["fin_e"] = np.full(len(dates), 0.03 if market == "kr" else 0.025)


def bench_metrics(bench: pd.Series, i_dates) -> dict:
    b = bench.reindex(i_dates).ffill().dropna()
    return {"full": metrics(b), "is": metrics(b[b.index <= IS_END]),
            "oos": metrics(pd.concat([b[b.index <= IS_END].iloc[-1:], b[b.index > IS_END]]))}


def dump(obj: dict, tag: str) -> None:
    blob = base64.b64encode(gzip.compress(json.dumps(obj, ensure_ascii=False, default=str).encode(), 9)).decode()
    parts = [blob[i:i + 3000] for i in range(0, len(blob), 3000)]
    for i, p in enumerate(parts, 1):
        print(f"BT_DUMP {tag} {i}/{len(parts)} {p}", flush=True)


def monthly(eq: pd.Series) -> list:
    m = eq.dropna().resample("ME").last().dropna()
    return [[d.strftime("%Y-%m"), round(float(v), 2)] for d, v in m.items()]


def yearly(eq: pd.Series) -> dict:
    e = eq.dropna()
    y = e.resample("YE").last()
    first = e.iloc[0]
    out, prev = {}, first
    for d, v in y.items():
        out[str(d.year)] = round(float(v / prev - 1) * 100, 1)
        prev = v
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", default="us", choices=["us", "kr"])
    ap.add_argument("--start", default="2012-01-01")
    ap.add_argument("--sim-start", default="2014-01-01")
    ap.add_argument("--cache", default=str(ROOT / "trend_data" / "cache"))
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2)))
    ap.add_argument("--quick", action="store_true", help="변형을 줄여 빠르게(점검용)")
    ap.add_argument("--round2", action="store_true", help="2차: 시장 필터(앱/200일선/없음)·긴 청산·최대 종목 6/10")
    ap.add_argument("--keys", default="", help="이 변형들만 자세히(쉼표, 예: B:E1|ABC|M|XTM|P|V)")
    ap.add_argument("--round8", action="store_true", help="8차(한국): 단기 되돌림 매매 격자 + 다자산 시세 출력")
    ap.add_argument("--round7", action="store_true", help="7차(한국): 채택 아이디어 조합 + 앙상블 구성원(일별)")
    ap.add_argument("--round6", action="store_true", help="6차(한국): 기준 4개에서 아이디어 하나씩(필터·청산·국면·순위·낙폭·파킹·종목 수·크기·비용·진입·등급)")
    ap.add_argument("--daily", action="store_true", help="자세히 보기에 일별 자산 포함")
    ap.add_argument("--kr-delisted", action="store_true", help="한국: 상장폐지 종목 시세까지 넣어 생존 편향 제거")
    ap.add_argument("--round5", action="store_true", help="5차: 4차에서 좋았던 선정 필터 조합 × 크기 × 낙폭 관리")
    ap.add_argument("--round4", action="store_true", help="4차: 선정 필터(Stage1→2·이격·RS선·VCP)×낙폭 관리×크기")
    ap.add_argument("--round3", action="store_true", help="3차: 수익 극대화 레버(레버리지·여유 자산·집중·추가 매수·순위·지수 추세)")
    a = ap.parse_args()
    cache = Path(a.cache)
    cache.mkdir(parents=True, exist_ok=True)
    D = load_us(a.start, cache) if a.market == "us" else load_kr(a.start, cache, a.kr_delisted)
    S = build_candidates(D, a.market, pd.Timestamp(a.sim_start), a.workers)
    S["mkt_of"] = D["mkt"].reindex(S["syms"]).values if a.market == "kr" else None
    start_cash = 100_000.0 if a.market == "us" else 100_000_000.0
    prepare(S, start_cash, a.market)
    prepare_idle(S, D, a.market)
    if a.keys and "|SC" in a.keys:
        prepare_sectors(S, cache, a.market)
    if a.keys and ("B:W" in a.keys or "B:E1W" in a.keys):
        wn = sorted({k.split("|")[0][2:].replace("E1W", "W") for k in a.keys.split(",") if k.strip().startswith(("B:W", "B:E1W"))})
        build_stage(S, D, a.market, wn)
    if a.keys and any(t in a.keys for t in ("FD", "EN0", "EG", "EA", "NG25")):
        es = {k.strip().split("|")[0].split(":")[1] for k in a.keys.split(",") if k.strip().startswith("B:")}
        prepare_fund(S, cache, a.market, es)
    _G["S"] = S
    grid = []
    Es, Gs, Ms, Xs, Ps, Ss = (["E1", "E2", "E3", "E4"], ["A", "AB", "ABC"], [True, False], ["XA", "X50", "X21", "XT20", "XTR", "XH2R", "XTM"],
                              [True, False], ["V", "F8", "F12"])
    Ns, Fs, SLs, Bs = [5, 10, 20], ["W", "M"], [0, 10], [1, 2]
    if a.quick:
        Es, Gs, Ms, Xs, Ps, Ss = ["E1"], ["ABC"], [True], ["XA", "X50"], [True], ["V", "F8"]
        Ns, Fs, SLs, Bs = [10], ["W"], [0], [1, 2]
    if a.keys and not (a.round6 or a.round7 or a.round8):
        for k in [x.strip() for x in a.keys.split(",") if x.strip()]:
            grid.append(parse_key(k))
    elif a.round8:
        prepare_mr(S)
        for os_, tr, ex, mh, sl, np_, mode, rg, lq in itertools.product(["R5", "R10", "D3"], ["200", "-"], ["MA5", "R70"], [5, 10],
                                                                         [0.0, 0.1], [5, 10], ["C", "O"], ["-", "M"], [50, 200]):
            grid.append({"fam": "M", "OS": os_, "TR": tr, "EX": ex, "MH": mh, "SL": sl, "NP": np_, "MODE": mode, "RG": rg, "LQ": lq})
        if a.keys:
            for k in [x.strip() for x in a.keys.split(",") if x.strip()]:
                grid.append(parse_key(k))
    elif a.round7:
        seen7 = set()

        def add7(c):
            k = key_of(c)
            if k not in seen7:
                seen7.add(k)
                grid.append(c)
        b0 = parse_key("B:E1|ABC|M|XTM|1|V")
        for idle, rg, dd, lev, mpx, x in itertools.product([None, "KBOND"], ["", "BS2"], ["", "DDT", "DD2"], [1.0, 1.5, 2.0, 2.5, 3.0],
                                                        [6, 8], ["XTM", "XTMP"]):
            c = dict(b0, RG=rg, DD=dd, LEV=lev, MP=mpx, X=x)
            if idle:
                c["IDLE"] = idle
            add7(c)
        for ek in ["B:E1|ABC|M|XTM|1|V", "B:E2|AB|M|XTM|1|V|n10"]:
            for td, tp in [(10, 0.05), (10, 0.08), (15, 0.07), (20, 0.10)]:
                for lev in [1.0, 2.0]:
                    add7(dict(parse_key(ek), TD=td, TP=tp, IDLE="KBOND", RG="BS2", LEV=lev))
        for k in ["I:K200|L1|100|C", "I:K200|L1|BH|C", "I:K200|L2|100|C"]:
            add7(parse_key(k))
        if a.keys:
            for k in [x.strip() for x in a.keys.split(",") if x.strip()]:
                add7(parse_key(k))
    elif a.round6:
        anchors = ["B:E1|ABC|M|XTM|1|V|L2|DD1", "B:E2|AB|M|XTM|1|V|n10|L2.5|S:T12+D30|DD1", "B:E1|ABC|M|XTM|1|V",
                   "B:E2|AB|M|XTM|1|V|n10|S:T12|DD1"]
        seen = set()

        def add(c):
            k = key_of(c)
            if k not in seen:
                seen.add(k)
                grid.append(c)
        for ak in anchors:
            a0 = parse_key(ak)
            add(dict(a0))
            sel0 = a0.get("SEL", "")
            for tok in ["UD12", "UD15", "LQ100", "LQ300", "KP", "KQ", "P10", "V2", "TC5", "RSU", "T12", "X50", "D30", "RS85"]:
                if tok not in sel0.split("+"):
                    add(dict(a0, SEL=(sel0 + "+" + tok) if sel0 else tok))
            for x in ["XTME", "XTMB", "XTMP", "XTM150", "XTMR", "XT20", "X50", "XA"]:
                add(dict(a0, X=x))
            for d_, p_ in [(5, 0.03), (7, 0.04), (15, 0.07), (20, 0.10), (10, 0.03), (10, 0.08)]:
                add(dict(a0, TD=d_, TP=p_))
            for rg in ["BR", "BS1", "BS2"]:
                add(dict(a0, RG=rg))
            add(dict(a0, M=False))
            add(dict(a0, M="2"))
            for rk in ["T", "UD", "RS"]:
                add(dict(a0, RANK=rk))
            for dd in ["", "DD1", "DD2", "DD4", "DDT"]:
                add(dict(a0, DD=dd))
            for idle in ["RATE", "KBOND", "K200"]:
                if idle in S["ia_ret"]:
                    add(dict(a0, IDLE=idle))
            for mpx in [6, 10, 15]:
                add(dict(a0, MP=mpx))
            for lev in [1.0, 1.5, 2.0, 2.5, 3.0, 3.5]:
                add(dict(a0, LEV=lev))
            for cx in [0.001, 0.002]:
                add(dict(a0, CX=cx))
            for e in ["E1", "E2", "E3", "E4"]:
                add(dict(a0, E=e))
            for g in ["A", "AB", "ABC"]:
                add(dict(a0, G=g))
        if a.keys:
            for k in [x.strip() for x in a.keys.split(",") if x.strip()]:
                add(parse_key(k))
    elif a.round5:
        def bc5(k):
            e, g, mm, x, pp, ss, *rest = k.split("|")
            c = {"fam": "B", "E": e, "G": g, "M": "2" if mm == "2" else (mm == "M"), "X": x, "P": pp == "P", "S": ss}
            if rest:
                c["MP"] = int(rest[0][1:])
            return c
        if a.market == "us":
            bases = ["E2|A|-|XTR20|1|V", "E2|AB|-|XTR20|1|V|n10", "E4|AB|-|X150|1|F8|n10", "E2|A|-|X150|1|V"]
            sels = ["", "X50", "S12", "S12+X50", "S12+T12", "S12+X50+T12", "X25"]
            for b, sel, lev, dd, idle, conc in itertools.product(bases, sels, [1.0, 1.5, 2.0], ["", "DD1", "DD2"], [None, "SPY"], [0, 1]):
                c = bc5(b)
                c.update(SEL=sel, LEV=lev, DD=dd, IDLE=idle)
                if conc:
                    c.update(RK=3.0, MP=3, CWM=1.6)
                grid.append(c)
        else:
            bases = ["E1|ABC|M|XTM|1|V", "E2|AB|M|XTM|1|V|n10"]
            sels = ["", "T12", "X50", "D30", "T12+X50", "T12+D30", "X50+D30", "T12+X50+D30", "RS85+X50", "RS85+X50+T12"]
            for b, sel, lev, dd, mx in itertools.product(bases, sels, [1.0, 1.5, 2.0, 2.5, 3.0], ["", "DD1", "DD2"], [0, 1]):
                c = bc5(b)
                c.update(SEL=sel, LEV=lev, DD=dd, MX=mx)
                grid.append(c)
    elif a.round4:
        def bc4(k):
            e, g, mm, x, pp, ss, *rest = k.split("|")
            c = {"fam": "B", "E": e, "G": g, "M": "2" if mm == "2" else (mm == "M"), "X": x, "P": pp == "P", "S": ss}
            if rest:
                c["MP"] = int(rest[0][1:])
            return c
        if a.market == "us":
            bases = ["E4|AB|-|X150|1|F8|n10", "E2|A|-|XTR20|1|V", "E4|ABC|-|XTR20|1|F8|n10", "E1|ABC|M|XTM|1|V"]
        else:
            bases = ["E1|ABC|M|XTM|1|V", "E2|AB|M|XTM|1|V|n10", "E4|ABC|M|X150|1|F8|n10", "E1|ABC|-|XTR20|1|V"]
        sels = ["", "S12", "S6", "F40", "F120", "X25", "X50", "L100", "RL", "T8", "T12", "D30", "RS85", "RS90", "SB",
                "S12+RL", "S12+X50", "F120+RL", "RL+T12", "RL+RS90", "X50+RL", "S12+T12", "RS90+T12", "X25+RL",
                "F120+X50+RL", "S12+RL+T12", "RL+SB", "RS85+X50", "L100+RL", "S6+RL"]
        for b in bases:
            for sel, lev, dd, mx in itertools.product(sels, [1.0, 2.0], ["", "DD1", "DD2"], [0, 1]):
                c = bc4(b)
                c.update(SEL=sel, LEV=lev, DD=dd, MX=mx)
                grid.append(c)
    elif a.round3:
        def bc(k):
            e, g, mm, x, pp, ss, *rest = k.split("|")
            c = {"fam": "B", "E": e, "G": g, "M": "2" if mm == "2" else (mm == "M"), "X": x, "P": pp == "P", "S": ss}
            if rest:
                c["MP"] = int(rest[0][1:])
            return c
        if a.market == "us":
            bases = ["E4|AB|-|X150|1|F8|n10", "E2|A|-|XTR20|1|V", "E4|AB|-|XTR20|1|F8|n10", "E2|AB|-|XTR20|1|V|n10",
                     "E4|AB|-|XTM150|1|F8|n10", "E1|ABC|M|XA|P|V"]
            idles = [None, "SPY", "SPY~T", "SPY~H", "QQQ~T", "QQQ~2T"]
            assets = ["SPY", "QQQ"]
        else:
            bases = ["E1|ABC|M|XTM|1|V", "E2|AB|M|XTM|1|V|n10", "E2|AB|M|XT20|1|V", "E1|ABC|M|XTM150|1|V",
                     "E1|ABC|M|XTMR|1|V", "E1|ABC|M|XA|P|V"]
            idles = [None, "K200", "K200~T", "K200~H", "K200~2T"]
            assets = ["K200", "KQ"]
        idles = [x for x in idles if x is None or x.partition("~")[0] in S["ia_ret"]]
        concs = [(None, None, 1.0), (2.0, 4, 1.6), (3.0, 3, 1.6)]
        for b in bases:
            for idle, lev, (rk, mpx, cwm), wp, rank, mb in itertools.product(idles, [1.0, 1.5, 2.0], concs, [False, True], ["S", "RS"], [0, 1]):
                c = bc(b)
                if rk:
                    c.update(RK=rk, MP=mpx, CWM=cwm)
                c.update(LEV=lev, IDLE=idle, WP=wp, RANK=rank, MB=mb)
                grid.append(c)
        for A_ in [x for x in assets if x in S["ia_ret"]]:
            for L_ in (1, 2, 3):
                grid.append({"fam": "I", "A": A_, "L": L_, "F": "BH", "B": "C"})
                for F_, B_ in itertools.product(["200", "100", "50", "M"], ["C", "S"]):
                    grid.append({"fam": "I", "A": A_, "L": L_, "F": F_, "B": B_})
    elif a.round2:
        for E, G, M, X, P, S_, MP in itertools.product(["E1", "E2", "E4"], ["A", "AB", "ABC"], [True, "2", False],
                                                         ["XA", "XTM", "XTR", "XT20", "X150", "XTR20"], [True, False], ["V", "F8"], [6, 10]):
            grid.append({"fam": "B", "E": E, "G": G, "M": M, "X": X, "P": P, "S": S_, "MP": MP})
    else:
        for E, G, M, X, P, S_ in itertools.product(Es, Gs, Ms, Xs, Ps, Ss):
            grid.append({"fam": "B", "E": E, "G": G, "M": M, "X": X, "P": P, "S": S_})
        for N_, F_, M, SL_, B_ in itertools.product(Ns, Fs, [True, False], SLs, Bs):
            grid.append({"fam": "R", "N": N_, "F": F_, "M": M, "SL": SL_, "B": B_})
    say(f"매매법 변형 {len(grid)}개 모의 매매 시작")
    t1 = time.time()
    results = []
    if a.workers > 1 and "fork" in mp.get_all_start_methods():          # 연구용 일괄 시험(윈도우에선 한 프로세스로)
        with ProcessPoolExecutor(max_workers=a.workers, mp_context=mp.get_context("fork")) as ex:
            for k, r in enumerate(ex.map(_run_one, grid, chunksize=2), 1):
                results.append(r)
                if k % 24 == 0:
                    say(f"  {k}/{len(grid)}")
    else:
        results = [_run_one(c) for c in grid]
    say(f"모의 매매 끝 ({time.time() - t1:.0f}초)")
    for r in results:
        r["key"] = key_of(r["cfg"])
    dates = S["dates"]
    bm = bench_metrics(D["bench"], dates[S["i0"]:])

    def mar(r, part):
        x = r[part].get("mar")
        return x if x is not None and (r[part].get("trades", 0) >= 30 or r["cfg"].get("fam") == "I") else -9

    top_is = sorted(results, key=lambda r: mar(r, "is"), reverse=True)[:8]
    top_full = sorted(results, key=lambda r: mar(r, "full"), reverse=True)[:5]
    top_is_r = sorted([r for r in results if r["cfg"].get("fam") == "R"], key=lambda r: mar(r, "is"), reverse=True)[:3]
    top_is_b = sorted([r for r in results if r["cfg"].get("fam") != "R"], key=lambda r: mar(r, "is"), reverse=True)[:3]
    base_cfg = {"fam": "B", "E": "E1", "G": "ABC", "M": True, "X": "XA", "P": True, "S": "V"}
    detail_keys = ({key_of(base_cfg)} | {r["key"] for r in top_is[:5]} | {r["key"] for r in top_full[:3]}
                   | {r["key"] for r in top_is_r} | {r["key"] for r in top_is_b})
    if a.keys:
        detail_keys = {key_of(parse_key(k.strip())) for k in a.keys.split(",") if k.strip()} if (a.round6 or a.round7 or a.round8) else {r["key"] for r in results}
    if a.round3 or a.round4 or a.round5 or a.round6 or a.round7 or a.round8:
        def cg(r, part):
            return r[part].get("cagr", -99) if r[part] else -99
        ok_dd = [r for r in results if r["is"] and r["is"].get("mdd", -100) > -40]
        detail_keys = ({r["key"] for r in sorted(ok_dd, key=lambda r: cg(r, "is"), reverse=True)[:12]}
                       | {r["key"] for r in sorted(results, key=lambda r: cg(r, "full"), reverse=True)[:8]}
                       | {r["key"] for r in sorted(results, key=lambda r: mar(r, "is"), reverse=True)[:6]})
        if a.keys:
            detail_keys |= {key_of(parse_key(k.strip())) for k in a.keys.split(",") if k.strip()}
    details = {}
    for r in results:
        if r["key"] in detail_keys:
            res = SIMS[r["cfg"].get("fam", "B")](r["cfg"], S, log_trades=True)
            eq = pd.Series(res["eq"], index=dates).iloc[S["i0"]:]
            why = {}
            for t in res["trades"]:
                why[t["why"]] = why.get(t["why"], 0) + 1
            tr = res["trades"]
            rets = np.array([t["ret"] for t in tr]) if tr else np.array([0.0])
            ddm_ = ((eq / eq.cummax() - 1) * 100).resample("ME").min()
            details[r["key"]] = {"monthly": monthly(eq), "yearly": yearly(eq), "exit_reasons": why,
                                 "dd_monthly": [[d_.strftime("%Y-%m"), round(float(v_), 2)] for d_, v_ in ddm_.dropna().items()],
                                 "ret_pct": {q: round(float(np.percentile(rets, q)) * 100, 1) for q in (5, 25, 50, 75, 95)},
                                 "big_winners": int((rets >= 0.5).sum()), "n": int(len(tr)),
                                 "share_top10": round(float(np.sort(rets)[-10:].sum() / max(1e-9, rets[rets > 0].sum())) * 100, 1),
                                 "trades_first": res["trades"][:15], "trades_last": res["trades"][-15:],
                                 "best": sorted(res["trades"], key=lambda t: -t["ret"])[:8],
                                 "worst": sorted(res["trades"], key=lambda t: t["ret"])[:8]}
            details[r["key"]]["expo_max"] = round(float(res.get("expo_max", 0)) * 100, 1)
            details[r["key"]]["expo_over100"] = round(float(res.get("expo_over", 0)) * 100, 1)
            if a.daily:
                ed = eq.dropna()
                details[r["key"]]["daily"] = [round(float(v_) / float(ed.iloc[0]), 5) for v_ in ed.values]
                details[r["key"]]["daily_d0"] = str(ed.index[0].date())
                details[r["key"]]["trades_all"] = [{k_: t_[k_] for k_ in ("in", "out", "ret", "days", "why")} for t_ in res["trades"]]
    b = D["bench"].reindex(dates[S["i0"]:]).ffill()
    out = {"market": a.market, "start": a.start, "sim_start": str(dates[S["i0"]].date()), "end": str(dates[-1].date()),
           "is_end": str(IS_END.date()), "symbols": int(len(S["syms"])), "bench_name": D["bench_name"],
           "bench": bm, "bench_monthly": monthly(b / b.dropna().iloc[0] * start_cash), "bench_yearly": yearly(b),
           "bench_dd_monthly": [[d_.strftime("%Y-%m"), round(float(v_), 2)] for d_, v_ in ((b / b.cummax() - 1) * 100).resample("ME").min().dropna().items()],
           "pool_daily_avg": round(float(S["pool_daily"][S["pool_daily"].index >= dates[S["i0"]]].mean()), 1),
           "signals": {e: int(sum(len(v) for v in S["cbd"][e].values())) for e in S["cbd"]},
           "entry_names": ENTRY, "exit_names": EXIT, "base_key": key_of(base_cfg),
           "rot_note": "R:N=보유 종목 수, W/M=주·월 리밸런스, M=시장 필터, SL=손절%, B=유지 순위 배수",
           "results": [{"key": r["key"], "cfg": r["cfg"], "full": r["full"], "is": r["is"], "oos": r["oos"], "exposure": r["exposure"], "yr": r["yr"]}
                       for r in results],
           "details": details, "secs": round(time.time() - T0)}
    if a.daily:
        bd = b.dropna()
        out["bench_daily"] = [round(float(v_) / float(bd.iloc[0]), 5) for v_ in bd.values]
        out["bench_daily_d0"] = str(bd.index[0].date())
        out["dates_daily"] = [str(d_.date()) for d_ in dates[S["i0"]:]]
        ad_ = {}
        for k_, v_ in (D.get("assets") or {}).items():
            x_ = v_.reindex(v_.index.union(dates)).ffill().reindex(dates[S["i0"]:])
            ad_[k_] = [None if v2 != v2 else float(f"{v2:.6g}") for v2 in x_.values]
        out["assets_daily"] = ad_
        out["assets_long"] = {k_: [[str(d_.date()), float(f"{v2:.6g}")] for d_, v2 in v_.items() if v2 == v2]
                              for k_, v_ in (D.get("assets_long") or {}).items()}
    states = {k: v.reindex(dates).ffill() for k, v in S["states"].items()}
    out["state_share"] = {k: {s: round(float((v.iloc[S["i0"]:] == s).mean()) * 100, 1) for s in MULT} for k, v in states.items()}
    # 사람이 읽는 요약
    say(f"벤치마크 {D['bench_name']}: 전체 {bm['full']} / 표본 안 {bm['is']} / 표본 밖 {bm['oos']}")
    say("── 표본 안(~2021) MAR 상위 ──")
    for r in top_is:
        say(f"  {r['key']:<24} IS {r['is']} | OOS {r['oos']} | FULL {r['full']}")
    base = next((r for r in results if r["key"] == key_of(base_cfg)), None)
    if base:
        say(f"앱 기본 규칙 {base['key']}: IS {base['is']} | OOS {base['oos']} | FULL {base['full']}")
    for r in top_is_r:
        say(f"  로테이션 {r['key']:<24} IS {r['is']} | OOS {r['oos']} | FULL {r['full']}")
    dump(out, a.market)
    say("완료")
    return 0


SIMS.update(B=simulate, R=simulate_rot, I=simulate_ix, M=simulate_mr)

if __name__ == "__main__":
    sys.exit(main())
