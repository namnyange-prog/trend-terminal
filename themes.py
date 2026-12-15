# -*- coding: utf-8 -*-
"""테마 트래커: 종목을 잘게 나눈 테마로 묶고, 테마별 기간 수익률(오늘·1주·1달·3달·6달·연초)을 계산합니다.

테마 정의
  · 미국: 트레이딩뷰 산업 분류(영문)를 묶은 테마 + 직접 고른 종목 목록(양자컴퓨터·비트코인 채굴 등)
  · 한국: 한국거래소 업종(짧은 이름) + 주요 제품 키워드 + 직접 고른 종목코드(원전·방산·로봇 등)
  한 종목이 여러 테마에 들어갈 수 있습니다(예: 원전 + 전력 인프라). 목록에 표시하는 대표 테마는 정의 순서상 첫 번째.

테마 수익률 = 유동성 기준을 넘는 구성 종목 수익률의 가중 평균(가중치 = 50일 평균 거래대금의 제곱근).
  동일 가중은 소형주 급등락에, 시가총액 가중은 초대형주 한두 개에 끌려가서 그 중간을 씁니다.
"""
from __future__ import annotations

import datetime as dt
import math
import re

import numpy as np
import pandas as pd

PERIODS = [("1d", "오늘", 1), ("1w", "1주", 5), ("1m", "1달", 21), ("3m", "3달", 63), ("6m", "6달", 126), ("ytd", "연초 이후", None)]
MIN_MEMBERS = 3
CLIP = (-0.95, 5.0)          # 액면분할 등 시세 오류 한 종목이 테마를 흔들지 않도록


def _t(*s):
    return set(" ".join(s).split())


# ── 미국 ─────────────────────────────────────────────────────────────
# k: 테마 이름, tk: 직접 고른 종목, ind: 트레이딩뷰 산업(영문), not_in: 이 테마에 이미 든 종목은 제외
US_THEMES = [
    {"k": "양자컴퓨터", "tk": _t("IONQ RGTI QBTS QUBT ARQQ LAES")},
    {"k": "비트코인 채굴", "tk": _t("MARA RIOT CLSK CIFR HUT BITF IREN WULF CORZ BTDR HIVE BTBT GREE SDIG CANG ABTC")},
    {"k": "크립토", "tk": _t("COIN MSTR GLXY CRCL BLSH BMNR SBET SMLR NAKA GEMI BKKT BTCS")},
    {"k": "사이버보안", "tk": _t("CRWD PANW ZS FTNT S OKTA CYBR NET QLYS TENB RPD VRNS CHKP GEN SAIL RBRK AKAM OSPN ATEN NTSK")},
    {"k": "AI 소프트웨어", "tk": _t("PLTR AI SOUN BBAI TEM PATH SNOW DDOG MDB ESTC GTLB INOD APP")},
    {"k": "AI 데이터센터", "tk": _t("CRWV NBIS APLD VRT SMCI DELL HPE CLS EQIX DLR")},
    {"k": "광통신·네트워크", "tk": _t("ANET CIEN LITE COHR AAOI FN CRDO ALAB CSCO GLW")},
    {"k": "메모리·스토리지", "tk": _t("MU WDC STX SNDK PSTG NTAP")},
    {"k": "반도체 장비", "tk": _t("AMAT LRCX KLAC ASML TER ONTO NVMI CAMT ACMR AEHR FORM KLIC UCTT ICHR MKSI COHU"),
     "ind": {"Electronic Production Equipment"}},
    {"k": "원전·우라늄", "tk": _t("CCJ UEC UUUU NXE DNN LEU OKLO SMR NNE BWXT URG EU LTBR CEG UROY")},
    {"k": "전력 인프라", "tk": _t("GEV ETN PWR HUBB POWL VST TLN NRG BE MYRG IESC EME")},
    {"k": "태양광", "tk": _t("FSLR ENPH SEDG RUN NXT ARRY SHLS CSIQ JKS DQ")},
    {"k": "배터리·리튬", "tk": _t("ALB SQM LAC SGML QS SLDP ENVX EOSE AMPX FLNC")},
    {"k": "희토류·핵심광물", "tk": _t("MP USAR UAMY NB TMC")},
    {"k": "우주", "tk": _t("RKLB ASTS LUNR PL RDW SPCE BKSY SPIR MNTS FLY KRMN VOYG IRDM VSAT GSAT")},
    {"k": "드론", "tk": _t("AVAV KTOS RCAT UMAC ONDS DPRO AIRO")},
    {"k": "로봇·자동화", "tk": _t("ISRG SYM ROK PRCT SERV RR CGNX ZBRA")},
    {"k": "유전체·유전자", "tk": _t("ILMN PACB TXG CRSP NTLA BEAM EDIT TWST GH NTRA EXAS VCYT MYGN CDNA RXRX ABSI PRME SRPT")},
    {"k": "비만 치료제", "tk": _t("LLY NVO VKTX ALT GPCR AMGN")},
    {"k": "전기차", "tk": _t("TSLA RIVN LCID NIO XPEV LI")},
    {"k": "중국 인터넷", "tk": _t("BABA PDD JD BIDU NTES TCOM BILI TME BEKE VIPS YMM KC FUTU WB")},
    {"k": "소셜미디어", "tk": _t("META SNAP PINS RDDT DJT BMBL MTCH GRND")},
    {"k": "핀테크·결제", "tk": _t("PYPL XYZ AFRM SOFI UPST TOST FOUR HOOD NU DLO MQ PAYO LC CHYM KLAR V MA GPN FIS")},
    {"k": "은광", "tk": _t("PAAS AG HL CDE EXK SVM FSM SSRM ASM USAS")},
    {"k": "금광", "ind": {"Precious Metals"}, "not_in": ["은광"]},
    {"k": "반도체", "ind": {"Semiconductors"}},
    {"k": "소프트웨어", "ind": {"Packaged Software"}},
    {"k": "IT 서비스", "ind": {"Information Technology Services", "Data Processing Services"}},
    {"k": "인터넷 서비스", "ind": {"Internet Software/Services"}},
    {"k": "하드웨어·전자장비", "ind": {"Computer Processing Hardware", "Computer Peripherals", "Computer Communications",
                                 "Electronic Components", "Electronic Equipment/Instruments", "Telecommunications Equipment"}},
    {"k": "바이오", "ind": {"Biotechnology"}},
    {"k": "제약", "ind": {"Pharmaceuticals: Major", "Pharmaceuticals: Generic", "Pharmaceuticals: Other"}},
    {"k": "의료기기", "ind": {"Medical Specialties"}},
    {"k": "헬스케어 서비스", "ind": {"Health Industry Services", "Hospital/Nursing Management", "Managed Health Care",
                              "Medical/Nursing Services", "Medical Distributors"}},
    {"k": "은행", "ind": {"Major Banks", "Regional Banks", "Savings Banks"}},
    {"k": "증권·자산운용", "ind": {"Investment Banks/Brokers", "Investment Managers", "Financial Publishing/Services",
                              "Financial Conglomerates"}},
    {"k": "보험", "ind": {"Life/Health Insurance", "Multi-Line Insurance", "Property/Casualty Insurance", "Specialty Insurance",
                        "Insurance Brokers/Services"}},
    {"k": "소비자 금융", "ind": {"Finance/Rental/Leasing"}},
    {"k": "리츠·부동산", "ind": {"Real Estate Investment Trusts", "Real Estate Development"}},
    {"k": "석유·가스", "ind": {"Integrated Oil", "Oil & Gas Production", "Oil Refining/Marketing", "Oil & Gas Pipelines"}},
    {"k": "유전 서비스", "ind": {"Oilfield Services/Equipment", "Contract Drilling"}},
    {"k": "석탄", "ind": {"Coal"}},
    {"k": "유틸리티", "ind": {"Electric Utilities", "Gas Distributors", "Water Utilities", "Alternative Power Generation"}},
    {"k": "철강", "ind": {"Steel"}},
    {"k": "금속·광산", "ind": {"Aluminum", "Other Metals/Minerals"}},
    {"k": "화학·소재", "ind": {"Chemicals: Agricultural", "Chemicals: Major Diversified", "Chemicals: Specialty", "Industrial Specialties",
                           "Containers/Packaging", "Pulp & Paper", "Forest Products", "Construction Materials", "Textiles"}},
    {"k": "산업재·기계", "ind": {"Industrial Machinery", "Industrial Conglomerates", "Trucks/Construction/Farm Machinery",
                            "Metal Fabrication", "Miscellaneous Manufacturing", "Electrical Products", "Building Products",
                            "Tools & Hardware", "Office Equipment/Supplies"}},
    {"k": "건설·엔지니어링", "ind": {"Engineering & Construction"}},
    {"k": "항공우주·방산", "ind": {"Aerospace & Defense"}},
    {"k": "항공사", "ind": {"Airlines"}},
    {"k": "운송·물류", "ind": {"Trucking", "Railroads", "Air Freight/Couriers", "Marine Shipping", "Other Transportation"}},
    {"k": "주택건설", "ind": {"Homebuilding"}},
    {"k": "자동차·부품", "ind": {"Motor Vehicles", "Auto Parts: OEM", "Automotive Aftermarket"}},
    {"k": "소매", "ind": {"Apparel/Footwear Retail", "Department Stores", "Discount Stores", "Drugstore Chains",
                        "Electronics/Appliance Stores", "Food Retail", "Home Improvement Chains", "Internet Retail",
                        "Specialty Stores", "Catalog/Specialty Distribution"}},
    {"k": "외식", "ind": {"Restaurants"}},
    {"k": "여행·레저", "ind": {"Hotels/Resorts/Cruise lines", "Hotels/Resorts/Cruiselines", "Recreational Products",
                           "Other Consumer Services"}},
    {"k": "카지노·베팅", "ind": {"Casinos/Gaming"}},
    {"k": "미디어·엔터", "ind": {"Broadcasting", "Cable/Satellite TV", "Media Conglomerates", "Movies/Entertainment",
                            "Publishing: Books/Magazines", "Publishing: Newspapers", "Advertising/Marketing Services"}},
    {"k": "통신", "ind": {"Major Telecommunications", "Wireless Telecommunications", "Specialty Telecommunications"}},
    {"k": "필수소비재", "ind": {"Beverages: Alcoholic", "Beverages: Non-Alcoholic", "Food: Major Diversified", "Food: Meat/Fish/Dairy",
                            "Food: Specialty/Candy", "Household/Personal Care", "Tobacco", "Consumer Sundries",
                            "Agricultural Commodities/Milling"}},
    {"k": "의류·신발", "ind": {"Apparel/Footwear"}},
    {"k": "가전·가구", "ind": {"Electronics/Appliances", "Home Furnishings", "Other Consumer Specialties"}},
    {"k": "기업 서비스", "ind": {"Miscellaneous Commercial Services", "Personnel Services", "Commercial Printing/Forms",
                             "Environmental Services"}},
    {"k": "도매 유통", "ind": {"Wholesale Distributors", "Electronics Distributors", "Food Distributors"}},
]

# ── 한국 ─────────────────────────────────────────────────────────────
# codes: 직접 고른 종목코드, lab: 세부 업종(짧은 이름), kw: 주요 제품·종목명 키워드(정규식)
KR_THEMES = [
    {"k": "원전", "codes": _t("034020 052690 051600 032820 083650 105840 046120 094820"), "kw": r"원자력|원전|핵연료"},
    {"k": "방산", "codes": _t("012450 047810 064350 079550 272210 103140"), "lab": {"방산(무기)"}, "kw": r"방산|방위산업|유도무기|탄약|화약"},
    {"k": "로봇", "codes": _t("277810 454910 108490 090360 117730 056080 348340"), "kw": r"로봇"},
    {"k": "우주항공", "lab": {"항공·우주"}, "kw": r"위성|우주|발사체"},
    {"k": "조선", "codes": _t("009540 010620 042660 329180 010140 077970"), "lab": {"조선"}, "kw": r"조선\s*기자재|선박\s*기자재|해양플랜트"},
    {"k": "반도체 장비", "lab": {"반도체 장비"}, "kw": r"반도체[^,/]{0,12}장비|웨이퍼[^,/]{0,8}장비"},
    {"k": "반도체", "lab": {"반도체", "반도체 부품", "반도체 소재"}, "kw": r"반도체|HBM|웨이퍼"},
    {"k": "2차전지", "lab": {"2차전지", "2차전지 소재", "2차전지 장비"},
     "kw": r"양극|음극|전해액|전해질|분리막|2차\s*전지|이차\s*전지|배터리|리튬|동박|전구체"},
    {"k": "수소·연료전지", "kw": r"수소|연료전지"},
    {"k": "태양광", "kw": r"태양광|태양전지|폴리실리콘|잉곳"},
    {"k": "전력기기·전선", "lab": {"전력기기", "전선·케이블", "전기장비"}, "kw": r"변압기|차단기|배전반|송전|전선|케이블"},
    {"k": "게임", "lab": {"게임"}, "kw": r"게임"},
    {"k": "엔터", "lab": {"음악·엔터", "공연·예술"}, "kw": r"엔터테인먼트|아티스트|매니지먼트"},
    {"k": "미디어·콘텐츠", "lab": {"영상 콘텐츠", "OTT·영상 제공", "방송", "광고", "출판"}},
    {"k": "화장품", "lab": {"화장품"}, "kw": r"화장품"},
    {"k": "미용 의료", "kw": r"보툴리눔|톡신|필러|미용"},
    {"k": "바이오", "lab": {"바이오 신약", "바이오의약품", "연구개발"}, "kw": r"신약|항체|바이오시밀러|세포치료|유전자"},
    {"k": "제약", "lab": {"제약"}},
    {"k": "의료기기", "lab": {"의료기기", "의료용품"}},
    {"k": "은행", "codes": _t("105560 055550 086790 316140 024110 138930 175330 139130 323410"), "lab": {"은행"}},
    {"k": "증권", "lab": {"증권·금융 서비스", "자산운용", "상품 중개"}},
    {"k": "보험", "lab": {"보험", "재보험", "보험 서비스"}},
    {"k": "지주회사", "lab": {"지주회사", "지주·경영 컨설팅", "지주·기타 금융"}, "not_in": ["은행"]},
    {"k": "디스플레이", "lab": {"디스플레이 장비", "디스플레이 부품"}},
    {"k": "전자부품·PCB", "lab": {"전자부품", "PCB·기판", "카메라 모듈"}},
    {"k": "하드웨어·광학", "lab": {"컴퓨터·주변기기", "영상·음향기기", "광학기기"}},
    {"k": "가전·가구", "lab": {"가전", "가구", "조명"}, "kw": r"가전|냉장고|세탁기|에어컨"},
    {"k": "통신", "lab": {"통신 서비스", "통신장비", "전기·통신 공사"}},
    {"k": "소프트웨어·IT", "lab": {"소프트웨어", "IT 서비스", "정보 서비스"}},
    {"k": "인터넷 플랫폼", "lab": {"인터넷 플랫폼"}},
    {"k": "자동차", "lab": {"완성차", "자동차 부품", "고무·타이어", "자동차 판매", "자동차 부품 판매", "자동차 차체나 트레일러",
                          "자동차 재제조 부품"}},
    {"k": "기계", "lab": {"일반 기계", "특수 기계", "정밀기기", "기계 도매", "금속 구조물·탱크", "기타 운송장비"}},
    {"k": "건설", "lab": {"건설(건축)", "건설(토목)", "전문 공사", "인테리어 공사", "엔지니어링", "건물설비 설치 공사"}},
    {"k": "건자재", "lab": {"시멘트", "요업", "유리", "비금속 광물", "제재 및 목재 가공", "나무제품"}},
    {"k": "철강", "lab": {"철강", "금속 주조", "금속 가공"}},
    {"k": "비철금속", "lab": {"비철금속"}},
    {"k": "화학", "lab": {"기초화학", "정밀화학", "합성수지·고무", "화학섬유", "비료·농약", "플라스틱 제품"}},
    {"k": "정유", "lab": {"정유", "연료 판매"}},
    {"k": "유틸리티", "lab": {"발전·전력", "도시가스", "증기, 냉·온수 및 공기조절 공급"}},
    {"k": "음식료", "lab": {"식품", "곡물가공", "육가공", "수산 가공", "제과", "음료", "주류", "사료", "담배", "식품 도매",
                          "동·식물성 유지 및 낙농제품", "과실, 채소 가공 및 저장 처리", "도시락 및 식사용 조리식품"}},
    {"k": "유통", "lab": {"유통(종합 소매)", "온라인·무점포 소매", "전문 도매", "생활용품 도매", "종합상사·도매",
                        "기타 생활용품 소매", "기타 상품 전문 소매", "음·식료품 및 담배 소매", "가전제품 및 정보통신장비 소매"}},
    {"k": "의류·패션", "lab": {"의류", "의류 소매", "가방·가죽", "직물", "편조의복", "신발 및 신발 부분품", "기타 섬유제품",
                           "방적 및 가공사", "의복 액세서리", "귀금속 및 장신용품"}},
    {"k": "항공사", "lab": {"항공사"}},
    {"k": "여행·레저", "lab": {"여행", "호텔·숙박", "레저·오락", "스포츠 서비스"}, "kw": r"카지노"},
    {"k": "해운·물류", "lab": {"해운", "육상 화물", "운송 서비스", "육상 여객 운송"}},
    {"k": "교육", "lab": {"교육(학원)", "교육지원 서비스", "초등 교육기관", "기타 교육기관"}},
    {"k": "제지·포장", "lab": {"제지", "골판지·포장", "기타 종이 및 판지 제품"}},
    {"k": "부동산", "lab": {"부동산"}},
    {"k": "환경·재활용", "lab": {"폐기물 처리", "재활용"}},
]
_KW = {}


def _kw(pat: str):
    if pat not in _KW:
        _KW[pat] = re.compile(pat)
    return _KW[pat]


def themes_of(market: str, sym: str, industry_en: str = "", label: str = "", products: str = "", name: str = "") -> list:
    """한 종목의 테마 목록(대표 테마가 먼저). industry_en: 트레이딩뷰 산업(미국), label/products: 한국거래소 업종·주요 제품(한국)."""
    out = []
    if market == "kr":
        code = str(sym).split(".")[0].zfill(6)
        text = f"{products or ''} {name or ''}"
        for t in KR_THEMES:
            if any(x in out for x in t.get("not_in", ())):
                continue
            if code in t.get("codes", ()) or (label and label in t.get("lab", ())) or (t.get("kw") and _kw(t["kw"]).search(text)):
                out.append(t["k"])
    else:
        s = str(sym).upper().replace(".", "-")
        for t in US_THEMES:
            if any(x in out for x in t.get("not_in", ())):
                continue
            if s in t.get("tk", ()) or (industry_en and industry_en in t.get("ind", ())):
                out.append(t["k"])
    return out


def theme_order(market: str) -> list:
    return [t["k"] for t in (KR_THEMES if market == "kr" else US_THEMES)]


def _ret(C: pd.DataFrame, k: int) -> pd.Series:
    if len(C) <= k:
        return pd.Series(np.nan, index=C.columns)
    return C.iloc[-1] / C.iloc[-1 - k] - 1


def board(market: str, C: pd.DataFrame, V: pd.DataFrame, names: dict, memberships: dict, tt: pd.Series | None = None,
          cand: set | None = None, tv: dict | None = None) -> dict:
    """테마별 기간 수익률 표.
    C, V: 종가·거래량(열 = 야후 종목코드), names: {야후코드: (표시 종목코드, 이름)},
    memberships: {야후코드: [테마…]}, tt: 추세 템플릿 통과 여부, cand: 스캔 후보 표시 종목코드 집합."""
    C = C.astype(float)
    last_date = C.index[-1]
    fresh = C.iloc[-6:].notna().any() if len(C) > 6 else C.iloc[-1].notna()     # 최근 거래 없는 종목 제외
    value50 = (C * V.reindex_like(C).fillna(0)).iloc[-50:].mean()
    if market == "kr":
        liquid = value50 >= 5e8                                  # 하루 평균 5억 원 이상
    else:
        liquid = (C.iloc[-1] >= 2) & (value50 >= 3e6)            # 2달러 이상, 하루 평균 300만 달러 이상
    ok = liquid & fresh & C.iloc[-1].notna()
    sma50 = C.iloc[-50:].mean()
    above50 = C.iloc[-1] > sma50
    rets = {}
    for key, _, k in PERIODS:
        if k is None:
            prev = C.index[C.index.year < last_date.year]
            if len(prev):
                base = C.loc[:prev[-1]].ffill().iloc[-1]
                r = C.iloc[-1] / base - 1
            else:
                r = pd.Series(np.nan, index=C.columns)
        else:
            r = _ret(C, k)
        rets[key] = r.clip(*CLIP)
    w = np.sqrt(value50.clip(lower=0)).fillna(0)
    order = theme_order(market)
    mem = {k: [] for k in order}
    for y, ths in memberships.items():
        if y in ok.index and bool(ok.get(y, False)):
            for t in ths:
                if t in mem:
                    mem[t].append(y)
    cand = cand or set()
    themes, used = [], set()
    for k in order:
        ys = mem[k]
        if len(ys) < MIN_MEMBERS:
            continue
        rr = []
        for key, _, _ in PERIODS:
            s = rets[key].reindex(ys)
            ww = w.reindex(ys)
            m = s.notna() & (ww > 0)
            rr.append(None if m.sum() < MIN_MEMBERS else round(float((s[m] * ww[m]).sum() / ww[m].sum() * 100), 2))
        disp = [names.get(y, (y, y))[0] for y in ys]
        themes.append({"k": k, "n": len(ys), "r": rr,
                       "up50": round(float(above50.reindex(ys).mean() * 100), 0),
                       "tt": int(tt.reindex(ys).fillna(False).astype(bool).sum()) if tt is not None else None,
                       "cand": sum(1 for d in disp if d in cand),
                       "m": disp})
        used.update(ys)
    stocks = {}
    for y in used:
        d, nm = names.get(y, (y, y))
        row = [nm] + [None if pd.isna(rets[key].get(y)) else round(float(rets[key][y]) * 100, 2) for key, _, _ in PERIODS]
        row.append(1 if (tt is not None and bool(tt.get(y, False))) else 0)
        row.append((tv or {}).get(y, ""))
        stocks[d] = row          # [이름, 기간 수익률(%)…, 추세 템플릿 통과(1/0), 트레이딩뷰 코드]
    return {"market": market, "date": str(last_date.date()), "periods": [[k, lab] for k, lab, _ in PERIODS],
            "weight": "구성 종목 수익률의 가중 평균(가중치 = 50일 평균 거래대금의 제곱근)",
            "liquid": "하루 평균 거래대금 5억 원 이상" if market == "kr" else "주가 2달러 이상, 하루 평균 거래대금 300만 달러 이상",
            "themes": themes, "stocks": stocks,
            "built": dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="minutes")}


def top_label(themes: list) -> str:
    return themes[0] if themes else ""


def summary_counts(labels) -> dict:
    """기준 집합의 대표 테마별 종목 수(섹터 점유율 화면의 분모)."""
    out = {}
    for x in labels:
        k = x or "기타"
        out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def _finite(x):
    return x is not None and not (isinstance(x, float) and math.isnan(x))
