"""확장기능 #4 — 주식 총수 현황 (희석의 사후 검증 · 발행 여력 · 유통주식).

## 세 가지를 답한다

1. **예고된 희석이 실현됐나** — 우리는 발행 시점의 예상 희석률만 갖고 있다. 연도별 실제
   발행주식수 추이를 붙이면 "그래서 실제로 얼마나 늘었나" 를 답할 수 있다.
2. **추가 조달 여력이 있나** — 정관상 발행한도(`isu_stock_totqy`) 대비 현재까지 발행한
   주식수. 한도에 근접하면 추가 유증·CB 에 **정관 변경(주주총회)** 이 필요하다.
   조달 계획의 실현 가능성을 가르는 제약이라 애널리스트가 실제로 확인하는 항목이다.
3. **오버행의 분모** — 유통주식수(`distb_stock_co`)와 자기주식수(`tesstk_co`).
   미전환 CB 물량을 유통주식수로 나눠야 실질 부담이 나온다.

## ⚠️ '비고' 행 주의

응답의 마지막 행은 `se='비고'` 이고, **숫자 칸에 텍스트가 들어온다**
(삼성전자: `profit_incnr='자사주소각'`). 숫자로 파싱하면 조용히 None 이 되지만,
행 자체를 주식 종류로 세면 합계가 틀린다. `se` 로 걸러낸다.

## 필드

    isu_stock_totqy        발행할 주식의 총수(정관상 한도)
    now_to_isu_stock_totqy 현재까지 발행한 주식의 총수
    now_to_dcrs_stock_totqy 현재까지 감소한 주식의 총수
    redc / profit_incnr / rdmstk_repy / etc   감소 사유별(감자·이익소각·상환·기타)
    istc_totqy             발행주식의 총수
    tesstk_co              자기주식수
    distb_stock_co         유통주식수
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

REPRT_ANNUAL = "11011"
SHARE_KINDS = ("보통주", "우선주", "종류주")   # '합계'·'비고' 는 별도 취급


def _num(v):
    t = str(v if v is not None else "").replace(",", "").strip()
    if not t or t == "-":
        return None
    try:
        return float(t)
    except ValueError:
        return None          # '자사주소각' 같은 텍스트가 숫자 칸에 오는 경우


@dataclass
class ShareLine:
    kind: str
    authorized: float | None = None      # 정관상 발행한도
    issued_ever: float | None = None     # 현재까지 발행
    decreased: float | None = None       # 현재까지 감소
    outstanding: float | None = None     # 발행주식 총수
    treasury: float | None = None        # 자기주식
    floating: float | None = None        # 유통주식
    retired_profit: float | None = None  # 이익소각
    reduced_capital: float | None = None  # 감자

    @property
    def headroom(self) -> float | None:
        """정관상 추가 발행 가능 주식수."""
        if self.authorized is None or self.issued_ever is None:
            return None
        return max(self.authorized - self.issued_ever, 0)

    @property
    def headroom_pct(self) -> float | None:
        if not self.authorized or self.headroom is None:
            return None
        return self.headroom / self.authorized * 100

    @property
    def treasury_pct(self) -> float | None:
        if not self.outstanding or self.treasury is None:
            return None
        return self.treasury / self.outstanding * 100


@dataclass
class ShareProfile:
    ticker: str
    company: str = ""
    year: str = ""
    lines: list[ShareLine] = field(default_factory=list)
    total: ShareLine | None = None
    history: dict[str, float] = field(default_factory=dict)   # 연도 → 보통주 발행주식총수
    note: str = ""
    # 근거 접수번호. 정기보고서 응답의 rcept_no 를 모아 인용으로 내보낸다.
    rcept_nos: list[str] = field(default_factory=list)

    @property
    def common(self) -> ShareLine | None:
        return next((l for l in self.lines if l.kind == "보통주"), None)

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        c = self.common
        if c:
            if c.headroom_pct is not None:
                out.append(f"정관상 발행 여력 {c.headroom:,.0f}주 "
                           f"(한도의 {c.headroom_pct:.0f}%)")
                if c.headroom_pct < 20:
                    out.append("★ 발행 여력 20% 미만 — 추가 조달 시 정관 변경(주주총회) 필요 가능성")
            if c.treasury_pct:
                out.append(f"자기주식 {c.treasury:,.0f}주 (발행주식의 {c.treasury_pct:.1f}%)")
            if c.retired_profit:
                out.append(f"이익소각 누계 {c.retired_profit:,.0f}주 — 주주환원 이력")

        # 연도별 발행주식수 추이 = 실제 희석
        if len(self.history) >= 2:
            years = sorted(self.history)
            first, last = years[0], years[-1]
            a, b = self.history[first], self.history[last]
            if a:
                growth = (b - a) / a * 100
                # 발행주식수가 줄어드는 경우도 있다(자사주 소각·감자). 그걸 '희석' 이라
                # 부르면 정반대 의미가 된다 — 삼성전자 -0.8% 를 희석으로 표기했었다.
                if growth > 0.5:
                    label = "실제 희석 발생"
                elif growth < -0.5:
                    label = "발행주식 감소(소각·감자 등) — 희석 아님"
                else:
                    label = "발행주식수 사실상 변동 없음"
                out.append(f"보통주 발행주식수 {first} {a:,.0f}주 → {last} {b:,.0f}주 "
                           f"({growth:+.1f}%) — {label}")
        return out

    def render(self) -> str:
        lines = [f"[주식 총수] {self.company}({self.ticker}) · {self.year}년 사업보고서 기준"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        for l in self.lines:
            # 발행 이력이 없는 주식 종류(정관에만 있고 미발행)는 표시하지 않는다.
            if l.outstanding is None and l.issued_ever is None:
                continue
            bits = [f"  {l.kind}"]
            if l.outstanding is not None:
                bits.append(f"발행 {l.outstanding:,.0f}주")
            if l.floating is not None:
                bits.append(f"유통 {l.floating:,.0f}주")
            if l.treasury:
                bits.append(f"자기주식 {l.treasury:,.0f}주")
            lines.append(" · ".join(bits))
            if l.authorized is not None and l.issued_ever is not None:
                lines.append(f"      정관한도 {l.authorized:,.0f}주 / 발행누계 "
                             f"{l.issued_ever:,.0f}주")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        return "\n".join(lines)


def _parse(row: dict) -> ShareLine:
    return ShareLine(
        kind=str(row.get("se") or "").strip(),
        authorized=_num(row.get("isu_stock_totqy")),
        issued_ever=_num(row.get("now_to_isu_stock_totqy")),
        decreased=_num(row.get("now_to_dcrs_stock_totqy")),
        outstanding=_num(row.get("istc_totqy")),
        treasury=_num(row.get("tesstk_co")),
        floating=_num(row.get("distb_stock_co")),
        retired_profit=_num(row.get("profit_incnr")),
        reduced_capital=_num(row.get("redc")),
    )


def build(ticker: str, *, year: str | None = None, history_years: int = 3,
          client: DartClient | None = None, company: str = "") -> ShareProfile:
    client = client or DartClient()
    year = year or str(date.today().year - 1)
    prof = ShareProfile(ticker=ticker.zfill(6), company=company, year=year)

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    def fetch(y: str):
        d = client.get("stockTotqySttus.json",
                       {"corp_code": corp_code, "bsns_year": y, "reprt_code": REPRT_ANNUAL})
        return d.get("list") or [] if str(d.get("status")) == "000" else []

    for row in fetch(year):
        prof.company = prof.company or str(row.get("corp_name") or "").strip()
        rc = str(row.get("rcept_no") or "").strip()
        if rc and rc not in prof.rcept_nos:
            prof.rcept_nos.append(rc)
        line = _parse(row)
        if line.kind in SHARE_KINDS:
            prof.lines.append(line)
        elif line.kind == "합계":
            prof.total = line
        # '비고' 행은 숫자 칸에 텍스트가 온다 — 버린다.

    # 연도별 보통주 발행주식총수 추이(실제 희석)
    for i in range(history_years):
        y = str(int(year) - i)
        for row in fetch(y):
            if str(row.get("se") or "").strip() == "보통주":
                v = _num(row.get("istc_totqy"))
                if v:
                    prof.history[y] = v
                break

    if not prof.lines:
        prof.note = f"{year}년 사업보고서에 주식 총수 기재가 없습니다."
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "340360"
    print(build(tk).render())
