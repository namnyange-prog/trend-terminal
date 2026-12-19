from lab import *
import sys
pd.set_option("display.width", 250)
MS = {"ma": 200, "vol_tgt": 0.9, "vol_n": 60, "sig": "krw"}            # 지금 MSTR 규칙
TQ = lambda **k: dict({"ma": 200, "sig": "under", "under": "QQQ"}, **k)     # 기초지수(QQQ, 달러) 200일선
SX = lambda **k: dict({"ma": 200, "sig": "under", "under": "SOXX"}, **k)
C = {
    "현재: KR70 NDX15 MSTR15": ({"KR": .70, "NDX": .15, "MSTR": .15}, {"MSTR": MS}),
    "KR70 NDX30(MSTR 빼기)": ({"KR": .70, "NDX": .30}, {}),
    "KR70 NDX15 TQQQ15(200선)": ({"KR": .70, "NDX": .15, "TQQQ": .15}, {"TQQQ": TQ()}),
    "KR70 NDX15 TQQQ15(보유만)": ({"KR": .70, "NDX": .15, "TQQQ": .15}, {"TQQQ": {}}),
    "KR70 TQQQ15(200선) MSTR15": ({"KR": .70, "TQQQ": .15, "MSTR": .15}, {"TQQQ": TQ(), "MSTR": MS}),
    "KR70 NDX15 MSTR7.5 TQQQ7.5": ({"KR": .70, "NDX": .15, "MSTR": .075, "TQQQ": .075}, {"MSTR": MS, "TQQQ": TQ()}),
    "KR70 NDX10 MSTR10 TQQQ10": ({"KR": .70, "NDX": .10, "MSTR": .10, "TQQQ": .10}, {"MSTR": MS, "TQQQ": TQ()}),
    "KR70 NDX15 MSTR10 TQQQ5": ({"KR": .70, "NDX": .15, "MSTR": .10, "TQQQ": .05}, {"MSTR": MS, "TQQQ": TQ()}),
    "KR70 NDX15 SOXL15(200선)": ({"KR": .70, "NDX": .15, "SOXL": .15}, {"SOXL": SX()}),
    "KR70 NDX15 MSTR7.5 SOXL7.5": ({"KR": .70, "NDX": .15, "MSTR": .075, "SOXL": .075}, {"MSTR": MS, "SOXL": SX()}),
    "KR70 NDX15 MSTR10 SOXL5": ({"KR": .70, "NDX": .15, "MSTR": .10, "SOXL": .05}, {"MSTR": MS, "SOXL": SX()}),
    "KR70 NDX10 MSTR10 TQQQ5 SOXL5": ({"KR": .70, "NDX": .10, "MSTR": .10, "TQQQ": .05, "SOXL": .05}, {"MSTR": MS, "TQQQ": TQ(), "SOXL": SX()}),
    "KR70 NDX15 QLD15(200선)": ({"KR": .70, "NDX": .15, "QLD": .15}, {"QLD": TQ()}),
    "KR70 NDX15 TQQQ15(200선+변동60%)": ({"KR": .70, "NDX": .15, "TQQQ": .15}, {"TQQQ": TQ(vol_tgt=0.6, vol_n=60)}),
    "KR70 NDX15 SOXL15(200선+변동60%)": ({"KR": .70, "NDX": .15, "SOXL": .15}, {"SOXL": SX(vol_tgt=0.6, vol_n=60)}),
}
if __name__ == "__main__":
    tax = float(sys.argv[1]) if len(sys.argv) > 1 else 0.0
    for st, kr_nm in [("2002-01-02", "kr2000"), ("2011-01-03", "kr2000"), ("2014-01-02", "kr2014a"), ("2014-01-02", "kr2014b")]:
        rows = []
        for nm, (w, r) in C.items():
            res = simulate(w, r, st, kr_nm=kr_nm, tax=tax)
            m = metrics(res["eq"], DATA["cash"])
            rows.append(dict(name=nm, **{k: round(v, 2) for k, v in m.items()}, trades=sum(res["trades"].values())))
        print(f"\n=== {st}~2026-12-17 · 한국 몫 {kr_nm} · 미국 몫 세금 {tax:.0%}")
        print(pd.DataFrame(rows).set_index("name").to_string())
