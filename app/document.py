"""공시 원문(document.xml) 수집·정규화.

DS005 가 못 주는 것 — 특히 **풋옵션·콜옵션** — 은 원문에만 있다. 원문은
`document.xml?rcept_no=...` 로 zip 을 받아 푼다(실측 확인).

인코딩 주의: DART 원문은 파일마다 utf-8 / cp949 / euc-kr 가 섞여 온다. 하나로 가정하면
한글이 깨진 채 조용히 흘러가므로 순서대로 시도한다.
"""

from __future__ import annotations

import io
import re
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import config

DOC_URL = "https://opendart.fss.or.kr/api/document.xml"
UA = "Disclosure-Analyst/0.1"

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t ]+")
_NL = re.compile(r"\n{3,}")


class DocumentError(RuntimeError):
    pass


def _decode(raw: bytes) -> str:
    for enc in ("utf-8", "cp949", "euc-kr"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")     # 마지막 수단 — 손실을 감수하고 진행


def fetch_raw(rcept_no: str, *, cache: bool = True) -> str:
    """원문 zip 을 받아 안의 문서를 모두 이어붙인 원시 텍스트(태그 포함)."""
    cache_path = config.CACHE_DIR / "document" / f"{rcept_no}.txt"
    if cache and cache_path.exists():
        return cache_path.read_text(encoding="utf-8")

    url = f"{DOC_URL}?{urllib.parse.urlencode({'crtfc_key': config.dart_key(), 'rcept_no': rcept_no})}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=90) as resp:
        blob = resp.read()

    if blob[:2] != b"PK":
        # zip 이 아니면 대개 status 를 담은 XML 오류 응답이다.
        raise DocumentError(f"{rcept_no}: zip 이 아님 — {_decode(blob[:300])}")

    parts: list[str] = []
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        for name in zf.namelist():
            parts.append(_decode(zf.read(name)))
    text = "\n".join(parts)

    if cache:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(text, encoding="utf-8")
    return text


def to_plain(raw: str) -> str:
    """태그 제거 + 공백 정규화. 줄바꿈은 표 경계 단서라 완전히 뭉개지 않는다."""
    text = _TAG.sub(" ", raw)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    text = _WS.sub(" ", text)
    text = _NL.sub("\n\n", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def fetch_plain(rcept_no: str, *, cache: bool = True) -> str:
    return to_plain(fetch_raw(rcept_no, cache=cache))


# --------------------------------------------------------------------- 구간 추출

def find_sections(plain: str, anchors: tuple[str, ...], *,
                  before: int = 200, after: int = 2500,
                  merge_gap: int = 400) -> list[tuple[int, int]]:
    """앵커 주변 구간을 찾아 겹치는 것끼리 합친다.

    원문 전체를 LLM 에 넣지 않기 위한 1차 필터다. 공시 하나가 1~2만자라 전량 투입은
    비용·지연·정확도 모두에서 손해고, 평가 서버 지연 예산도 여기서 샌다.
    """
    spans: list[tuple[int, int]] = []
    for anchor in anchors:
        for m in re.finditer(re.escape(anchor), plain):
            spans.append((max(0, m.start() - before), min(len(plain), m.end() + after)))
    if not spans:
        return []

    spans.sort()
    merged = [spans[0]]
    for start, end in spans[1:]:
        last_start, last_end = merged[-1]
        if start - last_end <= merge_gap:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def extract(plain: str, anchors: tuple[str, ...], *, max_chars: int = 8000, **kw) -> str:
    """앵커 구간들을 이어 붙여 돌려준다.

    상한을 넘을 때 문서 앞에서부터 자르면 안 된다 — 조항 세부는 대개 뒤쪽
    '기타 투자판단에 참고할 사항' 자유기재란에 있어서, 앞에서 자르면 정작 필요한
    부분이 통째로 날아간다(실측: 그래피 18,993자 중 해당 절이 3,953자 이후).

    그래서 **앵커 밀도가 높은 구간부터** 예산을 채우고, 마지막에 문서 순서로 되돌린다.
    """
    spans = find_sections(plain, anchors, **kw)
    if not spans:
        return ""

    def density(span: tuple[int, int]) -> int:
        chunk = plain[span[0]:span[1]]
        return sum(chunk.count(a) for a in anchors)

    ranked = sorted(spans, key=density, reverse=True)
    picked: list[tuple[int, int]] = []
    budget = max_chars
    for span in ranked:
        length = span[1] - span[0]
        if length <= budget:
            picked.append(span)
            budget -= length
        elif budget > 500:                 # 남은 예산이 쓸모 있을 때만 부분 편입
            picked.append((span[0], span[0] + budget))
            budget = 0
        if budget <= 0:
            break

    picked.sort()
    return "\n\n[...]\n\n".join(plain[s:e] for s, e in picked)
