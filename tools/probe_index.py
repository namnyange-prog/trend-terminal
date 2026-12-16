import sys; sys.path[:0] = [".", "tools"]
from pathlib import Path
import pandas as pd, trend_screener as ts, backtest as bt
c = Path("trend_data/cache")
for k, y in (("ks11", "^KS11"), ("kq11", "^KQ11")):
    d = ts.krx_index(k, "2024-06-01", c)
    full = bt.market_state_series(d)
    p, _ = ts.yf_download_ex([y], "2026-12-01", chunk=1)
    print(y, "파일", d.index[-1].date()); print(pd.DataFrame({"파일": d["Volume"], "야후": p["Volume"][y], "종가": d["Close"], "야후종가": p["Close"][y]}).tail(8))
    for cut in ("2026-12-11", "2026-12-14"):
        u = d.index[d.index > cut][0]
        f = ts.fill_index_tail(d.loc[:cut], y, u)
        raw = d.loc[:u].astype(float).copy(); raw.loc[u, "Volume"] = float(p["Volume"][y].get(u, float("nan")))
        print(u.date(), "정답", full[u], "| 수정", bt.market_state_series(f).iloc[-1], "| 이전방식", bt.market_state_series(raw).iloc[-1])
