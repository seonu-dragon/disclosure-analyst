"""기능 ③ 기업 이벤트 타임라인 — 종목 하나의 자본조달·지배구조 이력을 시간축에 편다.

`chain.py` 와의 차이:
- `chain.py` 는 **사채 한 건(회차)의 생애**를 관련공시 절에서 복원한다.
- 여기는 **회사 전체**의 이벤트를 인덱스에서 모아 시간순으로 세운다. 신규 커버리지 개시
  때 "이 회사가 지난 몇 년간 무슨 짓을 했나" 를 한 화면에 보는 용도다.

## 열린 리스크

기획서 ③의 핵심은 나열이 아니라 **미결 이벤트**다:
- 전환청구기간이 아직 안 끝난 CB → 잠재 희석이 남아 있다
- 만기가 도래하지 않은 사채 → 상환 부담
- 반복되는 자본조달 → 조달 의존 패턴

인덱스에 있는 조건 필드로 여기까지는 계산된다. 실제 미전환 **잔량**은 전환청구권행사
공시 본문에만 있어(`chain.parse_outstanding`) 별도 조회가 필요하다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import index_store

# 자본조달 성격 — 반복되면 그 자체가 패턴 신호다.
FUNDING_KINDS = {"유상증자", "전환사채", "신주인수권부사채", "교환사채", "유무상증자"}


@dataclass
class TimelineEvent:
    date: str
    kind: str
    rcept_no: str
    round_no: int | None
    values: dict
    absent: list
    detail: str = ""          # 인덱스 밖(리스크·M&A) 이벤트의 자유서술 요약
    severity: int = 0         # 0=자본조달 / 1=사안별 / 2=영업·재무 타격 / 3=존속 위협

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    def headline(self) -> str:
        v = self.values
        # 인덱스 밖 이벤트(리스크·M&A)는 자유서술 요약을 쓴다.
        if not v and self.detail:
            mark = "★ " if self.severity >= 2 else ""
            return f"{mark}{self.kind} · {self.detail}"
        bits = [self.kind]
        if self.round_no:
            bits.append(f"제{self.round_no}회차")
        if "amount" in v:
            bits.append(f"{v['amount'] / 1e8:,.1f}억원")
        if "dilutionPct" in v:
            bits.append(f"희석 {v['dilutionPct']}%")
        if "convPrice" in v:
            bits.append(f"전환가 {int(v['convPrice']):,}원")
        if "sharesPlanned" in v:
            bits.append(f"{int(v['sharesPlanned']):,}주 취득")
        if "counterparty" in v:
            bits.append(f"상대 {v['counterparty']}")
        return " · ".join(bits)


@dataclass
class Timeline:
    ticker: str
    company: str
    events: list[TimelineEvent] = field(default_factory=list)
    period: tuple[str, str] | None = None

    @property
    def funding_events(self) -> list[TimelineEvent]:
        return [e for e in self.events if e.kind in FUNDING_KINDS]

    @property
    def rcept_nos(self) -> list[str]:
        return [e.rcept_no for e in self.events if e.rcept_no][:20]

    @property
    def signals(self) -> list[str]:
        return self.open_risks()

    # retrieval.fetch_extension 의 has_body 판정용
    @property
    def records(self):
        return self.events

    def open_risks(self, today: date | None = None) -> list[str]:
        """미결 이벤트. **계산 가능한 것만** 말하고, 나머지는 한계로 밝힌다."""
        today = today or date.today()
        today_s = today.isoformat()
        risks: list[str] = []

        # 1) 전환·행사 기간이 아직 열려 있는 사채 = 잠재 희석
        pending_dilution = 0.0
        for e in self.events:
            v = e.values
            end = v.get("convEnd") or v.get("exerciseEnd") or v.get("exchangeEnd")
            if end and end > today_s:
                pct = v.get("dilutionPct")
                label = f"{e.date} {e.kind}" + (f" 제{e.round_no}회차" if e.round_no else "")
                risks.append(
                    f"{label} — 전환·행사 기간이 {end}까지 남아 있음"
                    + (f" (잠재 희석 {pct}%)" if pct else ""))
                if pct:
                    pending_dilution += pct

        if pending_dilution:
            risks.append(f"미행사 물량 합산 잠재 희석 약 {pending_dilution:.1f}% "
                         f"(발행 시점 기준 단순 합산 — 이미 전환된 분은 차감되지 않음)")

        # 2) 자본조달 반복
        funding = self.funding_events
        if len(funding) >= 3:
            total = sum(e.values.get("amount", 0) for e in funding)
            risks.append(f"조회 기간 내 자본조달 {len(funding)}회"
                         + (f", 합계 {total / 1e8:,.0f}억원" if total else "")
                         + " — 반복 조달 패턴")

        # 3) 리픽싱 하한이 낮은 사채 = 주가 하락 시 희석 확대
        for e in self.events:
            fp = e.values.get("refixFloorPct")
            if fp and fp <= 70.5:
                risks.append(f"{e.date} {e.kind} — 리픽싱 하한이 전환가의 {fp}% "
                             f"(규정 최저한도 수준, 주가 하락 시 희석 확대 여지 큼)")

        # 4) 존속·영업 타격 이벤트(회생·부도·영업정지·소송 등) — 신규 커버리지의 1급 경고
        severe = [e for e in self.events if e.severity >= 3]
        if severe:
            risks.append("존속 관련 사건: "
                         + ", ".join(f"{e.kind}({e.date})" for e in severe))
        struck = [e for e in self.events if e.severity == 2]
        if struck:
            risks.append("영업·재무 타격 사건: "
                         + ", ".join(f"{e.kind}({e.date})" for e in struck[:5]))
        return risks

    def render(self, today: date | None = None) -> str:
        head = f"[이벤트 타임라인] {self.company}({self.ticker})"
        if self.period:
            head += f"  {self.period[0]} ~ {self.period[1]}"
        lines = [head, f"이벤트 {len(self.events)}건 "
                 f"(자본조달 {len(self.funding_events)}회)", ""]
        for e in self.events:
            lines.append(f"  {e.date}  {e.headline()}")
            lines.append(f"             {e.url}")
        risks = self.open_risks(today)
        if risks:
            lines.append("")
            lines.append("[열린 리스크]")
            for r in risks:
                lines.append(f"  ! {r}")
        lines.append("")
        lines.append("※ 자본조달 이벤트는 사전 구축 인덱스, 리스크·M&A 는 라이브 조회 결과다. "
                     "미전환 사채의 실제 잔량은 전환청구권행사 공시 본문에만 있어 "
                     "이 타임라인에는 반영되지 않았습니다(별도 조회 필요).")
        return "\n".join(lines)


def _risk_events(ticker: str, client, begin: str | None) -> list[TimelineEvent]:
    """소송·부도·영업정지·회생 등 생존 리스크 이벤트를 타임라인 항목으로."""
    import distress
    b = (begin or "20230101").replace("-", "")
    prof = distress.build(ticker, begin=b, client=client)
    out: list[TimelineEvent] = []
    for e in prof.events:
        det = e.fields.get("case") or e.fields.get("reason") or e.fields.get("who") or ""
        out.append(TimelineEvent(date=e.date, kind=e.kind, rcept_no=e.rcept_no,
                                 round_no=None, values={}, absent=[],
                                 detail=det[:60], severity=e.severity))
    return out


def _mna_events(ticker: str, client, begin: str | None) -> list[TimelineEvent]:
    """타법인 주식·영업 양수도 등 M&A·구조조정 이벤트."""
    import mna
    b = (begin or "20230101").replace("-", "")
    prof = mna.build(ticker, begin=b, client=client)
    out: list[TimelineEvent] = []
    for e in prof.events:
        tgt = e.fields.get("target", "")
        amt = e.fields.get("amount")
        det = tgt[:30]
        if amt:
            from mna import _won
            det += f" {_won(amt)}"
            r = e.asset_ratio
            if r is not None:
                det += f" (총자산 {r:.0f}%)"
        # 총자산 대비 중대 거래는 영업 타격 수준(2)으로 본다.
        out.append(TimelineEvent(date=e.date, kind=e.kind, rcept_no=e.rcept_no,
                                 round_no=None, values={}, absent=[],
                                 detail=det, severity=2 if e.material else 1))
    return out


def build(ticker: str, *, begin: str | None = None, end: str | None = None,
          conn=None, client=None, enrich: bool = True) -> Timeline:
    """회사 전체 이벤트를 시간축에 편다.

    자본조달(인덱스)에 더해, `client` 가 있고 `enrich=True` 면 리스크·M&A 이벤트를
    라이브로 합쳐 **한 화면에 회사 전체 사건**을 세운다. 신규 커버리지 개시가 이 기능의
    노림수다. 라이브 조회가 실패해도 인덱스 타임라인은 그대로 나간다(부분 실패 허용).
    """
    conn = conn or index_store.connect()
    rows = index_store.query_events(conn, ticker=ticker.zfill(6),
                                    begin=begin, end=end, limit=500)
    company = rows[0]["company"] if rows else ""
    events = [TimelineEvent(date=r["file_date"], kind=r["event_kind"],
                            rcept_no=r["rcept_no"], round_no=r["round_no"],
                            values=r["values"], absent=r["absent"])
              for r in rows]

    if enrich and client is not None:
        for source in (_risk_events, _mna_events):
            try:
                events.extend(source(ticker, client, begin))
            except Exception:
                pass          # 라이브 조회 실패는 인덱스 타임라인을 막지 않는다
        if not company:
            company = next((e.detail for e in events if e.detail), "") and company

    events.sort(key=lambda e: e.date)
    cov = conn.execute("SELECT MIN(day) a, MAX(day) b FROM ingest_log").fetchone()
    # 표시 기간은 실제 이벤트 범위로 맞춘다 — 리스크 이벤트가 인덱스 시작보다 앞설 수 있다.
    dated = [e.date for e in events if e.date]
    lo = min(dated) if dated else (begin or cov["a"])
    hi = max(dated) if dated else (end or cov["b"])
    return Timeline(ticker=ticker.zfill(6), company=company, events=events,
                    period=(begin or lo, end or hi))


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "340360"
    print(build(tk).render(today=date(2026, 7, 18)))
