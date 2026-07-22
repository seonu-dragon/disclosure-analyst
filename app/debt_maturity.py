"""확장기능 #3 — 미상환 사채 잔액 · 만기 사다리.

## 왜 필요한가

우리 타임라인은 **발행 시점 조건**만 갖고 있다. "70억 CB 를 발행했다" 는 알지만 지금 얼마가
남았고 언제 갚아야 하는지는 모른다. 정기보고서의 미상환 잔액표가 그걸 준다.

    회사채  cprndNrdmpBlce
    단기사채 srtpdPsndbtNrdmpBlce
    기업어음 entrprsBilScritsNrdmpBlce

**1년 내 만기 도래 규모**가 유동성 리스크의 1차 지표다. CB 의 풋옵션 개시일(우리가 이미
추출한다)과 함께 보면 "언제 돈이 나가는가" 가 그려진다.

## ⚠️ 합계 행을 더하지 말 것

응답은 `공모` / `사모` / **`합계`** 세 행으로 온다(`remndr_exprtn2`).
공모+사모를 더하면서 합계 행까지 세면 **정확히 두 배**가 된다. 합계 행이 있으면 그것만 쓴다.

## 만기 버킷이 두 종류다

- **회사채**: 연 단위 — `yy1_below`, `yy1_excess_yy2_below`, … `yy10_excess`
- **단기사채·CP**: 일 단위 — `de10_below`, `de10_excess_de30_below`, … `de180_excess_yy1_below`

같은 API 군인데 스키마가 다르므로 버킷 정의를 유형별로 둔다. 하나로 뭉뚱그리면
1년 이내 집계가 조용히 틀린다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

REPRT_ANNUAL = "11011"

# (필드, 라벨, 1년 이내 여부)
YEAR_BUCKETS = [
    ("yy1_below", "1년 이하", True),
    ("yy1_excess_yy2_below", "1~2년", False),
    ("yy2_excess_yy3_below", "2~3년", False),
    ("yy3_excess_yy4_below", "3~4년", False),
    ("yy4_excess_yy5_below", "4~5년", False),
    ("yy5_excess_yy10_below", "5~10년", False),
    ("yy10_excess", "10년 초과", False),
]

DAY_BUCKETS = [
    ("de10_below", "10일 이하", True),
    ("de10_excess_de30_below", "10~30일", True),
    ("de30_excess_de90_below", "30~90일", True),
    ("de90_excess_de180_below", "90~180일", True),
    ("de180_excess_yy1_below", "180일~1년", True),
    ("yy1_excess_yy2_below", "1~2년", False),
    ("yy2_excess_yy3_below", "2~3년", False),
    ("yy3_excess", "3년 초과", False),
]

SOURCES = [
    ("cprndNrdmpBlce", "회사채", YEAR_BUCKETS),
    ("srtpdPsndbtNrdmpBlce", "단기사채", DAY_BUCKETS),
    ("entrprsBilScritsNrdmpBlce", "기업어음", DAY_BUCKETS),
]


def _num(v):
    t = str(v if v is not None else "").replace(",", "").strip()
    if not t or t == "-":
        return None
    try:
        return float(t)
    except ValueError:
        return None


@dataclass
class DebtBucket:
    label: str
    amount: float
    within_year: bool


@dataclass
class DebtBlock:
    kind: str                       # 회사채 | 단기사채 | 기업어음
    scope: str                      # 공모 | 사모 | 합계
    total: float | None = None
    buckets: list[DebtBucket] = field(default_factory=list)

    @property
    def within_year(self) -> float:
        return sum(b.amount for b in self.buckets if b.within_year)


@dataclass
class DebtProfile:
    ticker: str
    company: str = ""
    year: str = ""
    blocks: list[DebtBlock] = field(default_factory=list)
    note: str = ""
    # 근거 접수번호. 정기보고서 응답의 rcept_no 를 모아 인용으로 내보낸다.
    rcept_nos: list[str] = field(default_factory=list)

    @property
    def totals_by_kind(self) -> dict[str, DebtBlock]:
        """유형별 **합계 행만** 고른다. 없으면 공모·사모를 합산해 만든다."""
        out: dict[str, DebtBlock] = {}
        for kind in {b.kind for b in self.blocks}:
            same = [b for b in self.blocks if b.kind == kind]
            total_row = next((b for b in same if b.scope == "합계"), None)
            if total_row:
                out[kind] = total_row
                continue
            merged = DebtBlock(kind=kind, scope="공모+사모(합산)")
            acc: dict[str, DebtBucket] = {}
            for b in same:
                for bk in b.buckets:
                    if bk.label in acc:
                        acc[bk.label].amount += bk.amount
                    else:
                        acc[bk.label] = DebtBucket(bk.label, bk.amount, bk.within_year)
            merged.buckets = list(acc.values())
            merged.total = sum(bk.amount for bk in merged.buckets) or None
            out[kind] = merged
        return out

    @property
    def total_outstanding(self) -> float:
        return sum(b.total or 0 for b in self.totals_by_kind.values())

    @property
    def within_year_total(self) -> float:
        return sum(b.within_year for b in self.totals_by_kind.values())

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        total = self.total_outstanding
        near = self.within_year_total
        if not total:
            return out
        ratio = near / total * 100
        out.append(f"1년 내 만기 도래 {near/1e8:,.1f}억 / 총 미상환 {total/1e8:,.1f}억 "
                   f"({ratio:.0f}%)")
        if ratio >= 50:
            out.append("★ 미상환 잔액의 절반 이상이 1년 내 만기 — 차환·상환 계획 확인 필요")
        for kind, blk in self.totals_by_kind.items():
            if kind in ("단기사채", "기업어음") and blk.total:
                out.append(f"{kind} {blk.total/1e8:,.1f}억 — 단기 조달 의존도 확인")
        return out

    def render(self) -> str:
        lines = [f"[미상환 사채] {self.company}({self.ticker}) · {self.year}년 사업보고서 기준"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        if not self.blocks:
            lines.append("  미상환 사채 잔액이 없습니다(또는 해당 공시 없음).")
            return "\n".join(lines)

        for kind, blk in self.totals_by_kind.items():
            head = f"  {kind}"
            if blk.total:
                head += f" 총 {blk.total/1e8:,.1f}억"
            if blk.scope != "합계":
                head += f" [{blk.scope}]"
            lines.append(head)
            for bk in blk.buckets:
                mark = "◀ 1년 내" if bk.within_year else ""
                lines.append(f"      {bk.label:10s} {bk.amount/1e8:>10,.1f}억 {mark}")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        lines.append("")
        lines.append("※ 정기보고서 기준이라 최신 상환·발행은 반영되지 않을 수 있습니다.")
        return "\n".join(lines)


def build(ticker: str, *, year: str | None = None,
          client: DartClient | None = None, company: str = "") -> DebtProfile:
    client = client or DartClient()
    year = year or str(date.today().year - 1)
    prof = DebtProfile(ticker=ticker.zfill(6), company=company, year=year)

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    for api, kind, buckets in SOURCES:
        data = client.get(f"{api}.json", {"corp_code": corp_code, "bsns_year": year,
                                          "reprt_code": REPRT_ANNUAL})
        if str(data.get("status")) != "000":
            continue
        for row in data.get("list") or []:
            prof.company = prof.company or str(row.get("corp_name") or "").strip()
            block = DebtBlock(kind=kind,
                              scope=str(row.get("remndr_exprtn2") or "").strip() or "미상",
                              total=_num(row.get("sm")))
            for src, label, within in buckets:
                v = _num(row.get(src))
                if v:
                    block.buckets.append(DebtBucket(label, v, within))
            if block.buckets or block.total:
                prof.blocks.append(block)
                rc = str(row.get("rcept_no") or "").strip()
                if rc and rc not in prof.rcept_nos:
                    prof.rcept_nos.append(rc)

    if not prof.blocks:
        prof.note = f"{year}년 사업보고서에 미상환 사채 잔액 기재가 없습니다."
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "000500"
    print(build(tk).render())
