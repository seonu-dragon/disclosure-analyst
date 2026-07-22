"""확장기능 — 주식매수선택권(스톡옵션) 부여.

종전에 "OO 스톡옵션 부여 내역" 은 의도 미분류로 원시 공시 목록만 덤프했다.
'주식매수선택권부여에관한신고' 는 거래소 자율공시라 DS005 에 없다 — 공급계약과 같이
원문 표준 서식을 규칙 파싱한다(경로 A).

## 무엇을 뽑고, 무엇을 뽑지 않는가

원문에서 **단일 값 필드는 안정적으로** 온다:

    부여방법     신주교부 / 자기주식교부   ← 희석 여부를 가른다
    부여일자     2026-07-16
    부여결의 기관  이사회 / 주주총회
    행사가격     보통주식 4,651원
    행사기간     시작일 ~ 종료일

**총 부여주식수는 뽑지 않는다.** 원문에 합계 행이 없고 대상자별 표에 분산돼 있어,
컬럼을 잘못 읽으면 '잠재 희석 N주' 라는 그럴듯한 오답이 나온다. 이 프로젝트가 가장
피하는 실패다 — 희석 규모가 필요하면 `share_count`(#4, 실제 발행주식 추이)로 사후
검증하는 편이 정확하다. 여기서는 지어내지 않고 대상자별 분산 사실만 남긴다.

## 신호

- **신주교부** — 행사 시 신주가 발행돼 희석된다. 행사기간이 곧 잠재 희석 창.
- **자기주식교부** — 보유 자사주로 지급, 희석 없음.
- **행사가격** — 부여 시점 기준. (현 주가 대비 in/out-of-money 판정은 주가 소스 필요 → 레이어2)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

import document
from dart_client import DartClient

MAX_PARSE = 8
TITLE_KEYWORD = "주식매수선택권"


def _clean(doc: str) -> str:
    return re.sub(r"\.[a-zA-Z_][\w-]*\s*\{[^}]*\}", "", doc)


def _val(doc: str, label: str) -> str | None:
    pat = re.escape(label).replace("ㆍ", r"[ㆍ·\.]?").replace(r"\ ", r"\s*")
    m = re.search(pat + r"\s*\n+\s*([^\n]+)", doc)
    if not m:
        m = re.search(pat + r"\s*[:：]\s*([^\n]+)", doc)
    if not m:
        return None
    v = m.group(1).strip()
    return None if v in ("", "-", "해당사항 없음") else v


def _kdate(v: str | None) -> str:
    if not v:
        return ""
    d = "".join(ch for ch in v if ch.isdigit())
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) >= 8 else v.strip()


def _won(v) -> str:
    n = "".join(ch for ch in str(v or "") if ch.isdigit())
    return f"{int(n):,}원" if n else "-"


@dataclass
class OptionGrant:
    rcept_no: str
    file_date: str = ""
    is_correction: bool = False
    method: str = ""            # 신주교부 / 자기주식교부
    grant_date: str = ""
    decision_body: str = ""
    exercise_price: str = ""
    exercise_start: str = ""
    exercise_end: str = ""

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    @property
    def dilutive(self) -> bool:
        """신주교부만 희석. 자기주식교부·현금차액정산은 희석 아님."""
        return "신주" in self.method

    @property
    def has_body(self) -> bool:
        return any((self.method, self.exercise_price, self.grant_date,
                    self.exercise_start))

    def line(self) -> str:
        tag = "[정정] " if self.is_correction else ""
        mark = "★ " if self.dilutive else ""
        head = f"{mark}{self.grant_date or self.file_date or '?'}  {tag}스톡옵션 부여"
        if self.method:
            head += f" ({self.method})"
        if self.exercise_price:
            head += f"\n        행사가격: {_won(self.exercise_price)}"
        if self.exercise_start or self.exercise_end:
            head += (f"\n        행사기간: {self.exercise_start or '?'} ~ "
                     f"{self.exercise_end or '?'}")
        if self.decision_body:
            head += f"\n        부여결의: {self.decision_body}"
        return head


@dataclass
class StockOptionProfile:
    ticker: str
    company: str = ""
    period: tuple[str, str] = ("", "")
    grants: list[OptionGrant] = field(default_factory=list)
    total_found: int = 0
    parsed: int = 0
    note: str = ""

    @property
    def rcept_nos(self) -> list[str]:
        return [g.rcept_no for g in self.grants if g.rcept_no]

    @property
    def records(self):
        return self.grants

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        real = [g for g in self.grants if not g.is_correction and g.has_body]
        if not real:
            return out
        dilutive = [g for g in real if g.dilutive]
        if dilutive:
            out.append(f"★ 신주교부 스톡옵션 부여 {len(dilutive)}건 — 행사 시 잠재 희석. "
                       f"실제 희석 규모는 발행주식 추이(#4)로 확인 권장")
            latest = dilutive[0]
            if latest.exercise_start:
                out.append(f"최근 부여 행사 개시: {latest.exercise_start} "
                           f"(행사가 {_won(latest.exercise_price)})")
        nondil = [g for g in real if not g.dilutive]
        if nondil:
            out.append(f"자기주식교부 등 비희석 부여 {len(nondil)}건")
        return out

    def render(self, limit: int = MAX_PARSE) -> str:
        lines = [f"[스톡옵션 부여] {self.company}({self.ticker}) · "
                 f"{self.period[0]}~{self.period[1]}"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        if not self.grants:
            lines.append("  해당 기간 주식매수선택권 부여 공시가 없습니다.")
            return "\n".join(lines)
        for g in self.grants[:limit]:
            lines.append(f"  {g.line()}")
            lines.append(f"        {g.url}")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        lines.append("  ※ 총 부여주식수는 대상자별로 원문에 분산돼 있어 합산치를 제시하지 "
                     "않습니다(오합산 방지). 희석 규모는 발행주식 추이로 확인하세요.")
        if self.total_found > self.parsed:
            lines.append(f"  ※ 부여 공시 {self.total_found}건 중 최근 {self.parsed}건만 "
                         f"구조화했습니다(원문 조회 비용).")
        return "\n".join(lines)


def parse_grant(rcept_no: str, file_date: str = "",
                is_correction: bool = False) -> OptionGrant:
    g = OptionGrant(rcept_no=rcept_no, file_date=file_date,
                    is_correction=is_correction)
    try:
        doc = _clean(document.fetch_plain(rcept_no))
    except Exception:
        return g
    g.method = _val(doc, "부여방법") or ""
    g.grant_date = _kdate(_val(doc, "부여일자"))
    g.decision_body = _val(doc, "부여결의 기관") or _val(doc, "부여결의기관") or ""
    m = re.search(r"행사가격\s*\(원\)\s*\n*\s*보통주식\s*\n*\s*([\d,]+)", doc)
    g.exercise_price = m.group(1) if m else (_val(doc, "행사가격") or "")
    ms = re.search(r"행사기간\s*시작일\s*\n*\s*([0-9년월일\s.\-]+?)\s*종료일"
                   r"\s*\n*\s*([0-9년월일\s.\-]+)", doc)
    if ms:
        g.exercise_start = _kdate(ms.group(1))
        g.exercise_end = _kdate(ms.group(2))
    return g


def build(ticker: str, *, begin: str = "20230101", end: str | None = None,
          client: DartClient | None = None, company: str = "",
          max_parse: int = MAX_PARSE) -> StockOptionProfile:
    client = client or DartClient()
    end = end or date.today().strftime("%Y%m%d")
    b = date(int(begin[:4]), int(begin[4:6]), int(begin[6:8]))
    e = date(int(end[:4]), int(end[4:6]), int(end[6:8]))
    prof = StockOptionProfile(ticker=ticker.zfill(6), company=company,
                              period=(begin, end))

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    rows = client.list_by_corp(corp_code, b, e, title_filter=TITLE_KEYWORD)
    # 부여만 본다 — 행사·취소·소멸 신고는 별개 이벤트다(희석 방향이 반대이거나 없다).
    rows = [r for r in rows if "주식매수선택권" in r["title"]
            and "부여" in r["title"]
            and "자회사" not in r["title"] and "종속회사" not in r["title"]]
    rows.sort(key=lambda r: r.get("fileDate", ""), reverse=True)
    prof.total_found = len(rows)
    if not rows:
        return prof

    prof.company = prof.company or (rows[0].get("company") or "")
    for r in rows[:max_parse]:
        prof.grants.append(parse_grant(
            r["rceptNo"], file_date=r.get("fileDate", ""),
            is_correction="정정" in r["title"]))
    prof.parsed = len(prof.grants)
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "149980"      # 하이로닉
    print(build(tk).render())
