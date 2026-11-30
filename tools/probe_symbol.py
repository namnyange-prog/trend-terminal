"""임시: 미국 스캔 후 지정 종목의 차트 분석·실적을 출력(probe 브랜치 전용)."""
import json, sys, threading, time
sys.path.insert(0, ".")
import trend_app as ta, trend_screener as ts
ts._RT["yf_cache"] = str(ta.CACHE / "yfinance")
ts.setup_runtime(ta.LOGS, redirect=False)
app = ta.App(); ta.APP = app
threading.current_thread().name = "scan-build"
app.scan_busy.acquire(); app.scanning = "us"
app.scan["us"].update(running=True, log=[], error=None, started=time.time(), finished=None)
app._scan_job("us")
t = app.scan["us"].get("table")
for sym in sys.argv[1:]:
    out = {"sym": sym}
    try:
        d = app.build_chart("us", sym)
        out.update(last=d["last"], tt=d["tt_count"], checks=d["checks"], rs=d["rs"], plan=d["plan"],
                   contractions=d["contractions"], state=d["state"]["state"], price_ok=d["price_ok"])
    except Exception as e:  # noqa: BLE001
        out["chart_error"] = repr(e)
    try:
        f = app.fund("us", sym, wait=90)
        out["fund"] = {k: f.get(k) for k in ("grade", "score", "why", "flags", "fund")}
    except Exception as e:  # noqa: BLE001
        out["fund_error"] = repr(e)
    if t is not None:
        hit = t[t["종목"].astype(str) == sym]
        out["in_scan"] = hit.iloc[0].to_dict() if len(hit) else None
    print("PROBE_JSON " + json.dumps(out, ensure_ascii=False, default=str))
