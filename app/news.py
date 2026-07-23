"""뉴스 어댑터 — 회사 관련 최근 헤드라인.

가격 어댑터와 같은 포지션이다: 외부 소스(구글뉴스 RSS, 무료·이 환경 실동작)를 어댑터로
격리한다. 예선에서 외부 수집이 불허되면 이 모듈만 끄면 된다(overview 가 빈 리스트를 정상
처리한다). **에이전트는 뉴스를 '전망'이 아니라 '현재 벌어지는 사실의 근거'로만 붙인다** —
헤드라인과 출처·링크를 그대로 보여줄 뿐 해석해 사고 팔라 하지 않는다(포지셔닝 방어).
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

_UA = "Mozilla/5.0 (compatible; DisclosureAnalyst/0.1)"
_CACHE: dict = {}


def _get(url: str, timeout: float = 6.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _clean_title(title: str) -> str:
    # 구글뉴스 제목은 " - 매체명" 으로 끝난다(매체명·제목에 하이픈이 있어도). 출처는
    # 따로 다루므로 **마지막 구분자 기준**으로 떼어낸다(정규식보다 안정적).
    t = title.strip()
    return t.rsplit(" - ", 1)[0].strip() if " - " in t else t


def _dedup_key(title: str) -> str:
    # 같은 사건을 여러 매체가 다루면 제목이 거의 같다. 앞부분 정규화로 중복을 접는다.
    return re.sub(r"[\s\W]+", "", title)[:22]


def company_news(name: str, *, limit: int = 6, days: int = 21) -> list[dict]:
    """[{title, source, date(YYYY-MM-DD), url}] 최신순. 실패하면 빈 리스트."""
    if not name:
        return []
    # 라이선스 정책 스위치 — 구글뉴스 RSS 는 상용 재배포 라이선스가 아니다. 실배포 시
    # NEWS_ENABLED=0 으로 끄거나, 라이선스 소스 어댑터로 교체한다(DATA_SOURCES.md 참조).
    import config
    if config.get("NEWS_ENABLED", "1") != "1":
        return []
    ck = (name, limit, days)
    if ck in _CACHE:
        return _CACHE[ck]

    q = urllib.parse.quote(f"{name} when:{days}d")
    url = f"https://news.google.com/rss/search?q={q}&hl=ko&gl=KR&ceid=KR:ko"
    out: list[dict] = []
    seen: set[str] = set()
    try:
        root = ET.fromstring(_get(url))
        for it in root.findall(".//item"):
            title = _clean_title(it.findtext("title") or "")
            if not title:
                continue
            key = _dedup_key(title)
            if key in seen:                 # 같은 사건 여러 매체 — 하나만.
                continue
            seen.add(key)
            src = it.find("source")
            source = (src.text if src is not None else "") or ""
            pub = it.findtext("pubDate") or ""
            try:
                d = parsedate_to_datetime(pub).date().isoformat()
            except Exception:
                d = ""
            out.append({"title": title, "source": source.strip(),
                        "date": d, "url": (it.findtext("link") or "").strip()})
            if len(out) >= limit:
                break
    except Exception:
        out = []

    if out:                      # 일시적 실패([])는 캐시하지 않는다 — 다음 호출에 재시도.
        _CACHE[ck] = out
    return out


if __name__ == "__main__":
    for n in company_news("삼성전자"):
        print(f"  {n['date']}  [{n['source']}] {n['title']}")
