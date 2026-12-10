#!/usr/bin/env python3
"""
스터디 가이드의 아키텍처 그림을 Mermaid → 인라인 SVG 로 바꾼다 (2026-12-10).

ASCII 박스 그림은 한글 폭 때문에 줄이 어긋나고, 이미지 생성 모델은 화살표·한글 라벨을 틀린다.
그래서 그림을 Mermaid 코드로 두고 헤드리스 브라우저에서 SVG 로 렌더링해 HTML 에 직접 박는다.
가이드는 외부 JS 없는 단독 HTML 이라 런타임 mermaid.js 대신 미리 렌더링한다.

처리 대상:
  1. <pre class="mermaid">코드</pre>          → 바로 렌더링 (새 가이드는 생성기가 이렇게 쓴다)
  2. <div class="diagram">ASCII 박스</div>    → LLM(DeepSeek)으로 Mermaid 변환 후 렌더링
     폴더 트리(├── 만 있고 ┌ 박스가 없는 것)는 원래 모양이 더 맞아서 건드리지 않는다.
렌더링·변환에 실패한 그림은 원래 모습 그대로 둔다. 원본 Mermaid 는 <script type="text/plain" class="mermaid-src"> 로 남겨 나중에 고칠 수 있다.

사용: python scripts/render_diagrams.py study-guides/a.html [b.html ...]   (OPENROUTER_API_KEY 또는 ~/.claude-daily-report/config.json)
"""
import html
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

MODEL = "deepseek/deepseek-v3.2"  # 생성기와 같은 모델 — 그림 하나 변환에 입출력 ~2k 토큰, 94개 전체 백필이 1달러 미만
LOG = Path(__file__).with_name("render_diagrams.log.jsonl")

FIG_RE = re.compile(r'<div class="diagram" style="white-space:normal[^"]*">.*?</svg></div>\n'
                    r'<script type="text/plain" class="mermaid-src">\n(.*?)\n</script>', re.S)
PRE_RE = re.compile(r'<pre class="mermaid">(.*?)</pre>', re.S)
DIAGRAM_RE = re.compile(r'<div class="diagram">(.*?)</div>', re.S)

THEME = {
    "theme": "base",
    "themeVariables": {
        "background": "#161b22", "primaryColor": "#1c2333", "primaryTextColor": "#e6edf3",
        "primaryBorderColor": "#58a6ff", "lineColor": "#8b949e", "secondaryColor": "#161b22",
        "tertiaryColor": "#0d1117", "clusterBkg": "#0d1117", "clusterBorder": "#30363d",
        "edgeLabelBackground": "#161b22", "fontFamily": "-apple-system, 'Apple SD Gothic Neo', 'Noto Sans KR', sans-serif",
        "fontSize": "15px",
    },
    "flowchart": {"curve": "basis", "htmlLabels": True, "wrappingWidth": 260, "padding": 22},
    # 한글이 음절 단위로 잘리지 않게 (기본은 '결/정'처럼 단어 중간에서 끊긴다)
    # 줄 높이를 SVG 안에서 고정 — 가이드의 .diagram(line-height 1.4)을 물려받으면 렌더 때 잰 높이보다 커져 마지막 줄이 잘린다
    "themeCSS": ".nodeLabel, .edgeLabel, .cluster-label, p, foreignObject div { word-break: keep-all; line-height: normal !important; } foreignObject { overflow: visible; }",
    "securityLevel": "strict",
}

PROMPT = """[의도] 기술 스터디 문서의 ASCII 아키텍처 그림을 같은 내용의 Mermaid 다이어그램으로 옮긴다.
[맥락] 다크 테마 HTML 문서에 SVG 로 렌더링된다. 독자는 데이터·AI 엔지니어.
[제약]
- 그림에 있는 구성요소·라벨·화살표 방향·라벨 문구를 그대로 옮긴다. 없는 구성요소를 추가하지 않는다.
- flowchart TB 또는 LR 을 쓴다. 단, 시간 순서 상호작용이면 sequenceDiagram, 단순 계층·포함 관계면 subgraph 로 묶는다.
- 노드 라벨은 항상 큰따옴표로 감싼다. 줄바꿈은 <br/>. 보조 설명은 <small>...</small>.
- 저장소·DB 는 [("...")], 큐·로그는 [["..."]], 사용자·외부 행위자는 (["..."]) 모양.
- subgraph 제목은 한 줄로 짧게(<br/>·<small> 금지). 보조 설명이 필요하면 subgraph 안 노드 라벨에 넣는다.
- 노드 ID 는 영문 소문자+숫자만. 괄호·콜론 등 특수문자는 라벨 따옴표 안에만.
- 그림 옆의 ※ 주석 같은 설명문은 note 노드 하나로 넣거나 생략한다.
[출력] Mermaid 코드만. 코드펜스·설명 없이 첫 줄은 flowchart/sequenceDiagram.
"""


def api_key() -> str:
    key = os.environ.get("OPENROUTER_API_KEY", "")
    cfg = Path.home() / ".claude-daily-report" / "config.json"
    if not key and cfg.exists():
        key = json.loads(cfg.read_text()).get("openrouter_api_key", "")
    return key


def llm_to_mermaid(key: str, ascii_art: str, error: str = "") -> str:
    msg = PROMPT + "\n[ASCII 그림]\n" + ascii_art
    if error:
        msg += "\n\n[직전 변환이 렌더링 오류로 실패했다 — 고쳐서 다시]\n" + error[:500]
    payload = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": msg}],
                          "max_tokens": 2000, "temperature": 0.1}).encode()
    req = urllib.request.Request("https://openrouter.ai/api/v1/chat/completions", data=payload, method="POST",
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                text = json.loads(resp.read())["choices"][0]["message"]["content"].strip()
            return re.sub(r"^```(?:mermaid)?\s*|\s*```$", "", text).strip()
        except Exception as e:  # 일시 오류만 재시도, 3번 실패하면 이 그림은 원래대로 둔다
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))
    return ""


class Renderer:
    """헤드리스 Chromium 하나로 여러 그림을 렌더링한다."""

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch()
        self.page = self._browser.new_page()
        self.page.set_content(
            "<html><body><script type='module'>"
            "import m from 'https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs';"
            f"m.initialize(Object.assign({{startOnLoad:false}}, {json.dumps(THEME)}));window.mm=m;"
            "</script></body></html>")
        self.page.wait_for_function("window.mm !== undefined", timeout=30000)
        return self

    def render(self, code: str, svg_id: str) -> str:
        """성공하면 SVG 문자열, 실패하면 예외(메시지에 Mermaid 오류)."""
        return self.page.evaluate("async ([c, id]) => (await window.mm.render(id, c)).svg", [code, svg_id])

    def __exit__(self, *exc):
        self._browser.close()
        self._pw.stop()


def sanitize(code: str) -> str:
    """LLM 이 자주 내는 Mermaid 문법 실수를 기계적으로 고친다 (백필 94개 중 6개 실패 원인)."""
    code = code.replace('\\"', "#quot;")                       # 라벨 안 \" → 엔티티
    code = code.replace("([[", "[[").replace("]])", "]]")         # 없는 도형 조합
    # 예약어를 노드 ID 로 쓰면 파서가 깨진다(graph[...], --> graph). 따옴표 밖에서만 바꾼다.
    parts = code.split('"')
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r"(?<![\w-])graph(?![\w-])(?!\s+(?:TB|TD|LR|RL|BT)\b)", "graph_n", parts[i])
        parts[i] = re.sub(r"(?<![\w-])(end|style|class|click|default)(?=\s*[\[\(\{])", r"\1_n", parts[i])
    return '"'.join(parts)


def is_tree(text: str) -> bool:
    return "┌" not in text and ("├──" in text or "└──" in text)


def figure(svg: str, code: str) -> str:
    return ('<div class="diagram" style="white-space:normal;font-family:inherit;text-align:center">'
            f"{svg}</div>\n"
            f'<script type="text/plain" class="mermaid-src">\n{code}\n</script>')


def log(**row):
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def process(path: Path, r: Renderer, key: str) -> tuple:
    src = path.read_text(encoding="utf-8")
    ok = skipped = failed = 0
    counter = [0]

    def try_render(code: str):
        counter[0] += 1
        svg_id = f"dg-{re.sub(r'[^a-z0-9]', '', path.stem.lower())[:24]}-{counter[0]}"
        return r.render(code, svg_id)

    def on_pre(m):
        nonlocal ok, failed
        code = html.unescape(m.group(1)).strip()
        try:
            out = figure(try_render(code), code); ok += 1
            return out
        except Exception as e:
            failed += 1; log(file=path.name, kind="pre", status="render_fail", error=str(e)[:300])
            return m.group(0)

    def on_ascii(m):
        nonlocal ok, skipped, failed
        art = html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip("\n")
        if is_tree(art) or not key:
            skipped += 1
            return m.group(0)
        t0, err = time.time(), ""
        for attempt in range(2):  # 렌더링 오류는 오류 메시지를 붙여 한 번 더 변환
            try:
                code = sanitize(llm_to_mermaid(key, art, err))
                svg = try_render(code)
                ok += 1
                log(file=path.name, kind="ascii", status="ok", attempt=attempt + 1,
                    in_chars=len(art), out_chars=len(code), sec=round(time.time() - t0, 1))
                return figure(svg, code)
            except Exception as e:
                err = str(e)
        failed += 1
        log(file=path.name, kind="ascii", status="fail", error=err[:300], sec=round(time.time() - t0, 1))
        return m.group(0)

    if RERENDER:  # 이미 바꾼 그림을 저장된 Mermaid 원본으로 다시 렌더링 (LLM 호출 없음)
        src = FIG_RE.sub(lambda m: f'<pre class="mermaid">{html.escape(m.group(1))}</pre>', src)
    out = PRE_RE.sub(on_pre, src)
    out = DIAGRAM_RE.sub(on_ascii, out)
    if out != path.read_text(encoding="utf-8"):
        path.write_text(out, encoding="utf-8")
    return ok, skipped, failed


def main(files):
    key = api_key()
    totals = [0, 0, 0]
    with Renderer() as r:
        for f in files:
            res = process(Path(f), r, key)
            totals = [a + b for a, b in zip(totals, res)]
            print(f"{Path(f).name}: 변환 {res[0]} · 그대로 {res[1]} · 실패 {res[2]}")
    print(f"합계: 변환 {totals[0]} · 그대로 {totals[1]} · 실패 {totals[2]}")


RERENDER = False

if __name__ == "__main__":
    args = sys.argv[1:]
    if "--rerender" in args:
        RERENDER = True
        args.remove("--rerender")
    if not args:
        sys.exit(__doc__)
    main(args)
