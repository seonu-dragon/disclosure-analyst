"""기능 ② 이벤트 임팩트 리포트 — 비교군 구성 + 사전계산 CAR.

기획서 ②는 네 조각이다: ⑴ 조건 정형 요약 ⑵ 유사 사례 N건의 주가 반응 분포
⑶ 조건별 분해 ⑷ 해당 기업 과거 동일 이벤트 이력.

⑵⑷ 는 인덱스로 만들고, 주가 반응은 `car_index`(레이어2 사전계산, 시장조정 초과수익률)를
읽어 얹는다 — overview 경로와 **같은 소스**를 쓰므로 경로에 따라 답이 갈리지 않는다.
CAR 이 없는 이벤트(신규 상장·주가 소스 결측 등)는 값을 지어내지 않고 "계산 불가" 를
명시한다. 0% 는 '반응 없음' 이지 '계산 못 함' 이 아니다.
"""

from __future__ import annotations

import index_store

# 유사 사례 = 같은 유형 + 희석률이 이 밴드 안. 규모(주주 충격)가 비슷한 건을 모은다.
DILUTION_BAND = 5.0        # ±5%p
MAX_COMPARABLES = 8


def _primary_event(events: list[dict]) -> dict | None:
    """임팩트 대상 이벤트. api 가 있고(정형화됨) 희석률이 있는 첫 건을 고른다."""
    for e in events:
        if e.get("api") and e.get("values", {}).get("dilutionPct") is not None:
            return e
    return next((e for e in events if e.get("api")), None)


def comparable_block(events: list[dict], *, ticker: str = "", conn=None) -> str:
    """유사 사례 비교군 + 회사 과거 동일 이벤트 이력 텍스트. 없으면 빈 문자열.

    `ticker` 는 라우터가 해소한 6자리 코드. 이벤트 raw 는 corp_code 만 갖고 stock_code
    가 없어(실측), 회사 과거 이력을 맞추려면 해소된 ticker 를 넘겨받아야 한다.
    """
    prim = _primary_event(events)
    if not prim:
        return ""
    api = prim["api"]
    kind = prim.get("eventKind", "")
    ticker = (ticker or str(prim.get("raw", {}).get("stock_code") or "")).zfill(6)
    target = prim.get("values", {}).get("dilutionPct")

    conn = conn or index_store.connect()
    try:
        rows = index_store.query_events(conn, api=api, limit=1000)
    except Exception:
        return ""
    if not rows:
        return ""

    lines: list[str] = []

    # ⑷ 이 회사 과거 동일 이벤트 이력 (시드 이벤트 제외). 사전계산 CAR 이 있으면 얹는다.
    seed_rc = str(prim.get("raw", {}).get("rcept_no", ""))
    own = [r for r in rows if r["ticker"] == ticker and r["rcept_no"] != seed_rc]
    own.sort(key=lambda r: r["file_date"], reverse=True)
    cars = _car_map(conn, [r["rcept_no"] for r in own[:5]])
    if own:
        lines.append(f"[이 회사의 과거 {kind} 이력 {len(own)}건]")
        for r in own[:5]:
            d = r["dilution_pct"]
            car = cars.get(r["rcept_no"])
            lines.append(f"  {r['file_date']} {kind}"
                         + (f" · 희석 {d}%" if d is not None else "")
                         + (f" · {r['amount']/1e8:,.0f}억원" if r.get("amount") else "")
                         + (f" · 공시 후 CAR {car:+.1f}%" if car is not None else ""))

    # ⑵ 유사 조건 사례 — 같은 유형 + 희석률 근접, 다른 회사. 비교군 전체의
    # 공시 후 CAR 분포(시장조정 초과수익률, 사전계산)를 함께 낸다.
    if target is not None:
        cand = [r for r in rows if r["ticker"] != ticker
                and r["dilution_pct"] is not None
                and abs(r["dilution_pct"] - target) <= DILUTION_BAND]
        cand.sort(key=lambda r: abs(r["dilution_pct"] - target))
        if cand:
            lines.append("")
            lines.append(f"[유사 조건 비교군 — {kind}, 희석 {target}% ±{DILUTION_BAND:.0f}%p]")
            for r in cand[:MAX_COMPARABLES]:
                lines.append(f"  {r['company']}({r['ticker']}) "
                             f"희석 {r['dilution_pct']}% · {r['file_date']}")
            dist = {}
            try:
                import car_index
                dist = car_index.distribution_rcepts(
                    conn, [r["rcept_no"] for r in cand])
            except Exception:
                dist = {}
            if dist:
                lines.append(
                    f"  → 비교군 {len(cand)}개사 중 {dist['n']}건의 공시 후 주가 반응"
                    f"(시장조정 초과수익률 CAR, D0 기준): 평균 {dist['mean']:+.1f}% · "
                    f"중앙값 {dist['median']:+.1f}% · 하락 {dist['neg']}/{dist['n']}건")
            else:
                lines.append(f"  → 비교군 {len(cand)}개사. 주가 반응(초과수익률)은 이 "
                             f"비교군에 대해 현재 계산 불가(주가 데이터 결측)입니다.")

    return "\n".join(lines)


def _car_map(conn, rcepts) -> dict:
    """접수번호 → 사전계산 CAR(D0). 없으면 빈 dict — 값을 만들지 않는다."""
    rcepts = [r for r in rcepts if r]
    if not rcepts:
        return {}
    try:
        q = ("SELECT rcept_no, car_d0 FROM event_car "
             "WHERE status='ok' AND rcept_no IN (%s)" % ",".join("?" * len(rcepts)))
        return {r["rcept_no"]: r["car_d0"] for r in conn.execute(q, rcepts)
                if r["car_d0"] is not None}
    except Exception:
        return {}


if __name__ == "__main__":
    import entities
    import retrieval
    import router
    from dart_client import DartClient

    idx = entities.EntityIndex()
    r = router.route("삼부토건 유상증자 영향 분석해줘", idx)
    ev = retrieval.fetch(r, DartClient())
    print(comparable_block(ev.events))
