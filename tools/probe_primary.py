"""GitHub 서버에서 원본 공시 실적 받기를 시험합니다(개발용)."""
import json, sys, time, datetime as dt
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trend_screener as ts
import primary_data as pdx
cache = Path("trend_data/cache")
ts.setup_runtime(Path("trend_data/logs"), redirect=False)
tick = sys.argv[1:] or ["GILD", "AJG", "ALLE", "PSO", "NVDA", "KNTK", "AAPL", "JPM", "SIGI", "CART", "OKTA", "WTRG", "RGR", "XHR"]
t0 = time.time()
for t in tick:
    a = time.time()
    try:
        f = pdx.sec_fundamentals(t, cache)
    except Exception as e:
        print(f"## {t} ERROR {e!r}"); continue
    sc, g, why = pdx.earnings_grade(f)
    keep = {k: f.get(k) for k in ("eps_basis", "eps_g", "eps_accel", "eps_accel3", "turnaround", "rev_g", "rev_accel", "margin",
                                  "margin_yoy", "margin_up", "eps_annual_g", "annual_end", "roe", "last_end", "last_filed",
                                  "stale", "last_report", "industry", "annual_only")}
    print(f"## {t}  {time.time()-a:.1f}s  grade={g} score={None if sc is None else round(sc)}")
    print("   ", json.dumps(keep, ensure_ascii=False, default=str))
    print("    eps_hist", json.dumps(f.get("eps_hist"), default=str))
    print("    rev_hist", json.dumps(f.get("rev_hist"), default=str))
    print("    why", why)
    print("    flags", f.get("flags"))
    print("    filings", [(x["date"], x["form"], x["what"]) for x in (f.get("filings") or [])[:6]])
print(f"total {time.time()-t0:.1f}s")
