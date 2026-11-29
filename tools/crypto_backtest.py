"""코인 추세추종 백테스트(GitHub 서버에서 실행, 개발용).

규칙(주식 프로그램과 같은 뼈대):
  · 피벗·마지막 수축 저점: trend_screener.base_series (봉마다 흘려 계산, 미래 정보 없음)
  · 진입: 종가가 처음으로 직전 피벗 위로 마감 + 거래대금 50일 평균의 1.5배 이상 → 그날 종가에 매수
  · 손절: 마지막 수축 저점(직전 봉 기준). 손절폭이 25%를 넘으면 건너뜀
  · 청산: 장중 손절가 이탈(갭이면 시가), 또는 종가가 50일선 아래 → 다음 날 시가
  · 수수료·슬리피지: 한쪽 0.2%
규칙 묶음:
  A 돌파만
  B 돌파 + 트렌드 템플릿(종가>50>150>200일선, 200일선 상승, 52주 고가 25% 이내, 저가 대비 +30%)
  C B + 비트코인 대비 3개월 초과 성과
  D C + 비트코인 추세(종가>50일선>200일선)   ← 앱에 넣을 기본 규칙 후보
그 뒤 D의 거래를 롱숏 비율·미결제약정·펀딩비·락업 해제·프로토콜 수익으로 나눠 기대값을 비교합니다.
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import io
import json
import math
import os
import re
import sys
import time
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trend_screener as ts  # noqa: E402

START = pd.Timestamp("2021-06-01")          # 지표 계산용 시작(200일선 확보)
TEST_FROM = pd.Timestamp("2022-06-01")      # 성과 측정 시작(롱숏 자료가 안정적으로 있는 시점)
END = pd.Timestamp(os.environ.get("BT_END", (dt.date.today() - dt.timedelta(days=1)).isoformat()))
COST = 0.002
MAX_STOP = 0.25
MIN_VALUE = 500_000.0                        # 20일 평균 거래대금 하한(달러): 사실상 거래 불가 구간만 제외
CACHE = Path(os.environ.get("BT_CACHE", "bt_cache"))
OUT = Path(os.environ.get("BT_OUT", "bt_out"))
CACHE.mkdir(parents=True, exist_ok=True)
OUT.mkdir(parents=True, exist_ok=True)
S = requests.Session()
S.headers["User-Agent"] = "TrendTerminal-backtest/1.0"
STABLE = {"USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "EUR", "GBP", "AEUR", "USDE", "XUSD", "USD1", "BFUSD",
          "RLUSD", "PAXG", "EURI", "USDS", "PYUSD", "UST", "USTC", "SUSD", "GUSD", "IDRT", "BIDR", "TRY", "BRL", "AUD"}
T0 = time.time()


def log(*a):
    print(f"[{time.time() - T0:6.0f}s]", *a, flush=True)


def get(url, tries=4, timeout=40):
    for i in range(tries):
        try:
            r = S.get(url, timeout=timeout)
            if r.status_code == 200:
                return r
            if r.status_code in (404, 403):
                return None
            if r.status_code in (418, 429):
                time.sleep(5 * (i + 1))
                continue
        except Exception:  # noqa: BLE001
            time.sleep(1 + i)
    return None


def cached(name, fetch):
    p = CACHE / name
    if p.exists():
        return p.read_bytes()
    b = fetch()
    if b is not None:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b)
    return b


def s3_list(prefix):
    """S3 목록(1000개씩): (파일 키 목록, 하위 폴더 목록)."""
    keys, prefixes, marker = [], [], ""
    while True:
        url = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix=" + prefix + (f"&marker={marker}" if marker else "")
        r = get(url)
        if r is None:
            break
        t = r.text
        k = re.findall(r"<Contents><Key>([^<]+)</Key>", t)
        pr = re.findall(r"<CommonPrefixes><Prefix>([^<]+)</Prefix></CommonPrefixes>", t)
        keys += k
        prefixes += pr
        if "<IsTruncated>true</IsTruncated>" not in t:
            break
        nm = re.findall(r"<NextMarker>([^<]+)</NextMarker>", t)
        marker = nm[0] if nm else max((k[-1:] + pr[-1:]) or [""])
        if not marker:
            break
    return keys, prefixes


# ───────────────────────── 1. 종목과 일봉 ─────────────────────────
def universe():
    info = json.loads(cached("exchangeInfo.json", lambda: (get("https://data-api.binance.vision/api/v3/exchangeInfo?permissions=SPOT") or type("x", (), {"content": b"{}"})).content))
    active = {s["symbol"]: s["baseAsset"] for s in info.get("symbols", []) if s["quoteAsset"] == "USDT" and s["status"] == "TRADING"}
    _, pre = s3_list("data/spot/monthly/klines/")
    allsym = [p.rstrip("/").split("/")[-1] for p in pre]
    usdt = [s for s in allsym if s.endswith("USDT")]
    out = {}
    for s in usdt:
        base = active.get(s, s[:-4])
        if base in STABLE or re.search(r"(UP|DOWN|BULL|BEAR)$", base) and len(base) > 4:
            continue
        out[s] = {"base": base, "active": s in active}
    log(f"종목: 보관소 USDT {len(usdt)}개 → 스테이블·레버리지 토큰 제외 {len(out)}개 (현재 거래 중 {sum(v['active'] for v in out.values())})")
    return out


def klines_api(sym):
    rows, start = [], int(START.timestamp() * 1000)
    while True:
        r = get(f"https://data-api.binance.vision/api/v3/klines?symbol={sym}&interval=1d&startTime={start}&limit=1000")
        if r is None:
            break
        j = r.json()
        if not j:
            break
        rows += j
        if len(j) < 1000:
            break
        start = j[-1][0] + 86400000
    return rows


def klines_zip(sym):
    keys, _ = s3_list(f"data/spot/monthly/klines/{sym}/1d/")
    rows = []
    for k in keys:
        if not k.endswith(".zip"):
            continue
        m = re.search(r"(\d{4})-(\d{2})\.zip$", k)
        if not m or pd.Timestamp(f"{m.group(1)}-{m.group(2)}-01") < START - pd.Timedelta(days=31):
            continue
        b = cached("k/" + k.split("/")[-1], lambda k=k: (get("https://data.binance.vision/" + k) or type("x", (), {"content": None})).content)
        if not b:
            continue
        z = zipfile.ZipFile(io.BytesIO(b))
        for line in z.read(z.namelist()[0]).decode().splitlines():
            p = line.split(",")
            if p and p[0].isdigit():
                rows.append(p)
    return rows


def to_frame(rows):
    if not rows:
        return None
    a = np.array([[float(x) for x in r[:8]] for r in rows])
    t = a[:, 0]
    t = np.where(t > 1e14, t / 1000, t)                     # 2025년부터 보관소는 마이크로초
    idx = pd.to_datetime(t, unit="ms").normalize()
    df = pd.DataFrame({"o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4], "qv": a[:, 7]}, index=idx)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df[(df.index >= START) & (df.index <= END)]


def load_all(uni):
    def one(item):
        sym, meta = item
        try:
            rows = klines_api(sym) if meta["active"] else klines_zip(sym)
            return sym, to_frame(rows)
        except Exception:  # noqa: BLE001
            return sym, None
    out = {}
    with cf.ThreadPoolExecutor(12) as ex:
        for i, (sym, df) in enumerate(ex.map(one, uni.items()), 1):
            if df is not None and len(df) >= 260:
                out[sym] = df
            if i % 200 == 0:
                log(f"  일봉 {i}/{len(uni)}")
    log(f"일봉 확보: {len(out)}개(260일 이상)")
    return out


# ───────────────────────── 2. 신호와 거래 ─────────────────────────
def indicators(df):
    c = df["c"]
    d = pd.DataFrame(index=df.index)
    d["sma50"], d["sma150"], d["sma200"] = c.rolling(50).mean(), c.rolling(150).mean(), c.rolling(200).mean()
    d["hi52"], d["lo52"] = df["h"].rolling(365, min_periods=200).max(), df["l"].rolling(365, min_periods=200).min()
    d["val20"] = df["qv"].rolling(20).mean()
    d["val50"] = df["qv"].rolling(50).mean()
    d["ret63"] = c / c.shift(63) - 1
    tr_ = pd.concat([df["h"] - df["l"], (df["h"] - c.shift()).abs(), (df["l"] - c.shift()).abs()], axis=1).max(axis=1)
    d["atr"] = tr_.rolling(14).mean()
    tt = (c > d["sma50"]) & (d["sma50"] > d["sma150"]) & (d["sma150"] > d["sma200"]) & \
         (d["sma200"] > d["sma200"].shift(20)) & (c >= 0.75 * d["hi52"]) & (c >= 1.3 * d["lo52"])
    d["tt"] = tt
    bs = ts.base_series(df["h"].values, df["l"].values)
    d["pivot"], d["low_since"] = bs["pivot"], bs["low_since"]
    return d


DIAG = {"돌파": 0, "거래량 통과": 0, "유동성 통과": 0, "손절폭 통과": 0}


def trades_for(sym, df, d, btc, stop_mode="base"):
    c, o, lo = df["c"].values, df["o"].values, df["l"].values
    piv, ls = d["pivot"].values, d["low_since"].values
    sma50 = d["sma50"].values
    idx = df.index
    out, t, n = [], 1, len(df)
    while t < n:
        if idx[t] < TEST_FROM or np.isnan(piv[t - 1]) or np.isnan(ls[t - 1]):
            t += 1
            continue
        brk = c[t] > piv[t - 1] and c[t - 1] <= piv[t - 1]
        vol_ok = df["qv"].iat[t] >= 1.5 * d["val50"].iat[t] if not np.isnan(d["val50"].iat[t]) else False
        liq = d["val20"].iat[t] >= MIN_VALUE
        if stop_mode == "base":
            DIAG["돌파"] += brk
            DIAG["거래량 통과"] += brk and vol_ok
            DIAG["유동성 통과"] += brk and vol_ok and liq
        if not (brk and vol_ok and liq):
            t += 1
            continue
        entry = c[t] * (1 + COST)
        stop = ls[t - 1]
        if stop_mode == "atr" and not np.isnan(d["atr"].iat[t]):
            stop = max(stop, entry - 2.5 * d["atr"].iat[t])     # 수축 저점과 2.5×ATR 중 가까운 쪽
        risk = (entry - stop) / entry
        if not (0 < risk <= MAX_STOP):
            t += 1
            continue
        if stop_mode == "base":
            DIAG["손절폭 통과"] += 1
        day = idx[t]
        b = btc.loc[day] if day in btc.index else None
        feat = {"tt": bool(d["tt"].iat[t]), "rs_btc": bool(b is not None and d["ret63"].iat[t] > b["ret63"]),
                "btc_up": bool(b is not None and b["c"] > b["sma50"] > b["sma200"])}
        # 청산
        j, exit_px, why = t + 1, None, ""
        while j < n:
            if lo[j] <= stop:
                exit_px, why = min(o[j], stop), "손절"
                break
            if c[j] < sma50[j] and j + 1 < n:
                exit_px, why = o[j + 1], "50일선"
                j += 1
                break
            j += 1
        if exit_px is None:
            exit_px, why, j = c[-1], "보유 중", n - 1
        exit_px *= (1 - COST)
        ret = exit_px / entry - 1
        out.append({"sym": sym, "date": day.strftime("%Y-%m-%d"), "exit": idx[min(j, n - 1)].strftime("%Y-%m-%d"),
                    "entry": entry, "stop": stop, "risk": risk, "ret": ret, "R": ret / risk, "why": why,
                    "days": int(min(j, n - 1) - t), **feat})
        t = j + 1                                           # 보유 중에는 같은 코인 재진입 없음
    return out


def stats(tr, label):
    if not tr:
        return {"규칙": label, "거래": 0}
    r = np.array([x["ret"] for x in tr])
    R = np.array([x["R"] for x in tr])
    w = r > 0
    gp, gl = r[w].sum(), -r[~w].sum()
    return {"규칙": label, "거래": len(tr), "승률%": round(100 * w.mean(), 1), "평균수익%": round(100 * r.mean(), 2),
            "평균이익%": round(100 * r[w].mean(), 1) if w.any() else 0, "평균손실%": round(100 * r[~w].mean(), 1) if (~w).any() else 0,
            "기대값R": round(R.mean(), 3), "중앙값R": round(float(np.median(R)), 3), "손익비(PF)": round(gp / gl, 2) if gl > 0 else None,
            "최대R": round(R.max(), 1), "상위5%거래의수익비중%": round(100 * np.sort(r)[::-1][:max(1, len(r) // 20)].sum() / r[w].sum(), 1) if w.any() else None,
            "평균보유일": round(float(np.mean([x["days"] for x in tr])), 1)}


def portfolio(tr, prices, risk_pct=0.01, max_pos=10, max_w=0.2):
    """계좌 시뮬레이션: 거래마다 계좌의 1%를 손절 위험으로, 종목당 최대 20%, 동시 최대 10개."""
    days = pd.date_range(TEST_FROM, END, freq="D")
    ev = sorted(tr, key=lambda x: (x["date"], -x["R"] * 0))     # 같은 날은 입력 순서
    by_day = {}
    for x in ev:
        by_day.setdefault(x["date"], []).append(x)
    cash, eq_curve, open_pos = 1.0, [], []
    for day in days:
        ds = day.strftime("%Y-%m-%d")
        still = []
        for p in open_pos:                                       # 청산
            if p["exit"] <= ds:
                cash += p["units"] * p["entry"] * (1 + p["ret"])
            else:
                still.append(p)
        open_pos = still
        # 평가
        val = cash
        for p in open_pos:
            px = prices[p["sym"]]["c"]
            last = px[:day].iloc[-1] if len(px[:day]) else p["entry"]
            val += p["units"] * last
        for x in by_day.get(ds, []):
            if len(open_pos) >= max_pos:
                break
            size = min(risk_pct * val / x["risk"], max_w * val, cash)
            if size <= 0:
                continue
            units = size / x["entry"]
            cash -= size
            open_pos.append({**x, "units": units})
        eq_curve.append(val)
    eq = pd.Series(eq_curve, index=days)
    yrs = (days[-1] - days[0]).days / 365.25
    dd = (eq / eq.cummax() - 1).min()
    return {"최종배수": round(eq.iloc[-1], 2), "연복리%": round(100 * (eq.iloc[-1] ** (1 / yrs) - 1), 1),
            "최대낙폭%": round(100 * dd, 1)}, eq


# ───────────────────────── 3. 추가 지표 ─────────────────────────
def futures_symbols():
    _, pre = s3_list("data/futures/um/daily/metrics/")
    return {p.rstrip("/").split("/")[-1] for p in pre}


def metrics_day(fsym, day):
    name = f"m/{fsym}-{day}.csv"
    p = CACHE / name
    if p.exists():
        txt = p.read_text()
    else:
        r = get(f"https://data.binance.vision/data/futures/um/daily/metrics/{fsym}/{fsym}-metrics-{day}.zip")
        if r is None:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("")
            return None
        z = zipfile.ZipFile(io.BytesIO(r.content))
        txt = z.read(z.namelist()[0]).decode()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt)
    if not txt:
        return None
    vals = {"oi": [], "top_acc": [], "top_pos": [], "glob": [], "taker": []}
    for line in txt.splitlines()[1:]:
        q = [x.strip('"') for x in line.split(",")]
        if len(q) < 8:
            continue
        for k, i in (("oi", 3), ("top_acc", 4), ("top_pos", 5), ("glob", 6), ("taker", 7)):
            try:
                vals[k].append(float(q[i]))
            except ValueError:
                pass
    return {k: (float(np.mean(v)) if v else np.nan) for k, v in vals.items()}


def add_positioning(tr, fut):
    need = set()
    for x in tr:
        base = x["sym"][:-4]
        fs = next((f for f in (f"{base}USDT", f"1000{base}USDT", f"1000000{base}USDT") if f in fut), None)
        x["fsym"] = fs
        if fs:
            d0 = pd.Timestamp(x["date"])
            for k in range(1, 15):
                need.add((fs, (d0 - pd.Timedelta(days=k)).strftime("%Y-%m-%d")))
    log(f"롱숏 자료 필요: 거래 {sum(1 for x in tr if x['fsym'])}건, 파일 {len(need)}개")
    got = {}
    with cf.ThreadPoolExecutor(24) as ex:
        for i, (k, v) in enumerate(zip(need, ex.map(lambda a: metrics_day(*a), need)), 1):
            got[k] = v
            if i % 3000 == 0:
                log(f"  롱숏 파일 {i}/{len(need)}")
    for x in tr:
        if not x["fsym"]:
            continue
        d0 = pd.Timestamp(x["date"])
        def avg(key, a, b):
            v = [got.get((x["fsym"], (d0 - pd.Timedelta(days=k)).strftime("%Y-%m-%d"))) for k in range(a, b + 1)]
            v = [y[key] for y in v if y and not math.isnan(y[key])]
            return float(np.mean(v)) if v else np.nan
        for key in ("top_pos", "top_acc", "glob", "oi", "taker"):
            x[key + "_7"], x[key + "_prev7"] = avg(key, 1, 7), avg(key, 8, 14)
    return tr


def coingecko_map():
    m = {}
    for page in range(1, 5):
        r = get(f"https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&per_page=250&page={page}", tries=6)
        if r is None:
            break
        for c in r.json():
            m.setdefault(c["symbol"].upper(), c)                # 시가총액 큰 쪽이 먼저
        time.sleep(6)
    return m


def add_fundamentals(tr):
    cg = coingecko_map()
    log(f"코인게코 매핑: {len(cg)}개")
    em = json.loads(cached("emissionsIndex.json", lambda: (get("https://defillama-datasets.llama.fi/emissionsIndex", timeout=120) or type("x", (), {"content": b"{}"})).content)).get("data", [])
    em_by_gecko = {e.get("gecko_id"): e for e in em if e.get("gecko_id")}
    prots = json.loads(cached("protocols.json", lambda: (get("https://api.llama.fi/protocols", timeout=120) or type("x", (), {"content": b"[]"})).content))
    slug_by_gecko = {}
    for p in prots:
        if p.get("gecko_id"):
            slug_by_gecko.setdefault(p["gecko_id"], []).append(p.get("slug"))
    syms = {x["sym"][:-4] for x in tr}
    gid = {b: cg[b]["id"] for b in syms if b in cg}
    # 해제 일정: 프로토콜별 문서화 자료 → 날짜별 유통량
    circ = {}

    def em_series(g):
        e = em_by_gecko.get(g)
        slug = (e or {}).get("protocolSlug") or (e or {}).get("protocolId")
        if not e or not slug:
            return g, None
        b = cached(f"em/{slug}.json", lambda: (get(f"https://defillama-datasets.llama.fi/emissions/{slug}", timeout=60) or type("x", (), {"content": None})).content)
        if not b:
            return g, None
        try:
            j = json.loads(b)
            tot = {}
            for cat in (j.get("documentedData") or {}).get("data", []):
                for pt in cat.get("data", []):
                    tot[pt["timestamp"]] = tot.get(pt["timestamp"], 0.0) + float(pt.get("unlocked") or 0)
            if not tot:
                return g, None
            s = pd.Series(tot).sort_index()
            s.index = pd.to_datetime(s.index, unit="s").normalize()
            return g, s[~s.index.duplicated(keep="last")]
        except Exception:  # noqa: BLE001
            return g, None
    with cf.ThreadPoolExecutor(8) as ex:
        for g, s in ex.map(em_series, set(gid.values())):
            if s is not None:
                circ[g] = s
    # 수익: 프로토콜 일별 수익
    rev = {}

    def rev_series(g):
        for slug in (slug_by_gecko.get(g) or [])[:3]:
            b = cached(f"rev/{slug}.json", lambda slug=slug: (get(f"https://api.llama.fi/summary/fees/{slug}?dataType=dailyRevenue", timeout=60) or type("x", (), {"content": b"{}"})).content)
            try:
                ch = json.loads(b).get("totalDataChart") or []
            except Exception:  # noqa: BLE001
                ch = []
            if len(ch) > 400:
                s = pd.Series({pd.Timestamp(int(t), unit="s").normalize(): float(v) for t, v in ch})
                return g, s.sort_index()
        return g, None
    with cf.ThreadPoolExecutor(8) as ex:
        for g, s in ex.map(rev_series, set(gid.values())):
            if s is not None:
                rev[g] = s
    log(f"해제 일정 매핑 {len(circ)}개, 수익 매핑 {len(rev)}개")
    for x in tr:
        g = gid.get(x["sym"][:-4])
        d0 = pd.Timestamp(x["date"])
        x["unlock30"] = np.nan
        if g in circ:
            s = circ[g]
            now, fut = s[:d0], s[:d0 + pd.Timedelta(days=30)]
            if len(now) and now.iloc[-1] > 0 and len(fut):
                x["unlock30"] = fut.iloc[-1] / now.iloc[-1] - 1
        x["rev_yoy"] = np.nan
        if g in rev:
            s = rev[g]
            a = s[d0 - pd.Timedelta(days=30):d0 - pd.Timedelta(days=1)].sum()
            b = s[d0 - pd.Timedelta(days=395):d0 - pd.Timedelta(days=366)].sum()
            if b > 0 and len(s[:d0 - pd.Timedelta(days=366)]) > 0:
                x["rev_yoy"] = a / b - 1
    return tr


def split(tr, label, cond_map):
    rows = []
    for name, f in cond_map.items():
        sub = [x for x in tr if f(x)]
        rows.append({"묶음": label, "조건": name, **{k: v for k, v in stats(sub, "").items() if k != "규칙"}})
    return rows


def main():
    uni = universe()
    prices = load_all(uni)
    btc = prices["BTCUSDT"].copy()
    bi = indicators(btc)
    btc = pd.DataFrame({"c": btc["c"], "sma50": bi["sma50"], "sma200": bi["sma200"], "ret63": bi["ret63"]})
    alltr, atrtr = [], []
    ind = {}
    for i, (sym, df) in enumerate(prices.items(), 1):
        try:
            ind[sym] = indicators(df)
            alltr += trades_for(sym, df, ind[sym], btc, "base")
            atrtr += trades_for(sym, df, ind[sym], btc, "atr")
        except Exception as e:  # noqa: BLE001
            log(f"  {sym} 계산 실패 {e!r}")
        if i % 200 == 0:
            log(f"  신호 {i}/{len(prices)}")
    log(f"돌파 단계별 건수: {DIAG}")
    log(f"돌파 거래(규칙 A): 수축 저점 손절 {len(alltr)}건, ATR 손절 {len(atrtr)}건")
    A = alltr
    B = [x for x in A if x["tt"]]
    C = [x for x in B if x["rs_btc"]]
    D = [x for x in C if x["btc_up"]]
    A2 = atrtr
    B2 = [x for x in A2 if x["tt"]]
    C2 = [x for x in B2 if x["rs_btc"]]
    D2 = [x for x in C2 if x["btc_up"]]
    rules = [stats(A, "A 돌파만"), stats(B, "B +트렌드 템플릿"), stats(C, "C +비트코인 대비 강도"), stats(D, "D +비트코인 상승 추세"),
             stats(A2, "A' 돌파만(ATR 손절)"), stats(B2, "B' +트렌드 템플릿(ATR)"), stats(C2, "C' +비트코인 대비 강도(ATR)"), stats(D2, "D' +비트코인 상승 추세(ATR)")]
    port = {}
    for lab, tr in (("A", A), ("B", B), ("C", C), ("D", D), ("A'", A2), ("B'", B2), ("C'", C2), ("D'", D2)):
        port[lab], eq = portfolio(tr, prices)
        if lab == "D":
            eqD = eq
    bh = btc["c"][TEST_FROM:END]
    yrs = (bh.index[-1] - bh.index[0]).days / 365.25
    port["비트코인 보유"] = {"최종배수": round(bh.iloc[-1] / bh.iloc[0], 2), "연복리%": round(100 * ((bh.iloc[-1] / bh.iloc[0]) ** (1 / yrs) - 1), 1),
                         "최대낙폭%": round(100 * (bh / bh.cummax() - 1).min(), 1)}
    yearly = []
    for y in sorted({x["date"][:4] for x in D}):
        yearly.append({"연도": y, **{k: v for k, v in stats([x for x in D if x["date"][:4] == y], "").items() if k != "규칙"}})
    # 추가 지표는 C(시장 필터 전) 기준으로 표본을 넉넉히, D도 따로
    fut = futures_symbols()
    log(f"선물(롱숏) 종목: {len(fut)}개")
    X = add_positioning(A2, fut)
    X = add_fundamentals(X)
    chg = lambda x, k: (x.get(k + "_7", np.nan) / x.get(k + "_prev7", np.nan) - 1) if x.get(k + "_prev7") else np.nan  # noqa: E731
    nn = lambda v: v is not None and not (isinstance(v, float) and math.isnan(v))  # noqa: E731
    pos = []
    pos += split(X, "탑트레이더 포지션 롱숏(7일 변화)", {
        "자료 있음 전체": lambda x: nn(chg(x, "top_pos")),
        "상승(+5% 이상)": lambda x: nn(chg(x, "top_pos")) and chg(x, "top_pos") > 0.05,
        "보합": lambda x: nn(chg(x, "top_pos")) and -0.05 <= chg(x, "top_pos") <= 0.05,
        "하락(-5% 이하)": lambda x: nn(chg(x, "top_pos")) and chg(x, "top_pos") < -0.05})
    pos += split(X, "전체 사용자 롱숏(7일 변화)", {
        "상승(+5% 이상)": lambda x: nn(chg(x, "glob")) and chg(x, "glob") > 0.05,
        "보합": lambda x: nn(chg(x, "glob")) and -0.05 <= chg(x, "glob") <= 0.05,
        "하락(-5% 이하)": lambda x: nn(chg(x, "glob")) and chg(x, "glob") < -0.05})
    pos += split(X, "탑트레이더 vs 일반 엇갈림", {
        "탑 상승·일반 하락(가설: 좋음)": lambda x: nn(chg(x, "top_pos")) and nn(chg(x, "glob")) and chg(x, "top_pos") > 0 and chg(x, "glob") < 0,
        "탑 하락·일반 상승(가설: 나쁨)": lambda x: nn(chg(x, "top_pos")) and nn(chg(x, "glob")) and chg(x, "top_pos") < 0 and chg(x, "glob") > 0,
        "같은 방향": lambda x: nn(chg(x, "top_pos")) and nn(chg(x, "glob")) and chg(x, "top_pos") * chg(x, "glob") >= 0})
    pos += split(X, "전체 사용자 롱숏 수준", {
        "1 미만(숏 우세)": lambda x: nn(x.get("glob_7")) and x["glob_7"] < 1,
        "1~2": lambda x: nn(x.get("glob_7")) and 1 <= x["glob_7"] < 2,
        "2 이상(롱 쏠림)": lambda x: nn(x.get("glob_7")) and x["glob_7"] >= 2})
    pos += split(X, "미결제약정(7일 변화)", {
        "급증(+30% 이상)": lambda x: nn(chg(x, "oi")) and chg(x, "oi") > 0.3,
        "증가(0~30%)": lambda x: nn(chg(x, "oi")) and 0 <= chg(x, "oi") <= 0.3,
        "감소": lambda x: nn(chg(x, "oi")) and chg(x, "oi") < 0})
    pos += split(X, "선물 상장 여부", {"선물 있음": lambda x: bool(x.get("fsym")), "현물만": lambda x: not x.get("fsym")})
    pos += split(X, "30일 내 락업 해제(유통량 대비)", {
        "자료 있음 전체": lambda x: nn(x.get("unlock30")),
        "1% 미만": lambda x: nn(x.get("unlock30")) and x["unlock30"] < 0.01,
        "1~5%": lambda x: nn(x.get("unlock30")) and 0.01 <= x["unlock30"] < 0.05,
        "5% 이상": lambda x: nn(x.get("unlock30")) and x["unlock30"] >= 0.05})
    pos += split(X, "프로토콜 30일 수익(전년 대비)", {
        "자료 있음 전체": lambda x: nn(x.get("rev_yoy")),
        "+50% 이상": lambda x: nn(x.get("rev_yoy")) and x["rev_yoy"] >= 0.5,
        "0~50%": lambda x: nn(x.get("rev_yoy")) and 0 <= x["rev_yoy"] < 0.5,
        "감소": lambda x: nn(x.get("rev_yoy")) and x["rev_yoy"] < 0})
    pos += split(X, "비트코인 추세(시장 필터)", {"상승": lambda x: x["btc_up"], "상승 아님": lambda x: not x["btc_up"]})
    res = {"기간": f"{TEST_FROM:%Y-%m-%d} ~ {END:%Y-%m-%d}", "종목수": len(prices), "규칙별": rules, "계좌": port,
           "연도별(D)": yearly, "추가지표(A' 기준: 모든 돌파, ATR 손절)": pos, "돌파 단계별": DIAG,
           "청산이유(D)": {k: sum(1 for x in D if x["why"] == k) for k in ("손절", "50일선", "보유 중")}}
    (OUT / "result.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=float))
    pd.DataFrame(X).to_csv(OUT / "trades_A2.csv", index=False)
    eqD.to_csv(OUT / "equity_D.csv")
    print(json.dumps(res, ensure_ascii=False, indent=1, default=float))
    log("끝")


if __name__ == "__main__":
    main()
