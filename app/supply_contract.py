"""확장기능 — 공급계약(수주) 구조화.

기획서 §5 레이어1이 "공급계약: 계약상대, 계약금액, 매출 대비 비율, 계약기간, 계약조건"
을 넣기로 명시했으나 스키마·추출기가 없어 원시 공시 목록만 덤프하던 자리다.

## 왜 경로 A(규칙)로 뽑는가

'단일판매ㆍ공급계약체결' 은 **거래소 자율공시**라 DS005(주요사항보고서) API 에 없다.
대신 원문이 **번호 매긴 표준 서식**이다(실측):

    1. 판매ㆍ공급계약 구분 / 체결계약명
    2. 계약내역   계약금액(원) · 최근매출액(원) · 매출액대비(%)
    3. 계약상대   계약상대 · 회사와의 관계
    4. 판매ㆍ공급지역
    5. 계약기간   시작일 · 종료일
    6. 주요 계약조건
    7. 계약(수주)일자
    8. 공시유보 관련내용   유보사유 · 유보기한

라벨이 고정돼 있어 '라벨 → 다음 값' 규칙으로 뽑는다. 숫자는 LLM 을 거치지 않는다.
서식이 흔들려 값을 못 찾으면 지어내지 않고 None 으로 둔다.

## 신호 (검색이 못 하는 것)

- **매출액 대비 규모** — 단일 수주가 최근 매출의 상당 비율이면 실적 가시성이 크게
  바뀐다. 목록만 봐서는 규모를 모른다(제목의 무정보성, 기획서 S2).
- **공시유보** — 계약상대·금액을 감춘 수주. 그 자체가 판단 정보다.
- **계약기간 미정** — 시작/종료가 비어 있으면 이행 시점 불확실.
- **정정** — [기재정정] 은 계약금액·기간이 바뀐 것. 축소 방향이면 악재 신호.

## 비용

각 공시 원문을 받아야 해서 라이브 호출이 비싸다. 최근 `MAX_PARSE` 건만 구조화하고,
더 있으면 그 사실을 답변에 남긴다(조용히 자르지 않는다).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

import document
from dart_client import DartClient

MAX_PARSE = 8                      # 원문 구조화 상한(지연 예산)
TITLE_KEYWORD = "공급계약"          # 단일판매ㆍ공급계약체결
MATERIAL_REVENUE_RATIO = 10.0     # 최근 매출 대비 이 % 이상이면 '유의미한 수주'
LARGE_REVENUE_RATIO = 30.0        # ★ 대형 수주


def _clean(doc: str) -> str:
    doc = re.sub(r"\.[a-zA-Z_][\w-]*\s*\{[^}]*\}", "", doc)   # <style> 잔재 제거
    return doc


def _val(doc: str, label: str) -> str | None:
    """라벨 바로 뒤의 첫 비어있지 않은 값. 서식이 흔들리면 None."""
    # 라벨의 ㆍ·공백 변형을 흡수한다.
    pat = re.escape(label).replace("ㆍ", r"[ㆍ·\.]?").replace(r"\ ", r"\s*")
    m = re.search(pat + r"\s*\n+\s*([^\n]+)", doc)
    if not m:
        m = re.search(pat + r"\s*[:：]\s*([^\n]+)", doc)
    if not m:
        return None
    v = m.group(1).strip()
    return None if v in ("", "-", "해당사항 없음", "해당없음") else v


def _num(v: str | None):
    if v is None:
        return None
    s = v.replace(",", "").strip().rstrip("%")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        f = float(m.group())
    except ValueError:
        return None
    return None if f != f else f


def _won(v) -> str:
    if v is None:
        return "-"
    n = float(v)
    if abs(n) >= 1e12:
        return f"{n/1e12:,.2f}조원"
    if abs(n) >= 1e8:
        return f"{n/1e8:,.0f}억원"
    return f"{n:,.0f}원"


@dataclass
class Contract:
    rcept_no: str
    file_date: str = ""
    is_correction: bool = False
    name: str = ""
    amount: float | None = None
    recent_revenue: float | None = None
    revenue_ratio: float | None = None
    counterparty: str = ""
    relation: str = ""
    region: str = ""
    start_date: str = ""
    end_date: str = ""
    order_date: str = ""
    reserve_reason: str = ""

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    @property
    def withheld(self) -> bool:
        """계약상대·금액을 공시유보한 수주."""
        blob = f"{self.counterparty} {self.reserve_reason}"
        return ("유보" in blob) or (self.reserve_reason not in ("", "-"))

    @property
    def period_undefined(self) -> bool:
        return not self.start_date and not self.end_date

    @property
    def material(self) -> bool:
        return (self.revenue_ratio is not None
                and self.revenue_ratio >= MATERIAL_REVENUE_RATIO)

    @property
    def has_body(self) -> bool:
        return any((self.amount, self.revenue_ratio, self.counterparty, self.name))

    def line(self) -> str:
        mark = "★ " if (self.revenue_ratio or 0) >= LARGE_REVENUE_RATIO else ""
        tag = "[정정] " if self.is_correction else ""
        head = f"{mark}{self.file_date or self.order_date or '?'}  {tag}{self.name or '수주'}"
        if self.amount is not None:
            head += f"\n        계약금액: {_won(self.amount)}"
            if self.revenue_ratio is not None:
                head += f" (최근 매출 대비 {self.revenue_ratio:.1f}%)"
        cp = self.counterparty or ("(공시유보)" if self.withheld else "")
        if cp:
            head += f"\n        계약상대: {cp[:60]}"
            if self.relation:
                head += f" ({self.relation})"
        if self.region:
            head += f"\n        지역: {self.region[:60]}"
        if self.start_date or self.end_date:
            head += f"\n        계약기간: {self.start_date or '?'} ~ {self.end_date or '?'}"
        elif self.period_undefined:
            head += "\n        계약기간: 미정"
        if self.reserve_reason and self.reserve_reason != "-":
            head += f"\n        공시유보: {self.reserve_reason[:60]}"
        return head


@dataclass
class SupplyContractProfile:
    ticker: str
    company: str = ""
    period: tuple[str, str] = ("", "")
    contracts: list[Contract] = field(default_factory=list)
    total_found: int = 0            # 기간 내 공급계약 공시 수(구조화 전)
    parsed: int = 0
    note: str = ""

    @property
    def rcept_nos(self) -> list[str]:
        return [c.rcept_no for c in self.contracts if c.rcept_no]

    @property
    def records(self):
        return self.contracts    # retrieval.fetch_extension 의 has_body 판정용

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        real = [c for c in self.contracts if not c.is_correction and c.has_body]
        if not real:
            return out
        rated = [c for c in real if c.revenue_ratio is not None]
        if rated:
            biggest = max(rated, key=lambda c: c.revenue_ratio)
            if biggest.material:
                out.append(f"★ 최대 수주: {biggest.name[:24] or '계약'} "
                           f"{_won(biggest.amount)} (최근 매출 대비 "
                           f"{biggest.revenue_ratio:.1f}%, {biggest.file_date})")
            large = [c for c in rated if c.revenue_ratio >= LARGE_REVENUE_RATIO]
            if len(large) >= 2:
                out.append(f"매출 대비 30% 이상 대형 수주 {len(large)}건")
        amounts = [c.amount for c in real if c.amount is not None]
        if len(amounts) >= 2:
            out.append(f"기간 내 수주 {len(real)}건 · 합계 {_won(sum(amounts))}")
        withheld = [c for c in real if c.withheld]
        if withheld:
            out.append(f"공시유보 수주 {len(withheld)}건 — 계약상대/금액 비공개")
        corrected = [c for c in self.contracts if c.is_correction]
        if corrected:
            out.append(f"정정된 수주 {len(corrected)}건 — 계약금액·기간 변경 확인 필요")
        return out

    def render(self, limit: int = MAX_PARSE) -> str:
        lines = [f"[공급계약(수주)] {self.company}({self.ticker}) · "
                 f"{self.period[0]}~{self.period[1]}"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        if not self.contracts:
            lines.append("  해당 기간 단일판매ㆍ공급계약 공시가 없습니다.")
            return "\n".join(lines)
        for c in self.contracts[:limit]:
            lines.append(f"  {c.line()}")
            lines.append(f"        {c.url}")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        if self.total_found > self.parsed:
            lines.append(f"  ※ 기간 내 수주 공시 {self.total_found}건 중 최근 "
                         f"{self.parsed}건만 구조화했습니다(원문 조회 비용). "
                         f"나머지는 제목·일자만 확인됩니다.")
        return "\n".join(lines)


def parse_contract(rcept_no: str, file_date: str = "",
                   is_correction: bool = False, name: str = "") -> Contract:
    c = Contract(rcept_no=rcept_no, file_date=file_date,
                 is_correction=is_correction, name=name)
    try:
        doc = _clean(document.fetch_plain(rcept_no))
    except Exception:
        return c
    c.name = c.name or (_val(doc, "체결계약명") or _val(doc, "판매ㆍ공급계약 구분") or "")
    c.amount = _num(_val(doc, "계약금액(원)"))
    c.recent_revenue = _num(_val(doc, "최근매출액(원)") or _val(doc, "최근 매출액(원)"))
    c.revenue_ratio = _num(_val(doc, "매출액대비(%)") or _val(doc, "매출액 대비(%)"))
    c.counterparty = _val(doc, "계약상대") or ""
    c.relation = _val(doc, "회사와의 관계") or ""
    c.region = _val(doc, "판매ㆍ공급지역") or ""
    c.start_date = _val(doc, "시작일") or ""
    c.end_date = _val(doc, "종료일") or ""
    c.order_date = _val(doc, "계약(수주)일자") or ""
    c.reserve_reason = _val(doc, "유보사유") or ""
    # 매출대비만 있고 계약금액이 유보인 경우가 있다 — 그대로 둔다(허위 금액 금지).
    return c


def build(ticker: str, *, begin: str = "20230101", end: str | None = None,
          client: DartClient | None = None, company: str = "",
          max_parse: int = MAX_PARSE) -> SupplyContractProfile:
    client = client or DartClient()
    end = end or date.today().strftime("%Y%m%d")
    b = date(int(begin[:4]), int(begin[4:6]), int(begin[6:8]))
    e = date(int(end[:4]), int(end[4:6]), int(end[6:8]))
    prof = SupplyContractProfile(ticker=ticker.zfill(6), company=company,
                                 period=(begin, end))

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    rows = client.list_by_corp(corp_code, b, e, title_filter=TITLE_KEYWORD)
    # 자회사 대납 공시는 제목에 '자회사'/'종속회사' 가 붙는다 — 본 회사 수주가 아니다.
    rows = [r for r in rows if "공급계약" in r["title"]
            and "자회사" not in r["title"] and "종속회사" not in r["title"]]
    rows.sort(key=lambda r: r.get("fileDate", ""), reverse=True)
    prof.total_found = len(rows)
    if not rows:
        return prof

    prof.company = prof.company or (rows[0].get("company") or "")
    for r in rows[:max_parse]:
        prof.contracts.append(parse_contract(
            r["rceptNo"], file_date=r.get("fileDate", ""),
            is_correction="정정" in r["title"], name=""))
    prof.parsed = len(prof.contracts)
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "317400"      # 자이에스앤디
    print(build(tk).render())
