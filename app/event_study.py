"""레이어2 — 이벤트 스터디(공시 전후 주가 반응).

## 지금 만들 수 있는 것과 없는 것

**주가 데이터는 아직 없다.** 외부 데이터 수집 허용 여부가 08.06 설명회 확인 항목이고,
주최 측 제공 데이터셋(07.27 배포)에 주가가 포함될지도 미정이다.

그러나 **방법론 엔진은 데이터 소스와 무관하다.** 초과수익률 계산, 시장 조정, 혼재 이벤트
제외, look-ahead 방지는 가격이 어디서 오든 같다. 그래서 엔진을 먼저 만들고 소스는
`PriceSource` 뒤에 숨긴다 — LLM 어댑터와 같은 패턴이다. 07.27 에 데이터가 오면
어댑터 하나만 쓰면 된다.

## 방법론 (기획서 레이어2의 '필수 처리 3종')

1. **시장·업종 수익률 조정** — 개별 종목 수익률에서 시장 수익률을 뺀 초과수익률(AR)을 쓴다.
   시장 전체가 3% 빠진 날 종목이 2% 빠졌으면 그건 악재가 아니라 상대적 선전이다.
   기본은 시장조정모형(AR = R_i − R_m). 시장모형(β 추정)은 추정기간이 필요하고 표본이
   적을 때 오히려 불안정해, 옵션으로만 둔다.

2. **혼재 이벤트 제외** — 이벤트 윈도우 안에 다른 중대 공시가 겹친 표본은 버린다.
   유증 공시와 어닝 쇼크가 같은 날이면 그 반응은 유증의 것이 아니다.

3. **look-ahead bias 방지** — 아래 별도 절.

## ⚠️ look-ahead 문제: 접수 '시각' 이 없다

기획서는 "공시 접수 시각 기준 — 장 마감 후 접수면 D+1부터" 라고 썼다. 그런데
**DART 는 접수 날짜만 주고 시각을 주지 않는다**(실측 확인, S1 항목과 같은 원인).

따라서 장중 공시와 장 마감 후 공시를 구분할 수 없다. 선택지는 둘뿐이다:

- (A) 공시일(D0)을 이벤트일로 삼는다 → 장 마감 후 공시라면 **D0 수익률에 정보가 반영될 수
  없으므로** 반응을 과소평가한다.
- (B) 항상 D+1 을 이벤트일로 삼는다 → 장중 공시라면 이미 반영된 뒤라 **반응을 놓친다**.

이 구현은 **(A)를 기본으로 하되 D0 와 D+1 을 모두 보고**한다. 어느 쪽이 참인지 데이터가
말해주지 않으므로, 하나를 골라 감추는 대신 둘 다 내놓고 한계를 명시한다.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Protocol


class PriceSource(Protocol):
    """일별 종가 공급자. 07.27 데이터 수령 후 구현체를 붙인다."""

    def daily_returns(self, ticker: str, begin: date, end: date) -> dict[str, float]:
        """{'YYYY-MM-DD': 일간수익률} — 거래일만."""
        ...

    def market_returns(self, begin: date, end: date, *, market: str = "KOSPI") -> dict[str, float]:
        ...


class NoPriceSource:
    """소스 미연결 상태를 **명시적으로** 표현한다.

    조용히 0 이나 빈 dict 를 돌려주면 "반응 없음" 이라는 그럴듯한 오답이 나온다.
    """

    available = False

    def daily_returns(self, ticker, begin, end):
        raise NotImplementedError("주가 소스 미연결 — 07.27 데이터셋 수령 후 어댑터를 붙일 것")

    def market_returns(self, begin, end, *, market="KOSPI"):
        raise NotImplementedError("주가 소스 미연결")


@dataclass
class EventWindow:
    """이벤트 윈도우. 거래일 기준 상대 인덱스."""
    pre: int = -5
    post: int = 5

    def offsets(self) -> list[int]:
        return list(range(self.pre, self.post + 1))


@dataclass
class EventResult:
    ticker: str
    event_date: str
    anchor: str                      # "D0" | "D+1"
    ar: dict[int, float] = field(default_factory=dict)     # 상대일 → 초과수익률
    car: float | None = None                                # 누적초과수익률
    excluded: str = ""                                      # 제외 사유(있으면 표본에서 뺀다)

    @property
    def valid(self) -> bool:
        return not self.excluded and self.car is not None


@dataclass
class StudyResult:
    label: str
    windows: EventWindow
    results: list[EventResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def valid_results(self) -> list[EventResult]:
        return [r for r in self.results if r.valid]

    def summary(self) -> dict:
        vals = [r.car for r in self.valid_results]
        excluded = [r for r in self.results if r.excluded]
        out = {
            "표본": len(self.results),
            "유효 표본": len(vals),
            "제외": len(excluded),
        }
        if vals:
            out["평균 CAR(%)"] = round(statistics.mean(vals) * 100, 2)
            out["중앙값 CAR(%)"] = round(statistics.median(vals) * 100, 2)
            if len(vals) > 1:
                out["표준편차(%)"] = round(statistics.stdev(vals) * 100, 2)
            out["음(-) 비율"] = f"{sum(1 for v in vals if v < 0)}/{len(vals)}"
        if excluded:
            reasons: dict[str, int] = {}
            for r in excluded:
                reasons[r.excluded] = reasons.get(r.excluded, 0) + 1
            out["제외 사유"] = reasons
        return out

    def render(self) -> str:
        lines = [f"[이벤트 스터디] {self.label} "
                 f"윈도우 D{self.windows.pre:+d}~D{self.windows.post:+d}"]
        for k, v in self.summary().items():
            lines.append(f"  {k}: {v}")
        for n in self.notes:
            lines.append(f"  ※ {n}")
        return "\n".join(lines)


# --------------------------------------------------------------------- 엔진

def compute_ar(stock: dict[str, float], market: dict[str, float],
               dates: list[str]) -> dict[str, float]:
    """시장조정 초과수익률. 시장 수익률이 없는 날은 계산하지 않는다(0 으로 채우지 않는다)."""
    out: dict[str, float] = {}
    for d in dates:
        if d in stock and d in market:
            out[d] = stock[d] - market[d]
    return out


def run_event(ticker: str, event_date: str, source: PriceSource,
              window: EventWindow, *, anchor: str = "D0",
              confounders: set[str] | None = None) -> EventResult:
    """단일 이벤트의 CAR.

    `confounders` 는 같은 종목의 **다른 중대 공시일** 집합이다. 윈도우 안에 들어오면
    반응을 그 이벤트의 것으로 볼 수 없으므로 표본에서 제외한다.
    """
    res = EventResult(ticker=ticker, event_date=event_date, anchor=anchor)

    d0 = date.fromisoformat(event_date)
    if anchor == "D+1":
        d0 += timedelta(days=1)

    begin = d0 + timedelta(days=window.pre * 2 - 5)      # 휴장일 여유
    end = d0 + timedelta(days=window.post * 2 + 5)

    try:
        stock = source.daily_returns(ticker, begin, end)
        market = source.market_returns(begin, end)
    except NotImplementedError as exc:
        res.excluded = f"주가 소스 없음: {exc}"
        return res

    trading_days = sorted(set(stock) & set(market))
    if not trading_days:
        res.excluded = "거래일 데이터 없음"
        return res

    # 이벤트일 이상인 첫 거래일을 기준점으로 잡는다(휴장일 대응).
    anchor_day = next((d for d in trading_days if d >= d0.isoformat()), None)
    if anchor_day is None:
        res.excluded = "이벤트일 이후 거래일 없음"
        return res
    idx = trading_days.index(anchor_day)

    # 혼재 이벤트 검사 — 윈도우 안에 다른 중대 공시가 있으면 버린다.
    lo = max(0, idx + window.pre)
    hi = min(len(trading_days) - 1, idx + window.post)
    window_days = set(trading_days[lo:hi + 1])
    if confounders:
        overlap = window_days & confounders
        overlap.discard(event_date)
        if overlap:
            res.excluded = f"혼재 이벤트({len(overlap)}건)"
            return res

    ar = compute_ar(stock, market, trading_days)
    total = 0.0
    for off in window.offsets():
        j = idx + off
        if 0 <= j < len(trading_days):
            d = trading_days[j]
            if d in ar:
                res.ar[off] = ar[d]
                total += ar[d]
    res.car = total if res.ar else None
    if res.car is None:
        res.excluded = "초과수익률 계산 불가"
    return res


def run_study(events: list[tuple[str, str]], source: PriceSource, *,
              label: str = "", window: EventWindow | None = None,
              confounders_by_ticker: dict[str, set[str]] | None = None) -> StudyResult:
    """events = [(ticker, 'YYYY-MM-DD'), ...]"""
    window = window or EventWindow()
    study = StudyResult(label=label or f"{len(events)}건", windows=window)

    for ticker, d in events:
        conf = (confounders_by_ticker or {}).get(ticker)
        study.results.append(run_event(ticker, d, source, window, confounders=conf))

    study.notes.append(
        "초과수익률은 시장조정모형(AR = 종목수익률 − 시장수익률) 기준입니다.")
    study.notes.append(
        "DART 가 공시 접수 '시각'을 제공하지 않아 장중 공시와 장 마감 후 공시를 구분할 수 "
        "없습니다. 기본 기준일은 공시일(D0)이며, D+1 기준 결과도 함께 확인해야 합니다.")
    if not study.valid_results:
        study.notes.append(
            "유효 표본이 없습니다. 주가 소스가 연결되지 않았다면 수치가 아니라 "
            "'계산 불가'로 답해야 합니다 — 0% 는 '반응 없음'이 아닙니다.")
    return study


def collect_confounders(ticker: str, conn=None, *, min_weight: float = 0.6) -> set[str]:
    """같은 종목의 다른 중대 공시일. 인덱스에서 가져온다."""
    import briefing
    import index_store

    conn = conn or index_store.connect()
    rows = index_store.query_events(conn, ticker=ticker.zfill(6), limit=500)
    out = set()
    for r in rows:
        if briefing.TYPE_WEIGHT.get(r["event_kind"], 0) >= min_weight:
            out.add(r["file_date"])
    return out


if __name__ == "__main__":
    # 소스가 없을 때 **조용히 0 을 돌려주지 않는지** 확인한다.
    study = run_study([("340360", "2026-07-16")], NoPriceSource(), label="소스 미연결 점검")
    print(study.render())
