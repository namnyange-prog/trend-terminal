"""GitHub 서버에서 코인 데이터 출처 접속 시험(개발용)."""
import io, json, re, time, zipfile, datetime as dt
import requests

S = requests.Session()
S.headers["User-Agent"] = "TrendTerminal-probe/1.0"


def get(url, **kw):
    t = time.time()
    try:
        r = S.get(url, timeout=30, **kw)
        return r, time.time() - t
    except Exception as e:  # noqa: BLE001
        return e, time.time() - t


def show(name, url, parse=None):
    r, sec = get(url)
    if isinstance(r, Exception):
        print(f"[{name}] 실패 {type(r).__name__}: {str(r)[:120]} ({sec:.1f}s)")
        return None
    extra = ""
    if r.status_code == 200 and parse:
        try:
            extra = parse(r)
        except Exception as e:  # noqa: BLE001
            extra = f"해석 실패 {e!r}"[:200]
    elif r.status_code != 200:
        extra = r.text[:160].replace("\n", " ")
    print(f"[{name}] HTTP {r.status_code} {len(r.content)/1e3:.0f}KB {sec:.1f}s | {extra}")
    return r


print("=== 바이낸스 API ===")
show("spot api.binance.com ping", "https://api.binance.com/api/v3/ping")
show("fapi ping", "https://fapi.binance.com/fapi/v1/ping")
show("fapi topLongShortAccountRatio", "https://fapi.binance.com/futures/data/topLongShortAccountRatio?symbol=BTCUSDT&period=1d&limit=5")
show("data-api.binance.vision exchangeInfo", "https://data-api.binance.vision/api/v3/exchangeInfo?permissions=SPOT",
     lambda r: (lambda j: f"USDT 거래중 {sum(1 for s in j['symbols'] if s['quoteAsset']=='USDT' and s['status']=='TRADING')}개")(r.json()))
show("data-api klines BTCUSDT 1d", "https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=1d&limit=1000",
     lambda r: (lambda j: f"{len(j)}개, 첫 {dt.datetime.utcfromtimestamp(j[0][0]/1000):%Y-%m-%d} 끝 {dt.datetime.utcfromtimestamp(j[-1][0]/1000):%Y-%m-%d} 종가 {j[-1][4]}")(r.json()))

print("=== 바이낸스 데이터 보관소 ===")
d = (dt.date.today() - dt.timedelta(days=2)).isoformat()


def metrics(r):
    z = zipfile.ZipFile(io.BytesIO(r.content)); txt = z.read(z.namelist()[0]).decode()
    lines = txt.strip().splitlines()
    return f"{len(lines)-1}행 | 머리글 {lines[0]} | 마지막 {lines[-1]}"


show("metrics BTCUSDT " + d, f"https://data.binance.vision/data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-{d}.zip", metrics)
show("metrics ETHUSDT 2022-01-03", "https://data.binance.vision/data/futures/um/daily/metrics/ETHUSDT/ETHUSDT-metrics-2022-01-03.zip", metrics)
m = (dt.date.today().replace(day=1) - dt.timedelta(days=1))
show("spot monthly klines", f"https://data.binance.vision/data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-{m:%Y-%m}.zip",
     lambda r: (lambda z: z.read(z.namelist()[0]).decode().splitlines()[0][:120])(zipfile.ZipFile(io.BytesIO(r.content))))
show("fundingRate monthly", f"https://data.binance.vision/data/futures/um/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-{m:%Y-%m}.zip",
     lambda r: (lambda z: " / ".join(z.read(z.namelist()[0]).decode().splitlines()[:2]))(zipfile.ZipFile(io.BytesIO(r.content))))


def s3list(prefix, marker=""):
    url = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix=" + prefix + (f"&marker={marker}" if marker else "")
    r, _ = get(url)
    if isinstance(r, Exception) or r.status_code != 200:
        return None, r
    return r.text, r


txt, r = s3list("data/futures/um/daily/metrics/")
if txt:
    syms = re.findall(r"<Prefix>data/futures/um/daily/metrics/([^/]+)/</Prefix>", txt)
    trunc = "<IsTruncated>true</IsTruncated>" in txt
    print(f"[S3 목록 metrics] 종목 {len(syms)}개(잘림 {trunc}) 예: {syms[:5]}")
    txt2, _ = s3list("data/futures/um/daily/metrics/BTCUSDT/")
    if txt2:
        keys = re.findall(r"<Key>([^<]+\.zip)</Key>", txt2)
        print(f"[S3 BTCUSDT metrics] 첫 파일 {keys[:1]} (1000개 단위 목록)")
else:
    print("[S3 목록] 실패", r if isinstance(r, Exception) else r.status_code)

print("=== 디파이라마 ===")
show("fees overview dailyRevenue", "https://api.llama.fi/overview/fees?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true&dataType=dailyRevenue",
     lambda r: (lambda j: f"프로토콜 {len(j.get('protocols', []))}개, gecko_id 있는 것 {sum(1 for p in j.get('protocols', []) if p.get('gecko_id'))}개, 예 {[(p.get('name'), p.get('total30d')) for p in j.get('protocols', [])[:2]]}")(r.json()))
for u in ["https://api.llama.fi/emissions", "https://defillama-datasets.llama.fi/emissionsProtocolsList",
          "https://defillama-datasets.llama.fi/emissionsIndex", "https://defillama-datasets.llama.fi/emissions/arbitrum",
          "https://api.llama.fi/emission/arbitrum"]:
    show("emissions " + u.split("llama.fi")[-1], u, lambda r: str(r.text[:200]).replace("\n", " "))
show("protocols list", "https://api.llama.fi/protocols", lambda r: f"{len(r.json())}개")

print("=== 코인게코(키 없음) ===")
show("coins/markets", "https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&per_page=250&page=1",
     lambda r: (lambda j: f"{len(j)}개, 예 {[(x['symbol'], x.get('circulating_supply'), x.get('total_supply'), x.get('fully_diluted_valuation')) for x in j[:2]]}")(r.json()))
