"""견고성: 미국 30% 묶음만 · 구간별 · 매개변수 민감도 · 실행 지연 · 세금 · 걷기 앞으로 선택."""
from lab import *
from run1 import MS, TQ, SX, C
pd.set_option("display.width", 250)


def m_(w, r, st, en=None, **kw):
    res = simulate(w, r, st, en, **kw)
    return metrics(res["eq"], DATA["cash"]), res


def table(rows):
    return pd.DataFrame(rows).set_index("name").round(2).to_string()


# 1) 미국 30% 묶음만(한국 몫 빼고, 묶음 안 비중)
US = {
    "NDX50 MSTR50(지금)": ({"NDX": .5, "MSTR": .5}, {"MSTR": MS}),
    "NDX100": ({"NDX": 1.0}, {}),
    "NDX50 TQQQ50(200선)": ({"NDX": .5, "TQQQ": .5}, {"TQQQ": TQ()}),
    "TQQQ50(200선) MSTR50": ({"TQQQ": .5, "MSTR": .5}, {"TQQQ": TQ(), "MSTR": MS}),
    "NDX50 MSTR25 TQQQ25": ({"NDX": .5, "MSTR": .25, "TQQQ": .25}, {"MSTR": MS, "TQQQ": TQ()}),
    "NDX50 SOXL50(200선)": ({"NDX": .5, "SOXL": .5}, {"SOXL": SX()}),
    "NDX50 MSTR25 SOXL25": ({"NDX": .5, "MSTR": .25, "SOXL": .25}, {"MSTR": MS, "SOXL": SX()}),
    "NDX33 MSTR33 TQQQ17 SOXL17": ({"NDX": .34, "MSTR": .33, "TQQQ": .165, "SOXL": .165}, {"MSTR": MS, "TQQQ": TQ(), "SOXL": SX()}),
    "TQQQ100(200선)": ({"TQQQ": 1.0}, {"TQQQ": TQ()}),
    "SOXL100(200선)": ({"SOXL": 1.0}, {"SOXL": SX()}),
    "TQQQ100(보유만)": ({"TQQQ": 1.0}, {"TQQQ": {}}),
}
for st in ("2002-01-02", "2011-01-03"):
    rows = []
    for nm, (w, r) in US.items():
        m, res = m_(w, r, st)
        rows.append(dict(name=nm, **m))
    print(f"\n### 1) 미국 묶음만 {st}~ (원화)")
    print(table(rows))

# 2) 구간별 CAGR·MDD(포트폴리오 전체)
PICK = ["현재: KR70 NDX15 MSTR15", "KR70 NDX30(MSTR 빼기)", "KR70 NDX15 TQQQ15(200선)", "KR70 NDX15 MSTR7.5 TQQQ7.5",
        "KR70 NDX15 SOXL15(200선)", "KR70 NDX15 MSTR7.5 SOXL7.5", "KR70 NDX10 MSTR10 TQQQ5 SOXL5"]
SEG = [("2002-01-02", "2007-12-31"), ("2008-01-02", "2012-12-31"), ("2013-01-02", "2018-12-31"), ("2019-01-02", "2022-12-30"), ("2023-01-02", None)]
rows = []
for nm in PICK:
    w, r = C[nm]
    d = {"name": nm}
    for a, b in SEG:
        m, _ = m_(w, r, a, b)
        d[f"{a[:4]}-{(b or '2026')[:4]} CAGR"] = m["cagr"]
        d[f"{a[:4]}-{(b or '2026')[:4]} MDD"] = m["mdd"]
    rows.append(d)
print("\n### 2) 구간별(한국 몫 2000~ 생존 종목 장부)")
print(table(rows))

# 3) TQQQ·SOXL 규칙 민감도(포트폴리오 KR70 NDX15 X15, 2002~)
rows = []
for asset, under in (("TQQQ", "QQQ"), ("SOXL", "SOXX")):
    for sig in ("under", "krw"):
        for ma in (100, 150, 200, 250):
            for buf in (0.0, 0.02):
                r = {"ma": ma, "sig": sig, "under": under}
                if buf:
                    r["ma_buf"] = buf
                for lag in (1, 2):
                    m, res = m_({"KR": .7, "NDX": .15, asset: .15}, {asset: r}, "2002-01-02", lag=lag)
                    rows.append(dict(name=f"{asset} {sig} MA{ma} buf{buf:g} lag{lag}", cagr=m["cagr"], sharpe=m["sharpe"], mdd=m["mdd"],
                                     calmar=m["calmar"], trades=res["trades"][asset]))
print("\n### 3) 규칙 민감도 (KR70 NDX15 X15, 2002~)")
print(table(rows))

# 4) 세금(미국 몫 해마다 이익의 22% 근사) · 비용 2배
rows = []
for nm in PICK:
    w, r = C[nm]
    for tax, cost in ((0.0, 0.004), (0.22, 0.004), (0.22, 0.008)):
        m, _ = m_(w, r, "2011-01-03", tax=tax, us_cost=cost)
        rows.append(dict(name=f"{nm} · 세금{tax:.0%} 비용{cost:.1%}", cagr=m["cagr"], sharpe=m["sharpe"], mdd=m["mdd"]))
print("\n### 4) 세금·비용(2011~)")
print(table(rows))

# 5) MSTR 규칙 민감도(지금 포트폴리오에서)
rows = []
for ma in (100, 150, 200, 250):
    for vt in (0, 0.6, 0.9, 1.2):
        for sig in ("krw", "usd"):
            r = {"ma": ma, "sig": sig}
            if vt:
                r.update(vol_tgt=vt, vol_n=60)
            for st in ("2002-01-02", "2011-01-03"):
                m, res = m_({"KR": .7, "NDX": .15, "MSTR": .15}, {"MSTR": r}, st)
                rows.append(dict(name=f"MSTR {sig} MA{ma} vol{vt:g} {st[:4]}~", cagr=m["cagr"], sharpe=m["sharpe"], mdd=m["mdd"], trades=res["trades"]["MSTR"]))
for st in ("2002-01-02", "2011-01-03"):
    m, _ = m_({"KR": .7, "NDX": .15, "MSTR": .15}, {"MSTR": {}}, st)
    rows.append(dict(name=f"MSTR 보유만 {st[:4]}~", cagr=m["cagr"], sharpe=m["sharpe"], mdd=m["mdd"], trades=0))
print("\n### 5) MSTR 규칙 민감도 (KR70 NDX15 MSTR15)")
print(table(rows))
