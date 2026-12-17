"""바이낸스 공개 보관소에서 USDT 현물·무기한 선물 일봉과 펀딩비를 받습니다(상장폐지 종목 포함 → 생존 편향 줄임)."""
import concurrent.futures as cf, io, re, sys, time, zipfile
from pathlib import Path
import numpy as np, pandas as pd, requests

C = Path("alt_cache"); C.mkdir(exist_ok=True)
S = requests.Session(); S.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=64))
BASE, LIST = "https://data.binance.vision/", "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix="
T0 = time.time(); FAIL = [0]
def log(*a): print(f"[{time.time()-T0:5.0f}s]", *a, flush=True)

def get(u):
    for i in range(5):
        try:
            r = S.get(u, timeout=40)
            if r.status_code == 200: return r
            if r.status_code == 404: return None
        except requests.RequestException: pass
        time.sleep(1.5 * (i + 1))
    FAIL[0] += 1; return None

def ls(prefix):
    keys, pre, mk = [], [], ""
    while True:
        r = get(LIST + prefix + (f"&marker={mk}" if mk else ""))
        if r is None: break
        t = r.text; k = re.findall(r"<Key>([^<]+)</Key>", t); p = re.findall(r"<CommonPrefixes><Prefix>([^<]+)</Prefix>", t)
        keys += k; pre += p
        if "<IsTruncated>true" not in t: break
        n = re.findall(r"<NextMarker>([^<]+)</NextMarker>", t); mk = n[0] if n else (k or p)[-1]
    return keys, pre

def rows(key):
    r = get(BASE + key)
    if r is None: return []
    try:
        z = zipfile.ZipFile(io.BytesIO(r.content))
        return [l.split(",") for l in z.read(z.namelist()[0]).decode().splitlines() if l[:1].isdigit()]
    except zipfile.BadZipFile:
        FAIL[0] += 1; return []

def grab(name, root, sub, conv):
    out = C / f"{name}.parquet"
    if out.exists(): return log(name, "저장된 자료 사용")
    syms = [p.rstrip("/").split("/")[-1] for p in ls(root)[1]]
    syms = [s for s in syms if re.fullmatch(r"[A-Z0-9]+USDT", s)]
    with cf.ThreadPoolExecutor(24) as ex:
        keys = [k for ks in ex.map(lambda s: ls(f"{root}{s}/{sub}")[0], syms) for k in ks if k.endswith(".zip")]
        log(name, "종목", len(syms), "파일", len(keys))
        recs = []
        for i, (k, rr) in enumerate(zip(keys, ex.map(rows, keys))):
            s = k[len(root):].split("/")[0]; recs += [(s, *conv(x)) for x in rr]
            if i % 5000 == 4999: log(name, i + 1, "실패", FAIL[0])
    df = pd.DataFrame(recs); df[1] = pd.to_datetime(np.where(df[1] > 1e14, df[1] / 1000, df[1]), unit="ms")
    df.to_parquet(out); log(name, "끝", df.shape, df[1].min(), df[1].max(), "실패", FAIL[0])

if __name__ == "__main__":
    k = lambda x: (float(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[7]))
    grab("spot", "data/spot/monthly/klines/", "1d/", k)
    grab("perp", "data/futures/um/monthly/klines/", "1d/", k)
    grab("fund", "data/futures/um/monthly/fundingRate/", "", lambda x: (float(x[0]), float(x[2])))
