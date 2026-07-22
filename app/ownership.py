"""S3 — 지분 변동 시계열 재구성.

## 왜 필요한가

기획서 S3: 5%룰(대량보유상황보고)과 임원·주요주주 소유상황보고가 **건별로 흩어져 있어
누적 추이는 수작업**이다. 애널리스트가 "이 회사 최대주주 지분이 어떻게 변해왔나" 를 보려면
공시 수십 건을 열어 손으로 표를 만든다.

## 데이터

- `majorstock` — 대량보유 상황보고(5%룰). 보고자·주식수·비율·증감·보고사유
- `elestock` — 임원·주요주주 소유상황보고. 보고자·직위·등기여부·주식수·증감

둘 다 corp_code 만 주면 **전체 이력**을 돌려준다(기간 파라미터 불필요, 실측 확인).
다보링크 기준 각각 46건·20건.

## 해석 주의

- `stkrt` 는 **보고 시점의 지분율**이다. 발행주식수가 바뀌면(증자·CB 전환) 같은 주식수라도
  비율이 달라진다. 비율 변화를 전부 '매매' 로 읽으면 틀린다.
- 보고자 이름이 표기 흔들림을 겪는다(법인 약칭 등). 정규화는 공백 제거 수준까지만 하고,
  **동일인 판정을 단정하지 않는다.**
"""

from __future__ import annotations

from dataclasses import dataclass, field

from dart_client import DartClient


def _num(s):
    t = str(s or "").replace(",", "").replace("%", "").strip()
    if not t or t == "-":
        return None
    try:
        return float(t)
    except ValueError:
        return None


@dataclass
class OwnershipEvent:
    date: str
    rcept_no: str
    reporter: str
    shares: float | None
    shares_delta: float | None
    rate: float | None
    rate_delta: float | None
    reason: str = ""
    source: str = "대량보유"        # 대량보유 | 임원·주요주주
    position: str = ""              # 임원 직위(elestock)

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    def line(self) -> str:
        bits = [f"{self.date}", f"[{self.source}]", self.reporter]
        if self.position:
            bits.append(f"({self.position})")
        if self.rate is not None:
            bits.append(f"{self.rate:.2f}%")
        if self.rate_delta:
            bits.append(f"({self.rate_delta:+.2f}%p)")
        elif self.shares_delta:
            bits.append(f"({self.shares_delta:+,.0f}주)")
        if self.reason:
            bits.append(f"— {self.reason[:40]}")
        return " ".join(bits)


@dataclass
class OwnershipTimeline:
    ticker: str
    company: str
    events: list[OwnershipEvent] = field(default_factory=list)

    def by_reporter(self) -> dict[str, list[OwnershipEvent]]:
        out: dict[str, list[OwnershipEvent]] = {}
        for e in self.events:
            out.setdefault(e.reporter.replace(" ", ""), []).append(e)
        for v in out.values():
            v.sort(key=lambda e: e.date)
        return out

    @property
    def signals(self) -> list[str]:
        """읽어낼 수 있는 것만. 단정하지 않는다."""
        out: list[str] = []
        groups = self.by_reporter()

        for name, evs in groups.items():
            rates = [e for e in evs if e.rate is not None]
            if len(rates) >= 2:
                first, last = rates[0], rates[-1]
                delta = last.rate - first.rate
                if abs(delta) >= 3:
                    arrow = "확대" if delta > 0 else "축소"
                    out.append(f"{name}: {first.date} {first.rate:.2f}% → "
                               f"{last.date} {last.rate:.2f}% ({delta:+.2f}%p, 지분 {arrow})")

            # 5% 선을 넘나든 이력 = 보고의무 발생·소멸
            crossed = [e for e in rates if e.rate is not None]
            above = [e for e in crossed if e.rate >= 5]
            below = [e for e in crossed if e.rate < 5]
            if above and below:
                out.append(f"{name}: 5% 기준선을 넘나든 이력 있음 "
                           f"(보고의무 발생·소멸 반복)")

        # 임원 매도 누적
        sells = [e for e in self.events
                 if e.source == "임원·주요주주" and (e.shares_delta or 0) < 0]
        if len(sells) >= 3:
            total = sum(e.shares_delta or 0 for e in sells)
            out.append(f"임원·주요주주 매도 보고 {len(sells)}건 누적 {total:+,.0f}주")
        return out

    def render(self, limit: int = 25) -> str:
        lines = [f"[지분 변동 타임라인] {self.company}({self.ticker}) · {len(self.events)}건"]
        for e in sorted(self.events, key=lambda x: x.date, reverse=True)[:limit]:
            lines.append(f"  {e.line()}")
        sig = self.signals
        if sig:
            lines.append("")
            lines.append("[읽히는 것]")
            for s in sig:
                lines.append(f"  ▶ {s}")
        lines.append("")
        lines.append("※ 지분율은 보고 시점 기준입니다. 증자·전환 등으로 발행주식수가 바뀌면 "
                     "같은 주식수라도 비율이 달라지므로, 비율 변화를 모두 매매로 해석하면 안 됩니다.")
        return "\n".join(lines)


def build(ticker: str, *, client: DartClient | None = None,
          company: str = "") -> OwnershipTimeline:
    client = client or DartClient()
    corp_code = client.corp_map().get(ticker.zfill(6), "")
    tl = OwnershipTimeline(ticker=ticker.zfill(6), company=company)
    if not corp_code:
        return tl

    data = client.get("majorstock.json", {"corp_code": corp_code})
    for r in data.get("list", []) or []:
        tl.company = tl.company or r.get("corp_name", "")
        tl.events.append(OwnershipEvent(
            date=str(r.get("rcept_dt") or "").strip(),
            rcept_no=str(r.get("rcept_no") or "").strip(),
            reporter=str(r.get("repror") or "").strip(),
            shares=_num(r.get("stkqy")), shares_delta=_num(r.get("stkqy_irds")),
            rate=_num(r.get("stkrt")), rate_delta=_num(r.get("stkrt_irds")),
            reason=str(r.get("report_resn") or "").strip(), source="대량보유"))

    data = client.get("elestock.json", {"corp_code": corp_code})
    for r in data.get("list", []) or []:
        tl.company = tl.company or r.get("corp_name", "")
        tl.events.append(OwnershipEvent(
            date=str(r.get("rcept_dt") or "").strip(),
            rcept_no=str(r.get("rcept_no") or "").strip(),
            reporter=str(r.get("repror") or "").strip(),
            shares=_num(r.get("sp_stock_lmp_cnt")),
            shares_delta=_num(r.get("sp_stock_lmp_irds_cnt")),
            rate=_num(r.get("sp_stock_lmp_rate")),
            rate_delta=_num(r.get("sp_stock_lmp_irds_rate")),
            reason="", source="임원·주요주주",
            position=" ".join(x for x in (str(r.get("isu_exctv_ofcps") or "").strip(),
                                          str(r.get("isu_exctv_rgist_at") or "").strip())
                              if x and x != "-")))

    tl.events.sort(key=lambda e: e.date)
    return tl


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "340360"
    print(build(tk).render())
