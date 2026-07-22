"""확장기능 — 직원 고용 현황 (직원수 추이·구조조정 신호).

미사용 API `empSttus`(직원 현황)를 붙인다. 정기보고서라 연 1~4회 갱신이지만,
**직원수 급감은 사업 축소·구조조정의 선명한 신호**다. 실측: 삼부토건 437명 →
242명(-44.6%, 2024) — 같은 해 회생절차 개시신청과 맞물린다.

## 데이터

`empSttus.json` 은 사업부문 × 성별로 행이 쪼개져 온다(합계 행 없음). 회사 총원은
각 행의 `sm`(소계)를 합산한다. 정규직(`rgllbr_co`)·계약직(`cnttk_co`)·연간급여총액
(`fyer_salary_totamt`)도 같은 방식으로 집계한다. 숫자는 LLM 을 거치지 않는다.

## 신호

- **직원수 급감** — 전년 대비 -10% 이상이면 구조조정·사업 축소 신호.
- **계약직 비중 급등** — 고용 질 악화.
- **1인 평균급여 변화** — (총급여 / 총원). 급감은 성과 악화, 급등은 인력 고급화.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

REPRT_ANNUAL = "11011"


def _int(v) -> int:
    s = str(v if v is not None else "").replace(",", "").strip()
    return int(s) if s.lstrip("-").isdigit() else 0


def _won(v) -> str:
    n = float(v or 0)
    if abs(n) >= 1e8:
        return f"{n/1e8:,.1f}억원"
    if abs(n) >= 1e4:
        return f"{n/1e4:,.0f}만원"
    return f"{n:,.0f}원"


def _pct(cur, prev):
    if not prev:
        return None
    return (cur - prev) / abs(prev) * 100


@dataclass
class YearEmployment:
    year: str
    total: int = 0
    regular: int = 0
    contract: int = 0
    salary_total: float = 0.0

    @property
    def contract_ratio(self):
        return self.contract / self.total * 100 if self.total else None

    @property
    def per_capita(self):
        return self.salary_total / self.total if self.total and self.salary_total else None


@dataclass
class EmploymentProfile:
    ticker: str
    company: str = ""
    rcept_no: str = ""
    years: list[YearEmployment] = field(default_factory=list)   # 최신 → 과거
    note: str = ""

    @property
    def rcept_nos(self) -> list[str]:
        return [self.rcept_no] if self.rcept_no else []

    @property
    def records(self):
        return self.years

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        if len(self.years) < 2:
            return out
        cur, prev = self.years[0], self.years[1]
        r = _pct(cur.total, prev.total)
        if r is not None and abs(r) >= 10:
            if r <= -10:
                out.append(f"★ 직원수 급감 {prev.total:,}명 → {cur.total:,}명 "
                           f"({r:+.1f}%) — 사업 축소·구조조정 신호 ({cur.year})")
            else:
                out.append(f"직원수 급증 {prev.total:,}명 → {cur.total:,}명 "
                           f"({r:+.1f}%) — 사업 확장 ({cur.year})")
        if cur.contract_ratio is not None and prev.contract_ratio is not None:
            d = cur.contract_ratio - prev.contract_ratio
            if d >= 5:
                out.append(f"계약직 비중 {prev.contract_ratio:.0f}% → "
                           f"{cur.contract_ratio:.0f}% (+{d:.0f}%p) — 고용 질 변화")
        if cur.per_capita and prev.per_capita:
            pr = _pct(cur.per_capita, prev.per_capita)
            if pr is not None and abs(pr) >= 15:
                out.append(f"1인 평균급여 {_won(prev.per_capita)} → "
                           f"{_won(cur.per_capita)} ({pr:+.0f}%)")
        return out

    def render(self) -> str:
        lines = [f"[직원 고용현황] {self.company}({self.ticker})"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        if not self.years:
            lines.append("  정기보고서 직원 현황을 조회하지 못했습니다.")
            return "\n".join(lines)
        lines.append(f"  {'연도':<8}{'총원':>8}{'정규직':>8}{'계약직':>8}"
                     f"{'계약직%':>8}{'1인급여':>12}")
        for y in self.years:
            cr = f"{y.contract_ratio:.0f}%" if y.contract_ratio is not None else "-"
            pc = _won(y.per_capita) if y.per_capita else "-"
            lines.append(f"  {y.year+'년':<8}{y.total:>8,}{y.regular:>8,}"
                         f"{y.contract:>8,}{cr:>8}{pc:>12}")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        if self.rcept_no:
            lines.append(f"  근거: https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}")
        return "\n".join(lines)


def _year_total(client: DartClient, corp_code: str, year: int) -> tuple[YearEmployment | None, str]:
    d = client.get("empSttus.json", {"corp_code": corp_code, "bsns_year": str(year),
                                     "reprt_code": REPRT_ANNUAL})
    if str(d.get("status")) != "000" or not d.get("list"):
        return None, ""
    ye = YearEmployment(year=str(year))
    for row in d["list"]:
        ye.total += _int(row.get("sm"))
        ye.regular += _int(row.get("rgllbr_co"))
        ye.contract += _int(row.get("cnttk_co"))
        ye.salary_total += _int(row.get("fyer_salary_totamt"))
    rc = str(d["list"][0].get("rcept_no", ""))
    return ye, rc


def build(ticker: str, *, client: DartClient | None = None, company: str = "",
          years: int = 3) -> EmploymentProfile:
    client = client or DartClient()
    prof = EmploymentProfile(ticker=ticker.zfill(6), company=company)

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    base = date.today().year - 1
    for y in range(base, base - years - 1, -1):
        ye, rc = _year_total(client, corp_code, y)
        if ye and ye.total:
            prof.years.append(ye)
            prof.rcept_no = prof.rcept_no or rc
    if not prof.years:
        prof.note = ("정기보고서(사업보고서) 직원 현황이 조회되지 않습니다. "
                     "신규 상장·결산월 변경 등으로 아직 없을 수 있습니다.")
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "001470"
    print(build(tk).render())
