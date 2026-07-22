"""이벤트 스터디 엔진 검증 — **합성 데이터로 계산 자체를 증명한다.**

주가 데이터가 없어도 방법론이 맞는지는 지금 확인할 수 있다. 오히려 합성 데이터가 나은
면도 있다 — 정답을 알고 있으니 계산 오류가 바로 드러난다.

여기서 지키는 것:
1. 시장 조정이 실제로 일어나는가 (시장이 빠진 날의 하락을 악재로 오판하지 않는가)
2. 혼재 이벤트가 표본에서 빠지는가
3. 윈도우가 정확한 거래일 수만큼 잡히는가
4. **소스가 없을 때 0 이 아니라 '계산 불가' 가 나오는가**

    py -X utf8 eval/test_event_study.py
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import event_study as es  # noqa: E402


class FakeSource:
    """합성 가격. 거래일은 평일만, 수익률은 지정한 값."""

    def __init__(self, stock: dict[str, float], market: dict[str, float]):
        self.stock, self.market = stock, market

    def daily_returns(self, ticker, begin, end):
        return {d: v for d, v in self.stock.items()
                if begin.isoformat() <= d <= end.isoformat()}

    def market_returns(self, begin, end, *, market="KOSPI"):
        return {d: v for d, v in self.market.items()
                if begin.isoformat() <= d <= end.isoformat()}


def business_days(center: str, span: int = 15) -> list[str]:
    c = date.fromisoformat(center)
    out = []
    d = c - timedelta(days=span)
    while d <= c + timedelta(days=span):
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def main() -> int:
    failures = 0
    EVENT = "2026-07-15"          # 수요일
    days = business_days(EVENT)

    # --- 1) 시장 조정: 종목 -3%, 시장 -3% → 초과수익률 0 (악재 아님)
    stock = {d: -0.03 for d in days}
    market = {d: -0.03 for d in days}
    r = es.run_event("TEST", EVENT, FakeSource(stock, market), es.EventWindow(-1, 1))
    if r.car is None or abs(r.car) > 1e-9:
        print(f"[FAIL] 시장조정: CAR={r.car} (기대 0)")
        failures += 1
    else:
        print("[PASS] 시장조정 — 시장과 같이 빠진 날을 악재로 잡지 않음")

    # --- 2) 진짜 악재: 이벤트일에만 종목 -10%, 시장 0
    stock = {d: 0.0 for d in days}
    stock[EVENT] = -0.10
    market = {d: 0.0 for d in days}
    r = es.run_event("TEST", EVENT, FakeSource(stock, market), es.EventWindow(-1, 1))
    if r.car is None or abs(r.car - (-0.10)) > 1e-9:
        print(f"[FAIL] 악재 탐지: CAR={r.car} (기대 -0.10)")
        failures += 1
    else:
        print("[PASS] 악재 탐지 — CAR -10.00%")

    # --- 3) 윈도우 크기: D-2~D+2 = 5거래일
    stock = {d: 0.01 for d in days}
    market = {d: 0.0 for d in days}
    r = es.run_event("TEST", EVENT, FakeSource(stock, market), es.EventWindow(-2, 2))
    if len(r.ar) != 5 or abs(r.car - 0.05) > 1e-9:
        print(f"[FAIL] 윈도우: 관측 {len(r.ar)}일 CAR={r.car} (기대 5일, 0.05)")
        failures += 1
    else:
        print("[PASS] 윈도우 — 5거래일 정확히 집계")

    # --- 4) 혼재 이벤트 제외
    r = es.run_event("TEST", EVENT, FakeSource(stock, market), es.EventWindow(-2, 2),
                     confounders={days[days.index(EVENT) + 1]})
    if not r.excluded:
        print("[FAIL] 혼재 이벤트: 제외되지 않음")
        failures += 1
    else:
        print(f"[PASS] 혼재 이벤트 제외 — 사유 '{r.excluded}'")

    # --- 5) 소스 없음 → 0 이 아니라 '계산 불가'
    r = es.run_event("TEST", EVENT, es.NoPriceSource(), es.EventWindow(-1, 1))
    if r.car is not None or not r.excluded:
        print(f"[FAIL] 소스 없음: car={r.car} excluded={r.excluded!r} — 0 을 돌려주면 안 됨")
        failures += 1
    else:
        print("[PASS] 소스 없음 — '반응 0%' 가 아니라 계산 불가로 처리")

    # --- 6) 집계: 유효 표본만 평균에 들어가는가
    study = es.run_study([("A", EVENT), ("B", EVENT)],
                         FakeSource({**{d: 0.0 for d in days}, EVENT: -0.10},
                                    {d: 0.0 for d in days}),
                         window=es.EventWindow(-1, 1),
                         confounders_by_ticker={"B": {days[days.index(EVENT) + 1]}})
    s = study.summary()
    if s.get("유효 표본") != 1 or s.get("제외") != 1:
        print(f"[FAIL] 집계: {s}")
        failures += 1
    else:
        print(f"[PASS] 집계 — 유효 1 / 제외 1, 평균 CAR {s.get('평균 CAR(%)')}%")

    print(f"\n{6 - failures}/6 통과")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
