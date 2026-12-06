"""앱 아이콘 만들기: 청록 리퀴드 글래스 배경 + 고운바탕 굵은체 "t." (오른쪽 아래).
글자는 폰트 파일에서 윤곽선(path)으로 뽑아 넣으므로 어디서나 같은 모양으로 보입니다.
실행: python tools/make_icons.py  (playwright + 크롬 필요) → static/icons/*.png, static/icons/logo.svg
"""
import asyncio
import os
import sys
from pathlib import Path

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parents[1]
FONT = ROOT / "static" / "fonts" / "GowunBatang-Bold.woff2"
OUT = ROOT / "static" / "icons"
CHROME = os.environ.get("CHROME", "/usr/bin/google-chrome")


def glyph_path(text: str, size: float, right: float, baseline: float) -> str:
    """text 를 글자 높이 기준 size(px)로, 오른쪽 끝 x=right·글자 아랫선 y=baseline 에 맞춰 SVG path 로."""
    f = TTFont(FONT)
    cmap, gs, hmtx = f.getBestCmap(), f.getGlyphSet(), f["hmtx"]
    upm = f["head"].unitsPerEm
    names = [cmap[ord(c)] for c in text]
    # 실제 잉크 범위(첫 글자 왼쪽~마지막 글자 오른쪽)로 정렬
    from fontTools.pens.boundsPen import BoundsPen
    x, boxes = 0, []
    for n in names:
        bp = BoundsPen(gs)
        gs[n].draw(bp)
        boxes.append((x, bp.bounds))
        x += hmtx[n][0]
    xmin = min(b[0] + ox for ox, b in boxes if b)
    xmax = max(b[2] + ox for ox, b in boxes if b)
    ymin = min(b[1] for _, b in boxes if b)
    ymax = max(b[3] for _, b in boxes if b)
    s = size / (ymax - ymin)
    tx = right - xmax * s
    ty = baseline + ymin * s
    pen = SVGPathPen(gs)
    for (ox, _), n in zip(boxes, names):
        gs[n].draw(TransformPen(pen, (s, 0, 0, -s, tx + ox * s, ty)))
    return pen.getCommands()


def svg(kind: str) -> str:
    """kind: any(둥근 사각, 모서리 투명) · full(꽉 찬 사각: 아이폰 홈 화면) · mask(안드로이드 마스커블: 글자를 안쪽으로)."""
    W = 1024
    rx = 232 if kind == "any" else 0
    gp = glyph_path("t.", 360, 772, 770) if kind == "mask" else glyph_path("t.", 430, 858, 856)
    rim = (f'<rect x="5" y="5" width="{W - 10}" height="{W - 10}" rx="{rx - 5}" fill="none" stroke="url(#rim)" stroke-width="10"/>'
           if kind == "any" else "")
    return f'''<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 {W} {W}" width="{W}" height="{W}">
<defs>
  <clipPath id="sq"><rect width="{W}" height="{W}" rx="{rx}"/></clipPath>
  <clipPath id="gc"><path d="{gp}"/></clipPath>
  <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#0d343b"/><stop offset=".55" stop-color="#072128"/><stop offset="1" stop-color="#031014"/></linearGradient>
  <radialGradient id="o1" cx="0" cy="0" r="1" gradientUnits="userSpaceOnUse" gradientTransform="translate(240 230) scale(500)"><stop offset="0" stop-color="#a8fff0" stop-opacity=".9"/><stop offset="1" stop-color="#a8fff0" stop-opacity="0"/></radialGradient>
  <radialGradient id="o2" cx="0" cy="0" r="1" gradientUnits="userSpaceOnUse" gradientTransform="translate(880 690) scale(470)"><stop offset="0" stop-color="#1fc8b0" stop-opacity=".85"/><stop offset="1" stop-color="#1fc8b0" stop-opacity="0"/></radialGradient>
  <radialGradient id="o3" cx="0" cy="0" r="1" gradientUnits="userSpaceOnUse" gradientTransform="translate(140 920) scale(420)"><stop offset="0" stop-color="#2289a3" stop-opacity=".7"/><stop offset="1" stop-color="#2289a3" stop-opacity="0"/></radialGradient>
  <radialGradient id="sh" cx="0" cy="0" r="1" gradientUnits="userSpaceOnUse" gradientTransform="translate(330 60) scale(640 330)"><stop offset="0" stop-color="#fff" stop-opacity=".26"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></radialGradient>
  <linearGradient id="rim" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".7"/><stop offset=".35" stop-color="#fff" stop-opacity=".08"/><stop offset=".7" stop-color="#fff" stop-opacity=".04"/><stop offset="1" stop-color="#bffff4" stop-opacity=".4"/></linearGradient>
  <linearGradient id="spec" gradientUnits="userSpaceOnUse" x1="0" y1="{856 - 430 if kind != "mask" else 770 - 360}" x2="0" y2="{856 if kind != "mask" else 770}"><stop offset="0" stop-color="#fff" stop-opacity=".85"/><stop offset=".38" stop-color="#fff" stop-opacity=".12"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></linearGradient>
  <linearGradient id="edge" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#fff" stop-opacity="1"/><stop offset=".6" stop-color="#e6fffa" stop-opacity=".55"/><stop offset="1" stop-color="#9ff7e8" stop-opacity=".75"/></linearGradient>
  <filter id="soft" x="-20%" y="-20%" width="140%" height="140%"><feGaussianBlur stdDeviation="44"/></filter>
  <filter id="frost" x="-10%" y="-10%" width="120%" height="120%"><feGaussianBlur stdDeviation="20"/>
    <feColorMatrix type="matrix" values="1.15 0 0 0 .16  0 1.15 0 0 .22  0 0 1.15 0 .22  0 0 0 1 0"/></filter>
  <filter id="shadow" x="-30%" y="-30%" width="160%" height="160%"><feGaussianBlur stdDeviation="24"/></filter>
  <filter id="inner" x="-10%" y="-10%" width="120%" height="120%">
    <feGaussianBlur in="SourceAlpha" stdDeviation="9" result="b"/><feOffset in="b" dx="5" dy="10" result="o"/>
    <feComposite in="SourceAlpha" in2="o" operator="out" result="edge"/>
    <feFlood flood-color="#063a40" flood-opacity=".55"/><feComposite in2="edge" operator="in"/></filter>
  <g id="art">
    <rect width="{W}" height="{W}" fill="url(#bg)"/>
    <g filter="url(#soft)"><rect width="{W}" height="{W}" fill="url(#o3)"/><rect width="{W}" height="{W}" fill="url(#o2)"/><rect width="{W}" height="{W}" fill="url(#o1)"/></g>
  </g>
</defs>
<g clip-path="url(#sq)">
  <use xlink:href="#art" href="#art"/>
  <rect width="{W}" height="{W}" fill="url(#sh)"/>
  <path d="{gp}" fill="#00161c" opacity=".55" transform="translate(0 20)" filter="url(#shadow)"/>
  <g clip-path="url(#gc)">
    <use xlink:href="#art" href="#art" filter="url(#frost)"/>
    <rect width="{W}" height="{W}" fill="#ffffff" opacity=".46"/>
    <rect width="{W}" height="{W}" fill="url(#spec)"/>
  </g>
  <path d="{gp}" fill="#000" filter="url(#inner)"/>
  <path d="{gp}" fill="none" stroke="url(#edge)" stroke-width="6"/>
  {rim}
</g>
</svg>'''


async def render(svgs: dict) -> None:
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=CHROME if Path(CHROME).exists() else None, args=["--no-sandbox"])
        pg = await b.new_page()
        for name, (kind, px) in svgs.items():
            await pg.set_viewport_size({"width": px, "height": px})
            await pg.set_content(f'<html><body style="margin:0;background:transparent"><img src="data:image/svg+xml;base64,'
                                 + __import__("base64").b64encode(svg(kind).encode()).decode()
                                 + f'" width="{px}" height="{px}" style="display:block"></body></html>')
            await pg.wait_for_timeout(150)
            await pg.screenshot(path=str(OUT / name), omit_background=True, clip={"x": 0, "y": 0, "width": px, "height": px})
        await b.close()


def main() -> int:
    import xml.etree.ElementTree as ET
    for k in ("any", "full", "mask"):
        ET.fromstring(svg(k))        # 깨진 SVG면 여기서 멈춤
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "logo.svg").write_text(svg("any"), encoding="utf-8")
    asyncio.run(render({
        "icon-512.png": ("any", 512), "icon-192.png": ("any", 192), "favicon.png": ("any", 64),
        "apple-touch-icon.png": ("full", 180),
        "maskable-512.png": ("mask", 512), "maskable-192.png": ("mask", 192),
        
    }))
    from PIL import Image
    for n in ("icon-512.png", "apple-touch-icon.png", "maskable-512.png"):
        im = Image.open(OUT / n).convert("RGBA")
        cols = len(set(im.resize((32, 32)).getdata()))
        if cols < 40:
            raise SystemExit(f"{n}: 그림이 거의 비어 있음(색 {cols}가지) — SVG 확인")
    print("아이콘 생성:", ", ".join(sorted(p.name for p in OUT.iterdir())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
