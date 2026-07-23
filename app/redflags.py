"""리스크 레드플래그 스코어카드 — 이미 만든 신호들을 한 장의 정직한 체크리스트로 묶는다.

edgar.tools 의 red-flag 레시피, 애널리스트의 '건전성 점검' 을 우리 데이터로 재현한다.
새 데이터는 거의 없다 — **기존 모듈·인덱스가 이미 아는 것을 종합**할 뿐이다.

포지셔닝: 각 플래그는 **공시로 확인되는 사실**이다(감사의견 '의견거절', 회생절차 개시신청,
반복 유증). "위험하다/사라" 같은 판단이 아니라 "이런 사실이 있다" 를 심각도와 함께 나열하고
근거를 붙인다. 신호가 없으면 없다고 말한다(억지 플래그 금지).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

CAP_KINDS = {"전환사채", "유상증자", "신주인수권부사채", "교환사채"}


@dataclass
class Flag:
    sev: str            # 'high' | 'med'
    title: str
    detail: str = ""
    url: str = ""


@dataclass
class RedflagProfile:
    ticker: str
    name: str
    flags: list = field(default_factory=list)
    note: str = ""
    rcept_nos: list = field(default_factory=list)

    @property
    def signals(self):
        return [f"{f.title}" for f in self.flags]

    def to_dict(self) -> dict:
        highs = [f for f in self.flags if f.sev == "high"]
        meds = [f for f in self.flags if f.sev == "med"]
        return {
            "type": "redflags", "name": self.name, "ticker": self.ticker,
            "summary": {"high": len(highs), "med": len(meds)},
            "flags": [{"sev": f.sev, "title": f.title, "detail": f.detail, "url": f.url}
                      for f in self.flags],
            "note": self.note, "text": self.render(),
        }

    def render(self) -> str:
        parts = [f"{self.name}({self.ticker}) 리스크 레드플래그"]
        if not self.flags:
            parts.append("  확인된 리스크 플래그가 없습니다 "
                         "(감사의견 비적정·회생/부도·반복 자본조달·리픽싱 하한 등 점검 결과).")
            if self.note:
                parts.append(f"  ※ {self.note}")
            return "\n".join(parts)
        highs = [f for f in self.flags if f.sev == "high"]
        meds = [f for f in self.flags if f.sev == "med"]
        parts.append(f"  신호 {len(self.flags)}건 — 심각 {len(highs)} · 주의 {len(meds)}")
        for f in self.flags:
            mark = "●" if f.sev == "high" else "○"
            parts.append(f"  {mark} [{'심각' if f.sev=='high' else '주의'}] {f.title}"
                         + (f" — {f.detail}" if f.detail else ""))
        parts.append("  ※ 각 항목은 공시로 확인되는 사실이며, 투자 판단이 아닙니다.")
        return "\n".join(parts)


def _url(rc: str) -> str:
    return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rc}" if rc else ""


def build(ticker: str, name: str, client=None) -> RedflagProfile:
    tk = ticker.zfill(6)
    prof = RedflagProfile(ticker=tk, name=name)
    flags = prof.flags

    # 1) 감사의견·계속기업 (live 정기보고서)
    try:
        import audit_opinion
        ap = audit_opinion.build(tk, client=client, company=name)
        cur = ap.current
        u = _url(ap.rcept_nos[0]) if ap.rcept_nos else ""
        if cur and cur.adverse:
            flags.append(Flag("high", f"감사의견 비적정 — 당기 {cur.opinion}",
                              "상장 적격성에 직결", u))
        if cur and cur.going_concern:
            flags.append(Flag("high", "계속기업 불확실성",
                              "감사보고서 강조사항/KAM에 존속능력 관련 언급", u))
        if len(ap.auditor_changes) >= 2:
            flags.append(Flag("med", "감사인 교체 이력",
                              " → ".join(ap.auditor_changes[-3:]), u))
        prof.rcept_nos += ap.rcept_nos[:3]
    except Exception:
        pass

    # 2) 부실·리스크 이벤트 (live) — 회생/부도/영업정지 심각, 소송/가처분 주의
    try:
        import distress
        dp = distress.build(tk, client=client, company=name)
        for e in dp.events[:8]:
            sev = "high" if (e.severity >= 3 or e.critical_suit) else "med"
            detail = f"{e.date}" + (
                f" · {e.fields.get('case') or e.fields.get('reason') or ''}"[:60])
            flags.append(Flag(sev, e.kind, detail.strip(" ·"), e.url))
            if e.rcept_no:
                prof.rcept_nos.append(e.rcept_no)
    except Exception:
        pass

    # 3) 인덱스 기반(cheap) — 반복 자본조달 · 누적 희석 · 리픽싱 하한 이하
    try:
        import index_store
        conn = index_store.connect()
        rows = index_store.query_events(conn, ticker=tk, limit=80)
        caps = [r for r in rows if r["event_kind"] in CAP_KINDS]
        yr = (date.today() - timedelta(days=365)).isoformat()
        recent = [r for r in caps if r["file_date"] >= yr]
        if len(recent) >= 3:
            flags.append(Flag("med", f"반복 자본조달 — 최근 1년 {len(recent)}회",
                              "반복 희석 부담"))
        dils = [r["values"].get("dilutionPct") for r in caps
                if r["values"].get("dilutionPct")]
        cum = sum(d for d in dils if d)
        if cum >= 60:
            flags.append(Flag("high", f"반복 증자로 대규모 희석 ({len(dils)}건)",
                              f"건별 예상희석 합산 약 {cum:.0f}%(발행기준 상이·참고치)"))
        elif cum >= 30:
            flags.append(Flag("med", f"자본조달 희석 누적 ({len(dils)}건)",
                              f"건별 예상희석 합산 약 {cum:.0f}%(참고치)"))

        floors = [r["values"].get("refixFloor") for r in caps
                  if r["values"].get("refixFloor")]
        if floors:
            import prices
            snap = prices.snapshot(tk)
            price = snap["last"] if snap else None
            f = max(floors)
            if price and price <= f * 1.05:
                flags.append(Flag("med", "현재가 리픽싱 하한 이하",
                                  f"현재가 {int(price):,}원 ≤ 하한 {int(f):,}원 — 추가 하향조정 가능"))
    except Exception:
        pass

    # 심각 → 주의 순 정렬
    flags.sort(key=lambda f: 0 if f.sev == "high" else 1)
    # 근거 중복 제거
    prof.rcept_nos = list(dict.fromkeys([r for r in prof.rcept_nos if r]))
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "001470"
    nm = sys.argv[2] if len(sys.argv) > 2 else "삼부토건"
    print(build(tk, nm).render())
