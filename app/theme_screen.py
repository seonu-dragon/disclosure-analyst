"""테마 × 공시 교차 스크리닝 — 두 인덱스를 잇는다.

## 왜 이게 차별화인가

    "D램 하는 회사 중 최근 리픽싱 CB 발행한 곳"

이 질문에 답하려면 **두 가지를 동시에** 알아야 한다:

1. 어떤 회사가 D램을 하는가 → 사업보고서 「사업의 내용」 (2,624개사)
2. 그중 누가 CB를 발행했고 조건이 무엇인가 → 주요사항보고서 정형화 (2년치)

DART 는 회사 단위 검색만 되고, 두 정보는 **다른 보고서**에 있다.
검색 도구는 문서를 찾아줄 뿐 이 교차를 못 한다. 사람이 하려면
사업보고서 수백 건을 읽어 후보를 추린 뒤 각각의 공시 이력을 확인해야 한다.

실측 교차 규모:

    D램    사업매칭 60개사 → 그중 CB 발행 17개사
    이차전지 사업매칭 60개사 → 그중 CB 발행 20개사
    리츠    사업매칭 47개사 → 그중 CB 발행  3개사

## 정직성

**두 인덱스의 커버리지가 다르다.** 사업 인덱스는 최신 사업보고서 1건 기준이고,
공시 인덱스는 2년치다. 사업 내용이 최근 바뀐 회사는 어긋날 수 있다.
또 키워드 검색이라 **표현이 다르면 누락**된다 — 결과를 '전수' 로 제시하면 안 된다.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import business_index
import index_store

# 테마 후보를 얼마나 넓게 잡을지. 넓힐수록 재현율↑ 정밀도↓.
THEME_POOL = 80


@dataclass
class ScreenHit:
    ticker: str
    company: str
    theme_score: float
    theme_terms: list[str] = field(default_factory=list)
    theme_rcept: str = ""
    events: list[dict] = field(default_factory=list)

    @property
    def event_count(self) -> int:
        return len(self.events)

    @property
    def total_amount(self) -> float:
        return sum(e.get("amount") or 0 for e in self.events)

    @property
    def max_dilution(self) -> float | None:
        vals = [e["dilution_pct"] for e in self.events if e.get("dilution_pct") is not None]
        return max(vals) if vals else None

    def line(self) -> str:
        head = f"{self.company}({self.ticker})"
        bits = []
        if self.event_count:
            bits.append(f"{self.event_count}건")
        if self.total_amount:
            bits.append(f"합계 {self.total_amount/1e8:,.0f}억")
        d = self.max_dilution
        if d is not None:
            bits.append(f"최대 희석 {d}%")
        if bits:
            head += "  " + " · ".join(bits)
        out = [head]
        for e in self.events[:3]:
            v = [e["file_date"], e["event_kind"]]
            if e.get("round_no"):
                v.append(f"제{int(e['round_no'])}회차")
            if e.get("amount"):
                v.append(f"{e['amount']/1e8:,.0f}억")
            if e.get("dilution_pct") is not None:
                v.append(f"희석 {e['dilution_pct']}%")
            if e.get("has_refix") == 1:
                v.append("리픽싱")
            out.append("      " + " · ".join(str(x) for x in v))
            out.append(f"      https://dart.fss.or.kr/dsaf001/main.do?rcpNo={e['rcept_no']}")
        return "\n".join(out)


@dataclass
class ScreenResult:
    theme: str
    event_label: str
    pool_size: int = 0              # 테마 매칭 회사 수
    hits: list[ScreenHit] = field(default_factory=list)
    period: tuple[str, str] = ("", "")
    note: str = ""

    @property
    def signals(self) -> list[str]:
        out = [f"'{self.theme}' 관련 {self.pool_size}개사 중 "
               f"{self.event_label} 이력 **{len(self.hits)}개사**"]
        if self.hits:
            total = sum(h.total_amount for h in self.hits)
            if total:
                out.append(f"발행금액 합계 {total/1e8:,.0f}억원")
            dils = [h.max_dilution for h in self.hits if h.max_dilution is not None]
            if dils:
                out.append(f"희석률 최대 {max(dils)}% · 중앙값 "
                           f"{sorted(dils)[len(dils)//2]}%")
            refix = sum(1 for h in self.hits
                        if any(e.get("has_refix") == 1 for e in h.events))
            if refix:
                out.append(f"리픽싱 조항 보유 {refix}개사")
        return out

    def render(self, limit: int = 12) -> str:
        lines = [f"[테마 스크리닝] '{self.theme}' × {self.event_label}"]
        if self.period[0]:
            lines.append(f"  공시 기간 {self.period[0]} ~ {self.period[1]}")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        lines.append("")
        if not self.hits:
            lines.append(f"  '{self.theme}' 관련 {self.pool_size}개사 중 "
                         f"{self.event_label} 이력이 있는 곳이 없습니다.")
        for h in self.hits[:limit]:
            lines.append("  " + h.line())
        if len(self.hits) > limit:
            lines.append(f"  … 외 {len(self.hits) - limit}개사")
        lines.append("")
        lines.append("※ 테마는 사업보고서 「사업의 내용」 키워드 검색 결과입니다. "
                     "표현이 다르면 누락될 수 있어 **전수가 아닙니다**. "
                     "사업 인덱스는 최신 사업보고서 1건, 공시 인덱스는 별도 기간 기준이라 "
                     "시점이 어긋날 수 있습니다.")
        return "\n".join(lines)


# 질의 표현 → (API, 라벨)
EVENT_TARGETS = {
    "전환사채": ("cvbdIsDecsn", "전환사채 발행"),
    "CB": ("cvbdIsDecsn", "전환사채 발행"),
    "신주인수권부사채": ("bdwtIsDecsn", "BW 발행"),
    "BW": ("bdwtIsDecsn", "BW 발행"),
    "유상증자": ("piicDecsn", "유상증자"),
    "무상증자": ("fricDecsn", "무상증자"),
    "자기주식": ("tsstkAqDecsn", "자기주식 취득"),
    "자사주": ("tsstkAqDecsn", "자기주식 취득"),
    "합병": ("cmpMgDecsn", "합병"),
    "분할": ("cmpDvDecsn", "분할"),
}


def detect_event_target(query: str) -> tuple[str, str] | None:
    q = str(query or "")
    for key in sorted(EVENT_TARGETS, key=len, reverse=True):
        if key in q:
            return EVENT_TARGETS[key]
    return None


# --------------------------------------------------------------------- 테마 × 리스크

# 공시 인덱스가 아니라 **모듈 조회**로 답해야 하는 교차. 정기보고서·수시공시 기반이라
# 종목마다 API 를 불러야 하므로 테마 풀을 좁게 잡는다(지연 예산).
RISK_SCREENS = {
    "감사의견": ("audit", ("감사의견", "비적정", "의견거절", "한정의견", "계속기업")),
    "리스크": ("distress", ("소송", "회생", "부도", "영업정지", "파산", "리스크")),
    "부채만기": ("debt", ("만기", "미상환", "상환", "차환")),
    "M&A": ("mna", ("인수", "양수도", "M&A", "지분 인수", "타법인 양수", "타법인 주식")),
}
RISK_POOL = 25          # 모듈 조회는 종목당 API 호출이라 풀을 좁힌다


def detect_risk_screen(query: str) -> str | None:
    q = str(query or "")
    for kind, (_, markers) in RISK_SCREENS.items():
        if any(m in q for m in markers):
            return kind
    return None


@dataclass
class RiskScreenHit:
    ticker: str
    company: str
    signals: list[str] = field(default_factory=list)
    detail: str = ""
    rcept_nos: list[str] = field(default_factory=list)   # 근거 공시 — "모든 사실에 출처"

    def line(self) -> str:
        out = [f"{self.company}({self.ticker})"]
        for s in self.signals[:3]:
            out.append(f"      ▶ {s}")
        return "\n".join(out)


@dataclass
class RiskScreenResult:
    theme: str
    kind: str
    pool_size: int = 0
    checked: int = 0
    hits: list[RiskScreenHit] = field(default_factory=list)
    note: str = ""

    def render(self, limit: int = 12) -> str:
        lines = [f"[테마 리스크 스크리닝] '{self.theme}' × {self.kind}",
                 f"  ▶ '{self.theme}' 관련 {self.pool_size}개사 중 "
                 f"{self.checked}개사 확인 → **{len(self.hits)}개사에서 신호**"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        lines.append("")
        if not self.hits:
            lines.append(f"  확인한 {self.checked}개사에서 해당 신호가 없습니다.")
        for h in self.hits[:limit]:
            lines.append("  " + h.line())
        lines.append("")
        lines.append(f"※ 테마 후보 {self.pool_size}개사 중 상위 {self.checked}개사만 "
                     f"확인했습니다(종목마다 조회가 필요해 범위를 제한합니다). "
                     f"**전수가 아닙니다.**")
        return "\n".join(lines)


def screen_risk(theme: str, kind: str, *, pool: int = RISK_POOL,
                client=None) -> RiskScreenResult:
    """테마 후보를 뽑고 각 회사의 리스크 지표를 확인한다.

    ⚠️ 공시 인덱스 교차(`screen`)와 달리 **종목마다 API 를 호출**한다.
    전수 확인은 지연 예산을 넘기므로 상위 N개만 보고 **그 사실을 답변에 명시**한다.
    """
    from dart_client import DartClient

    client = client or DartClient()
    biz_conn = business_index.connect()
    hits_biz = business_index.search(theme, limit=max(pool * 2, 40), conn=biz_conn)
    by_ticker = {h.ticker: h for h in hits_biz if h.ticker}

    res = RiskScreenResult(theme=theme, kind=kind, pool_size=len(by_ticker))
    if not by_ticker:
        res.note = f"'{theme}' 로 사업 개요에서 회사를 찾지 못했습니다."
        return res

    module_name = RISK_SCREENS[kind][0]
    targets = list(by_ticker.items())[:pool]

    for ticker, biz in targets:
        res.checked += 1
        try:
            if module_name == "audit":
                import audit_opinion
                p = audit_opinion.build(ticker, client=client, company=biz.company)
                cur = p.current
                sig = [s for s in p.signals if s.startswith("★")]
                if cur and cur.adverse:
                    sig.insert(0, f"당기 감사의견 '{cur.opinion}'")
            elif module_name == "distress":
                import distress
                p = distress.build(ticker, client=client, company=biz.company)
                sig = [f"{e.date} {e.kind}" for e in p.events if e.severity >= 2
                       or e.critical_suit]
            elif module_name == "mna":
                import mna
                p = mna.build(ticker, client=client, company=biz.company)
                # 총자산 대비 중대 거래를 우선, 없으면 일반 양수도도 신호로 본다.
                sig = [f"{e.date} {e.kind} {e.fields.get('target','')[:20]}"
                       + (f" (총자산 {e.asset_ratio:.0f}%)" if e.material else "")
                       for e in p.events if e.material] or \
                      [f"{e.date} {e.kind} {e.fields.get('target','')[:20]}"
                       for e in p.events[:2]]
            else:  # debt
                import debt_maturity
                p = debt_maturity.build(ticker, client=client, company=biz.company)
                sig = [s for s in p.signals if s.startswith("★")]
        except Exception:
            continue

        if sig:
            # 근거 공시 — 모듈마다 rcept_nos 프로퍼티 또는 events[].rcept_no 를 갖는다.
            rns = list(getattr(p, "rcept_nos", []) or [])
            if not rns:
                rns = [getattr(e, "rcept_no", "") for e in getattr(p, "events", [])]
            rns = [r for r in rns if r][:5]
            res.hits.append(RiskScreenHit(ticker=ticker, company=biz.company,
                                          signals=sig, rcept_nos=rns))
    return res


def screen(theme: str, *, api: str = "cvbdIsDecsn", event_label: str = "전환사채 발행",
           require_refix: bool = False, begin: str | None = None,
           end: str | None = None, pool: int = THEME_POOL) -> ScreenResult:
    """테마 후보를 뽑고, 그중 해당 공시 이력이 있는 회사만 남긴다."""
    biz_conn = business_index.connect()
    idx_conn = index_store.connect()

    hits_biz = business_index.search(theme, limit=pool, conn=biz_conn)
    by_ticker = {h.ticker: h for h in hits_biz if h.ticker}

    cov = idx_conn.execute(
        "SELECT MIN(day) a, MAX(day) b FROM ingest_log").fetchone()
    res = ScreenResult(theme=theme, event_label=event_label,
                       pool_size=len(by_ticker),
                       period=(begin or (cov["a"] or ""), end or (cov["b"] or "")))
    if not by_ticker:
        res.note = f"'{theme}' 로 사업 개요에서 회사를 찾지 못했습니다."
        return res

    tickers = list(by_ticker)
    sql = ("SELECT rcept_no, ticker, company, event_kind, file_date, amount, "
           "dilution_pct, round_no, has_refix FROM events "
           f"WHERE api=? AND ticker IN ({','.join('?' * len(tickers))})")
    args: list = [api, *tickers]
    if begin:
        sql += " AND file_date>=?"; args.append(begin)
    if end:
        sql += " AND file_date<=?"; args.append(end)
    if require_refix:
        sql += " AND has_refix=1"
    sql += " ORDER BY file_date DESC"

    grouped: dict[str, list[dict]] = {}
    for row in idx_conn.execute(sql, args):
        grouped.setdefault(row["ticker"], []).append(dict(row))

    for ticker, events in grouped.items():
        b = by_ticker[ticker]
        res.hits.append(ScreenHit(
            ticker=ticker, company=b.company, theme_score=b.score,
            theme_terms=b.matched_terms, theme_rcept=b.rcept_no, events=events))

    # 이벤트 규모 순 — 스크리닝은 "누가 크게 했나" 가 먼저다.
    res.hits.sort(key=lambda h: -h.total_amount)
    return res


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("theme", nargs="?", default="D램")
    ap.add_argument("--event", default="전환사채")
    ap.add_argument("--refix", action="store_true")
    args = ap.parse_args()

    target = EVENT_TARGETS.get(args.event, ("cvbdIsDecsn", "전환사채 발행"))
    print(screen(args.theme, api=target[0], event_label=target[1],
                 require_refix=args.refix).render())
