# -*- coding: utf-8 -*-
"""실거래 점검용: 전략이 쓰는 한국 종가가 '공식 종가(정규장 15:30)'인지 확인합니다.

2026-09-14부터 한국거래소 애프터마켓(16:00~20:00)이 생겼고, 포털 시세는 애프터마켓 끝 가격을 종가로 보여 줍니다.
전략·손절·증권사 기준가는 모두 공식 종가 기준이어야 하므로, 전략 자료(공개 데이터셋)와 야후 종가를 거래대금 상위 종목에서 비교합니다.
공개 실행 기록용이라 종목은 찍지 않고 일치 비율만 찍습니다.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
import trend_screener as ts  # noqa: E402
import live  # noqa: E402


def main() -> int:
    cache = ROOT / "trend_data" / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    D = live.load_kr_live(cache, None)
    C, V = D["panel"]["Close"], D["panel"]["Volume"]
    after = C.index[C.index >= pd.Timestamp("2026-09-14")]
    before = C.index[(C.index >= pd.Timestamp("2026-07-01")) & (C.index < pd.Timestamp("2026-09-14"))]
    liquid = (C * V).loc[after].mean().nlargest(120).index.tolist()
    y, _ = ts.yf_download_ex(liquid, str(before[0].date()), chunk=40)
    Y = y["Close"].reindex(columns=liquid)
    for lab, idx in (("애프터마켓 전(7/1~9/11)", before), ("애프터마켓 뒤(9/14~)", after)):
        a = C.loc[idx, liquid]
        b = Y.reindex(idx)
        m = a.notna() & b.notna() & (b > 0)
        d = (a[m] / b[m] - 1).abs().stack()
        if d.empty:
            print(f"{lab}: 비교할 자료 없음")
            continue
        print(f"{lab}: 비교 {len(d):,}건 · 0.1% 안 일치 {(d <= 0.001).mean() * 100:.1f}% · 1% 넘게 다름 {(d > 0.01).mean() * 100:.2f}%"
              f" · 중앙 차이 {d.median() * 100:.3f}%")
    # 날짜별로도(애프터마켓 뒤 마지막 10거래일)
    for day in after[-10:]:
        a, b = C.loc[day, liquid], Y.reindex([day]).iloc[0] if day in Y.index else None
        if b is None:
            print(f"  {day.date()}: 야후 자료 없음")
            continue
        m = a.notna() & b.notna() & (b > 0)
        d = (a[m] / b[m] - 1).abs()
        print(f"  {day.date()}: {int(m.sum())}종목 · 0.1% 안 일치 {(d <= 0.001).mean() * 100:.1f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
