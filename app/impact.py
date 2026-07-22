"""기능 ② 이벤트 임팩트 리포트 — **주가 없이 가능한 부분**.

기획서 ②는 네 조각이다: ⑴ 조건 정형 요약 ⑵ 유사 사례 N건의 주가 반응 분포
⑶ 조건별 분해 ⑷ 해당 기업 과거 동일 이벤트 이력.

⑵⑶은 **주가 데이터**가 있어야 한다(레이어2 미구현·외부 수집 허용 미확정). 그러나
⑵의 절반 — "무엇과 비교할 것인가", 즉 **유사 조건의 사례 집합** — 과 ⑷ 과거 이력은
주가 없이 인덱스만으로 만들 수 있다. 애널리스트가 임팩트를 가늠할 때 **가장 먼저 하는
일이 비교군 구성**이고, 그 노동을 여기서 없앤다.

주가 반응 열은 비워 두고 "계산 불가" 를 명시한다(render 가 이미 고지). 여기서 채우는 것은
**비교 대상**이지 반응이 아니다 — 못 하는 것을 하는 척하지 않는다.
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

    # ⑷ 이 회사 과거 동일 이벤트 이력 (시드 이벤트 제외).
    seed_rc = str(prim.get("raw", {}).get("rcept_no", ""))
    own = [r for r in rows if r["ticker"] == ticker and r["rcept_no"] != seed_rc]
    own.sort(key=lambda r: r["file_date"], reverse=True)
    if own:
        lines.append(f"[이 회사의 과거 {kind} 이력 {len(own)}건]")
        for r in own[:5]:
            d = r["dilution_pct"]
            lines.append(f"  {r['file_date']} {kind}"
                         + (f" · 희석 {d}%" if d is not None else "")
                         + (f" · {r['amount']/1e8:,.0f}억원" if r.get("amount") else ""))

    # ⑵(절반) 유사 조건 사례 — 같은 유형 + 희석률 근접, 다른 회사.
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
            lines.append(f"  → 비교군 {len(cand)}개사. **주가 반응(초과수익률)은 주가 소스 "
                         f"연결 후 이 비교군에 대해 산출됩니다**(현재 계산 불가).")

    return "\n".join(lines)


if __name__ == "__main__":
    import entities
    import retrieval
    import router
    from dart_client import DartClient

    idx = entities.EntityIndex()
    r = router.route("삼부토건 유상증자 영향 분석해줘", idx)
    ev = retrieval.fetch(r, DartClient())
    print(comparable_block(ev.events))
