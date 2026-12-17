"""자료 점검만(성과는 보지 않음)."""
import numpy as np, pandas as pd
for n in ("spot", "perp"):
    d = pd.read_parquet(f"alt_cache/{n}.parquet"); d.columns = ["s", "t", "o", "h", "l", "c", "v"]
    d = d.drop_duplicates(["s", "t"]).sort_values(["s", "t"]); g = d.groupby("s")
    d["r"] = g.c.pct_change(); d["gap"] = g.t.diff().dt.days; L = g.t.agg(["min", "max"])
    print("==", n, "종목", len(L), "끝난 종목", int((L["max"] < d.t.max()).sum()), "기간", d.t.min().date(), d.t.max().date())
    print("연말별 거래 종목", {y: int(((L["min"] <= f"{y}-12-01") & (L["max"] >= f"{y}-11-30")).sum()) for y in range(2017, 2027)})
    print("3일 넘는 공백", d[d.gap > 3][["s", "t", "gap", "r"]].round(2).values.tolist()[:60])
    print("이상 수익 >200% 또는 <-85%", [(a, str(b.date()), round(c, 2)) for a, b, c in d[(d.r > 2) | (d.r < -.85)][["s", "t", "r"]].values][:90])
    w = d.pivot(index="t", columns="s", values="r"); co = w.iloc[-365:].corrwith(w["BTCUSDT"]).dropna(); n_ = w.iloc[-365:].notna().sum()
    print("BTC와 상관 <0.25(주식·금·스테이블 후보)", sorted(co[(co < .25) & (n_[co.index] > 40)].index)); print("자료 40일 이하", sorted(n_[(n_ > 0) & (n_ <= 40)].index))
f = pd.read_parquet("alt_cache/fund.parquet"); print("== 펀딩", f.shape, f[0].nunique(), f[1].min(), f[1].max()); print(f[2].describe())
