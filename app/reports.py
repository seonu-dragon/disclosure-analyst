"""증권사 리포트 어댑터 — 네이버 금융 리서치(종목분석) 목록.

best-effort 다. 소스가 HTML 스크래핑이라 서식이 바뀌면 깨질 수 있고, 그때는 **조용히
빈 리스트**를 돌려준다(overview 가 '리포트 없음'으로 정직하게 표시). 리포트 '내용'을 읽어
투자의견을 만들지 않는다 — 제목·증권사·날짜·원문 링크만 모은다. 해석은 사람 몫이다.
"""

from __future__ import annotations

import re
import urllib.request

_UA = "Mozilla/5.0 (compatible; DisclosureAnalyst/0.1)"
_CACHE: dict = {}


def _get_text(url: str, timeout: float = 6.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("euc-kr", "replace")


def _iso(yymmdd: str) -> str:
    # "26.07.21" → "2026-07-21"
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{2})", yymmdd or "")
    return f"20{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else ""


def company_reports(ticker: str, *, limit: int = 5) -> list[dict]:
    """[{title, broker, date(YYYY-MM-DD), url}] 최신순. 실패/없음이면 빈 리스트."""
    t = ticker.zfill(6)
    # 라이선스 정책 스위치 — 네이버 리서치 스크래핑은 상용 라이선스가 아니다. 실배포 시
    # REPORTS_ENABLED=0 으로 끄거나 라이선스 소스로 교체한다(DATA_SOURCES.md 참조).
    import config
    if config.get("REPORTS_ENABLED", "1") != "1":
        return []
    if t in _CACHE:
        return _CACHE[t]

    url = ("https://finance.naver.com/research/company_list.naver"
           f"?searchType=itemCode&itemCode={t}")
    out: list[dict] = []
    try:
        html = _get_text(url)
        # 행 단위로 쪼개 company_read 링크가 있는 블록만 파싱한다.
        for block in re.split(r"<tr", html):
            if "company_read.naver?nid=" not in block:
                continue
            m = re.search(r'company_read\.naver\?nid=(\d+)[^"]*"[^>]*>\s*([^<]+?)\s*</a>', block)
            if not m:
                continue
            nid, title = m.group(1), re.sub(r"\s+", " ", m.group(2)).strip()
            broker = re.search(r">\s*([^<>]{2,20}증권)\s*<", block)
            when = re.search(r"(\d{2}\.\d{2}\.\d{2})", block)
            pdf = re.search(r'href="(https?://[^"]+\.pdf)"', block)
            out.append({
                "title": title,
                "broker": broker.group(1).strip() if broker else "",
                "date": _iso(when.group(1)) if when else "",
                "url": (pdf.group(1) if pdf
                        else f"https://finance.naver.com/research/company_read.naver?nid={nid}"),
            })
            if len(out) >= limit:
                break
    except Exception:
        out = []

    if out:                      # 일시적 스크래핑 실패는 캐시하지 않는다.
        _CACHE[t] = out
    return out


if __name__ == "__main__":
    for r in company_reports("005930"):
        print(f"  {r['date']}  [{r['broker']}] {r['title']}  {r['url'][:60]}")
