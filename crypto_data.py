"""코인(바이낸스 USDT 현물) 데이터와 코인용 평가 지표.

시세: 바이낸스 공개 시세 주소 data-api.binance.vision (미국 서버에서도 열림), 실패하면 api.binance.com
지표(주식의 실적·공시 대신):
  · 락업 해제: 디파이라마 공개 해제 데이터(emissionsIndex) → 30일 안에 풀릴 물량이 유통량의 몇 %인지, 다음 대규모 해제일
  · 희석: 유통량 ÷ 최대(전체) 공급량, FDV ÷ 시가총액 (코인게코)
  · 프로토콜 수익: 디파이라마 수익 집계(최근 30일, 직전 30일 대비)
  · 포지셔닝: 바이낸스 데이터 보관소(data.binance.vision) 선물 일별 지표
      탑트레이더 롱숏(포지션), 탑트레이더 롱숏(계정), 전체 사용자 롱숏(계정), 미결제약정, 테이커 매수/매도
      최근 7일 평균과 그 전 7일 평균을 비교 (보관소는 하루 늦게 올라옴)
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import io
import json
import math
import os
import re
import threading
import time
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

SPOT_HOSTS = ("https://data-api.binance.vision", "https://api.binance.com")
VISION = "https://data.binance.vision"
S3_LIST = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix="
STABLE = {"USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "EUR", "GBP", "AEUR", "USDE", "XUSD", "USD1", "BFUSD",
          "RLUSD", "EURI", "USDS", "PYUSD", "UST", "USTC", "SUSD", "GUSD", "IDRT", "BIDR", "TRY", "BRL", "AUD", "PAXG"}
# 다른 자산 가격을 그대로 따라가는 토큰(래핑·스테이킹 영수증·금 연동): 차트가 원자산과 같아 후보가 중복됩니다
PEGGED = {"WBTC", "WBETH", "BETH", "BNSOL", "WETH", "STETH", "WSTETH", "CBETH", "RETH", "XAUT", "SOLVBTC", "BBTC"}
_MEMO: dict = {}
_LOCK = threading.Lock()


def _get(url: str, timeout=(10, 40), retries: int = 2) -> bytes:
    import trend_screener as ts
    return ts.http_get(url, timeout=timeout, retries=retries)


def _cached(path: Path, max_age_h: float, fetch):
    """파일 캐시(JSON·바이트). fetch() 가 bytes 를 돌려줍니다."""
    try:
        if path.exists() and time.time() - path.stat().st_mtime < max_age_h * 3600:
            return path.read_bytes()
    except OSError:
        pass
    b = fetch()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.part")
        tmp.write_bytes(b)
        os.replace(tmp, path)
    except OSError:
        pass
    return b


def _spot(path: str) -> bytes:
    last = None
    for h in SPOT_HOSTS:
        try:
            return _get(h + path)
        except Exception as e:  # noqa: BLE001
            last = e
    raise last


# ─────────────────────────────── 종목 목록·시세 ───────────────────────────────
def get_universe_crypto(cache_dir: Path | None = None) -> pd.DataFrame:
    """바이낸스 현물 USDT 페어 중 거래 중인 것(스테이블·래핑/연동·레버리지 토큰 제외). 이름은 코인게코에서."""
    j = json.loads(_spot("/api/v3/exchangeInfo?permissions=SPOT"))
    rows = []
    for s in j.get("symbols", []):
        if s.get("quoteAsset") != "USDT" or s.get("status") != "TRADING":
            continue
        b = s["baseAsset"]
        if b in STABLE or b in PEGGED or (len(b) > 4 and re.search(r"(UP|DOWN|BULL|BEAR)$", b)):
            continue
        rows.append({"sym": b, "name": b, "exch": "BINANCE", "mkt": "CRYPTO", "yf": s["symbol"], "tv": "BINANCE:" + s["symbol"]})
    df = pd.DataFrame(rows)
    try:
        cg = coingecko_markets(Path(cache_dir or "screener_cache"))
        df["name"] = [cg.get(b, {}).get("name") or b for b in df["sym"]]
    except Exception:  # noqa: BLE001
        pass
    return df.sort_values("sym").reset_index(drop=True)


def _klines(sym: str, start_ms: int) -> list:
    rows, s = [], start_ms
    for _ in range(4):
        j = json.loads(_spot(f"/api/v3/klines?symbol={sym}&interval=1d&startTime={s}&limit=1000"))
        if not j:
            break
        rows += j
        if len(j) < 1000:
            break
        s = j[-1][0] + 86_400_000
    return rows


def crypto_panel(syms: list, start: str, cache_dir: Path | None = None, workers: int = 8, progress=None) -> dict:
    """일봉 패널 {Open, High, Low, Close, Volume} (행=날짜(UTC), 열=심볼). 아직 마감되지 않은 오늘 봉은 뺍니다."""
    import trend_screener as ts
    start_ms = int(pd.Timestamp(start).timestamp() * 1000)
    now_ms = time.time() * 1000
    data: dict = {}

    def one(sym):
        try:
            rows = [r for r in _klines(sym, start_ms) if r[6] < now_ms]
            return sym, rows
        except Exception as e:  # noqa: BLE001
            ts.detail("코인 시세 실패 %s: %r", sym, e)
            return sym, []
    done = 0
    with cf.ThreadPoolExecutor(workers, thread_name_prefix="scan-crypto") as ex:
        for sym, rows in ex.map(one, syms):
            done += 1
            if rows:
                data[sym] = rows
            if progress and (done % 25 == 0 or done == len(syms)):
                progress(done, len(syms))
    out = {}
    for i, f in enumerate(ts.FIELDS):
        col = {}
        for sym, rows in data.items():
            idx = pd.to_datetime([r[0] for r in rows], unit="ms")
            col[sym] = pd.Series([float(r[i + 1]) for r in rows], index=idx)
        out[f] = pd.DataFrame(col).sort_index() if col else pd.DataFrame()
    return out


# ─────────────────────────────── 코인게코(이름·공급량) ───────────────────────────────
def coingecko_markets(cache_dir: Path) -> dict:
    """시가총액 상위 1,000개: 심볼 → {id, name, circ, total, max, fdv, mcap}. 같은 심볼은 시가총액 큰 쪽."""
    with _LOCK:
        if "cg" in _MEMO and time.time() - _MEMO["cg"][0] < 6 * 3600:
            return _MEMO["cg"][1]
    out: dict = {}
    for page in range(1, 5):
        try:
            b = _cached(Path(cache_dir) / "crypto" / f"cg_markets_{page}.json", 12,
                        lambda page=page: _get(f"https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&per_page=250&page={page}",
                                               retries=3))
            for c in json.loads(b):
                s = str(c.get("symbol", "")).upper()
                if s and s not in out:
                    out[s] = {"id": c.get("id"), "name": c.get("name"), "circ": c.get("circulating_supply"),
                              "total": c.get("total_supply"), "max": c.get("max_supply"),
                              "fdv": c.get("fully_diluted_valuation"), "mcap": c.get("market_cap"), "rank": c.get("market_cap_rank")}
        except Exception:  # noqa: BLE001
            break
        time.sleep(1.5)
    with _LOCK:
        _MEMO["cg"] = (time.time(), out)
    return out


# ─────────────────────────────── 락업 해제 ───────────────────────────────
def unlock_index(cache_dir: Path) -> dict:
    """gecko_id → {circ, locked, max, per_day, next30, next30_pct, next_cliff:{date, amount, pct, who}}"""
    with _LOCK:
        if "em" in _MEMO and time.time() - _MEMO["em"][0] < 6 * 3600:
            return _MEMO["em"][1]
    b = _cached(Path(cache_dir) / "crypto" / "emissionsIndex.json", 12,
                lambda: _get("https://defillama-datasets.llama.fi/emissionsIndex", timeout=(10, 120)))
    now = time.time()
    out = {}
    for e in json.loads(b).get("data", []):
        g = e.get("gecko_id")
        circ = float(e.get("circSupply") or 0)
        if not g or circ <= 0:
            continue
        per_day = float(e.get("unlocksPerDay") or 0)
        cliffs = []
        for ev in e.get("unlockEvents") or []:
            t = ev.get("timestamp") or 0
            if now < t <= now + 90 * 86400:
                amt = sum(float(a.get("amount") or 0) for a in ev.get("cliffAllocations") or [])
                who = ", ".join(sorted({a.get("recipient", "") for a in ev.get("cliffAllocations") or [] if a.get("recipient")}))[:60]
                if amt > 0:
                    cliffs.append((t, amt, who))
        n30 = per_day * 30 + sum(a for t, a, _w in cliffs if t <= now + 30 * 86400)
        big = [c for c in cliffs if c[1] / circ >= 0.005]                       # 유통량 0.5% 이상 한 번에 풀리는 날
        nxt = min(big, key=lambda c: c[0]) if big else (min(cliffs, key=lambda c: c[0]) if cliffs else None)
        out[g] = {"circ": circ, "locked": float(e.get("totalLocked") or 0), "max": float(e.get("maxSupply") or 0),
                  "per_day": per_day, "next30": n30, "next30_pct": n30 / circ,
                  "next_cliff": ({"date": dt.datetime.utcfromtimestamp(nxt[0]).strftime("%Y-%m-%d"), "amount": nxt[1],
                                  "pct": nxt[1] / circ, "who": nxt[2]} if nxt else None),
                  "source_url": f"https://defillama.com/unlocks/{e.get('protocolSlug') or ''}"}
    with _LOCK:
        _MEMO["em"] = (time.time(), out)
    return out


# ─────────────────────────────── 프로토콜 수익 ───────────────────────────────
def revenue_index(cache_dir: Path) -> dict:
    """gecko_id → {rev30, rev_prev30, rev30_chg, rev1y, names}"""
    with _LOCK:
        if "rev" in _MEMO and time.time() - _MEMO["rev"][0] < 6 * 3600:
            return _MEMO["rev"][1]
    fees = json.loads(_cached(Path(cache_dir) / "crypto" / "fees_revenue.json", 12,
                              lambda: _get("https://api.llama.fi/overview/fees?excludeTotalDataChart=true"
                                           "&excludeTotalDataChartBreakdown=true&dataType=dailyRevenue", timeout=(10, 120))))
    prots = json.loads(_cached(Path(cache_dir) / "crypto" / "protocols.json", 24,
                               lambda: _get("https://api.llama.fi/protocols", timeout=(10, 120))))
    gid = {}
    for p in prots:
        if p.get("gecko_id"):
            gid[str(p.get("id"))] = p["gecko_id"]
            if p.get("parentProtocol"):
                gid.setdefault(str(p["parentProtocol"]), p["gecko_id"])
    out: dict = {}
    for f in fees.get("protocols", []):
        g = gid.get(str(f.get("defillamaId"))) or gid.get(str(f.get("id")))
        if not g:
            continue
        o = out.setdefault(g, {"rev30": 0.0, "rev_prev30": 0.0, "rev1y": 0.0, "names": []})
        o["rev30"] += float(f.get("total30d") or 0)
        o["rev_prev30"] += float(f.get("total60dto30d") or 0)
        o["rev1y"] += float(f.get("total1y") or 0)
        if len(o["names"]) < 3:
            o["names"].append(f.get("displayName") or f.get("name"))
    for o in out.values():
        o["rev30_chg"] = (o["rev30"] / o["rev_prev30"] - 1) if o["rev_prev30"] > 0 else None
    with _LOCK:
        _MEMO["rev"] = (time.time(), out)
    return out


# ─────────────────────────────── 롱숏·미결제약정 ───────────────────────────────
def futures_symbols(cache_dir: Path) -> set:
    def fetch():
        names, marker = [], ""
        for _ in range(10):
            t = _get(S3_LIST + "data/futures/um/daily/metrics/" + (f"&marker={marker}" if marker else "")).decode()
            pr = re.findall(r"<CommonPrefixes><Prefix>data/futures/um/daily/metrics/([^/<]+)/</Prefix>", t)
            names += pr
            if "<IsTruncated>true</IsTruncated>" not in t:
                break
            nm = re.findall(r"<NextMarker>([^<]+)</NextMarker>", t)
            marker = nm[0] if nm else "data/futures/um/daily/metrics/" + pr[-1] + "/"
        return json.dumps(sorted(set(names))).encode()
    return set(json.loads(_cached(Path(cache_dir) / "crypto" / "futures_symbols.json", 24, fetch)))


def _metrics_day(fsym: str, day: str, cache_dir: Path):
    p = Path(cache_dir) / "crypto" / "metrics" / f"{fsym}-{day}.csv"
    if p.exists():
        txt = p.read_text()
    else:
        try:
            b = _get(f"{VISION}/data/futures/um/daily/metrics/{fsym}/{fsym}-metrics-{day}.zip", retries=1)
            z = zipfile.ZipFile(io.BytesIO(b))
            txt = z.read(z.namelist()[0]).decode()
        except Exception:  # noqa: BLE001
            txt = ""
        if txt or dt.date.fromisoformat(day) < dt.date.today() - dt.timedelta(days=2):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(txt)                                   # 없는 날도 기록(최근 이틀은 아직 안 올라왔을 수 있어 제외)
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
    return {k: (float(np.mean(v)) if v else math.nan) for k, v in vals.items()}


def positioning(bases: list, cache_dir: Path, workers: int = 24) -> dict:
    """base → {fsym, asof, top_pos, top_pos_chg, top_acc, glob, glob_chg, oi_chg, taker, series:[...]}
    최근 7일 평균 vs 그 전 7일 평균. 보관소에 어제 자료가 아직 없으면 그 전날까지."""
    fut = futures_symbols(cache_dir)
    fmap = {}
    for b in bases:
        for f in (f"{b}USDT", f"1000{b}USDT", f"1000000{b}USDT"):
            if f in fut:
                fmap[b] = f
                break
    today = dt.date.today()
    days = [(today - dt.timedelta(days=k)).isoformat() for k in range(1, 17)]
    need = [(f, d) for f in fmap.values() for d in days]
    got = {}
    with cf.ThreadPoolExecutor(workers, thread_name_prefix="scan-ls") as ex:
        for k, v in zip(need, ex.map(lambda a: _metrics_day(a[0], a[1], cache_dir), need)):
            got[k] = v
    out = {}
    for b, f in fmap.items():
        ser = [(d, got.get((f, d))) for d in days]
        ser = [(d, v) for d, v in ser if v]
        if len(ser) < 3:
            continue
        cur, prev = ser[:7], ser[7:14]

        def avg(lst, k):
            v = [x[k] for _d, x in lst if not math.isnan(x[k])]
            return float(np.mean(v)) if v else None

        def chg(k):
            a, b2 = avg(cur, k), avg(prev, k)
            return (a / b2 - 1) if (a is not None and b2) else None
        out[b] = {"fsym": f, "asof": ser[0][0], "top_pos": avg(cur, "top_pos"), "top_pos_chg": chg("top_pos"),
                  "top_acc": avg(cur, "top_acc"), "top_acc_chg": chg("top_acc"), "glob": avg(cur, "glob"), "glob_chg": chg("glob"),
                  "oi": avg(cur, "oi"), "oi_chg": chg("oi"), "taker": avg(cur, "taker"),
                  "series": [{"d": d, "top_pos": round(x["top_pos"], 4) if not math.isnan(x["top_pos"]) else None,
                              "glob": round(x["glob"], 4) if not math.isnan(x["glob"]) else None,
                              "oi": round(x["oi"]) if not math.isnan(x["oi"]) else None} for d, x in reversed(ser)]}
    return out


# ─────────────────────────────── 묶어서 ───────────────────────────────
def crypto_fundamentals_many(bases: list, cache_dir: Path, log=print) -> dict:
    """base → 코인 지표 dict (주식의 실적 dict 자리에 들어갑니다)."""
    cache_dir = Path(cache_dir)
    parts = {}
    for name, fn in (("cg", lambda: coingecko_markets(cache_dir)), ("em", lambda: unlock_index(cache_dir)),
                     ("rev", lambda: revenue_index(cache_dir)), ("pos", lambda: positioning(bases, cache_dir))):
        t = time.time()
        try:
            parts[name] = fn()
        except Exception as e:  # noqa: BLE001
            parts[name] = {}
            log("  ! 코인 지표(" + {'cg': '코인게코', 'em': '락업 해제', 'rev': '프로토콜 수익', 'pos': '롱숏 비율'}[name] + f") 실패: {type(e).__name__}")
        else:
            label = {"cg": "공급량(코인게코)", "em": "락업 해제(디파이라마)", "rev": "프로토콜 수익(디파이라마)", "pos": "롱숏 비율(바이낸스 보관소)"}[name]
            log(f"    {label}: {len(parts[name]):,}개 ({time.time() - t:.0f}초)")
    out = {}
    for b in bases:
        cg = parts["cg"].get(b) or {}
        g = cg.get("id")
        f = {"source": "코인 지표", "gecko_id": g}
        if cg:
            circ, mx, tot = cg.get("circ"), cg.get("max"), cg.get("total")
            denom = mx or tot
            f["circ_ratio"] = (circ / denom) if circ and denom else None
            f["fdv_mcap"] = (cg["fdv"] / cg["mcap"]) if cg.get("fdv") and cg.get("mcap") else None
            f["mcap"], f["rank"] = cg.get("mcap"), cg.get("rank")
        if g and g in parts["em"]:
            f["unlock"] = parts["em"][g]
        if g and g in parts["rev"]:
            f["revenue"] = parts["rev"][g]
        if b in parts["pos"]:
            f["pos"] = parts["pos"][b]
        out[b] = f
    return out


def token_grade(f: dict):
    """코인 지표 점수(0~100)·등급·근거. 자료가 하나도 없으면 (None, None, ['자료 없음'])."""
    if not f:
        return None, None, ["코인 지표 자료 없음"]
    parts, why = [], []
    u = f.get("unlock")
    if u:
        p = u["next30_pct"]
        parts.append((25 if p < 0.01 else 12 if p < 0.03 else 4 if p < 0.05 else 0, 25))
        why.append(f"30일 내 해제 {p * 100:.1f}%")
    cr = f.get("circ_ratio")
    if cr is not None:
        parts.append((15 if cr >= 0.8 else 8 if cr >= 0.5 else 0, 15))
        why.append(f"유통 비율 {cr * 100:.0f}%")
    rv = f.get("revenue")
    if rv and rv.get("rev30_chg") is not None and rv.get("rev30", 0) > 0:
        c = rv["rev30_chg"]
        parts.append((20 if c >= 0.2 else 12 if c >= 0 else 4 if c >= -0.2 else 0, 20))
        why.append(f"수익 30일 {c * 100:+.0f}%")
    ps = f.get("pos")
    if ps and ps.get("glob_chg") is not None:
        g, t = ps["glob_chg"], ps.get("top_pos_chg")
        if t is not None and t > 0 and g < 0:
            pts, txt = 30, "탑트레이더 롱↑ · 일반 롱↓"
        elif g > 0.05:
            pts, txt = 0, "일반 사용자 롱 쏠림↑"
        elif t is not None and t < 0 and g > 0:
            pts, txt = 5, "탑트레이더 롱↓ · 일반 롱↑"
        else:
            pts, txt = 15, "롱숏 중립"
        if ps.get("glob") is not None and ps["glob"] >= 2.5:
            pts = max(0, pts - 10)
            txt += f" · 일반 롱숏 {ps['glob']:.1f}(롱 과밀)"
        parts.append((pts, 30))
        why.append(txt)
    if not parts:
        return None, None, ["코인 지표 자료 없음"]
    sc = 100.0 * sum(a for a, _ in parts) / sum(b for _, b in parts)
    grade = "A" if sc >= 70 else "B" if sc >= 50 else "C" if sc >= 30 else "D"
    return sc, grade, why


def token_flags(f: dict, today: dt.date) -> list:
    """코인 위험 신호(주식의 공시 위험 자리): 10일 안 대규모 해제, 30일 해제 5% 이상."""
    out = []
    u = (f or {}).get("unlock") or {}
    nc = u.get("next_cliff")
    if nc and nc.get("pct", 0) >= 0.01:
        d = dt.date.fromisoformat(nc["date"])
        if 0 <= (d - today).days <= 10:
            out.append({"level": "caution", "date": nc["date"], "dilute": True,
                        "text": f"대규모 해제 D-{(d - today).days}: 유통량의 {nc['pct'] * 100:.1f}%", "url": u.get("source_url", "")})
    if u.get("next30_pct", 0) >= 0.05:
        out.append({"level": "caution", "date": today.isoformat(), "dilute": True,
                    "text": f"30일 안에 유통량의 {u['next30_pct'] * 100:.1f}% 해제 예정", "url": u.get("source_url", "")})
    return out


# ─────────────────────────────── 가격 단위 ───────────────────────────────
def price_tick(p: float) -> float:
    """유효숫자 5자리 단위(예: 58,772 → 1, 0.6503 → 0.0001)."""
    if not p or not np.isfinite(p) or p <= 0:
        return 1e-8
    return 10.0 ** (math.floor(math.log10(p)) - 4)


def price_digits(p: float) -> int:
    return int(max(0, -math.floor(math.log10(price_tick(p)) + 1e-9)))


def qty_step(p: float) -> float:
    """수량 단위: 1단위 가치가 0.1~1달러가 되게(BTC 0.00001, 가격 0.65 → 1개)."""
    if not p or not np.isfinite(p) or p <= 0:
        return 1.0
    return 10.0 ** math.floor(math.log10(1.0 / p))
