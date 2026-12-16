# -*- coding: utf-8 -*-
"""적립식(매달 첫 거래일 같은 금액) 수익률 계산: 연환산 내부수익률(IRR), 총 투입 대비 배수, 거치식 CAGR.
사용: python tools/dca.py QQQ [SPY ...]  — 배당 재투자(수정 주가), 달러·원화 기준."""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd
import yfinance as yf


def irr_monthly(flows: np.ndarray) -> float:
    lo, hi = -0.99, 1.0
    f = lambda r: np.sum(flows / (1 + r) ** np.arange(len(flows)))  # noqa: E731
    for _ in range(200):
        mid = (lo + hi) / 2
        if f(mid) > 0:
            lo = mid
        else:
            hi = mid
    return (1 + mid) ** 12 - 1


def dca(px: pd.Series, start: str) -> tuple:
    s = px[px.index >= start].dropna()
    m = s.groupby(s.index.to_period("M")).head(1)          # 매달 첫 거래일
    units = (1.0 / m).sum()
    n = len(m)
    final = units * s.iloc[-1]
    flows = np.zeros(n + 1)
    flows[:n] = -1.0
    flows[n] = final                                       # 마지막 달 다음에 평가(근사)
    yrs = (s.index[-1] - s.index[0]).days / 365.25
    lump = (s.iloc[-1] / s.iloc[0]) ** (1 / yrs) - 1
    dd = (s / s.cummax() - 1).min()
    return irr_monthly(flows), final / n, n, lump, dd


def main(tickers):
    fx = yf.download("KRW=X", start="2003-01-01", auto_adjust=True, progress=False)["Close"].squeeze().dropna()
    for t in tickers:
        px = yf.download(t, start="1990-01-01", auto_adjust=True, progress=False)["Close"].squeeze().dropna()
        print(f"{t}: {px.index[0].date()} ~ {px.index[-1].date()} 마지막 {px.iloc[-1]:.2f}")
        krw = (px * fx.reindex(px.index).ffill()).dropna()
        last = px.index[-1]
        for lab, st in [("상장 이후(1999-03)", "1999-03-01"), ("2000-01 (닷컴 고점 직전)", "2000-01-01"),
                        ("2005-01", "2005-01-01"), ("2010-01", "2010-01-01"), ("15년", str(last.year - 15) + f"-{last.month:02d}-01"),
                        ("10년", str(last.year - 10) + f"-{last.month:02d}-01"), ("5년", str(last.year - 5) + f"-{last.month:02d}-01"),
                        ("3년", str(last.year - 3) + f"-{last.month:02d}-01"), ("2022-01 (하락장 직전)", "2022-01-01")]:
            r = dca(px, st)
            line = f"  {lab:20s} 적립 IRR {r[0] * 100:6.1f}% · 투입 대비 {r[1]:5.2f}배 · {r[2]}개월 | 거치 CAGR {r[3] * 100:5.1f}% · 최대낙폭 {r[4] * 100:5.1f}%"
            if pd.Timestamp(st) >= krw.index[0]:
                k = dca(krw, st)
                line += f" | 원화 적립 IRR {k[0] * 100:6.1f}% · {k[1]:5.2f}배"
            print(line, flush=True)


if __name__ == "__main__":
    main(sys.argv[1:] or ["QQQ"])
