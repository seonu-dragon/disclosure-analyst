"""다종목 비교 그리드 — "A·B·C 비교해줘". AlphaSense/Hebbia 의 그리드, 2025 대상작(비교
멀티에이전트)의 우리 버전. 여러 회사를 **같은 축으로 나란히** 놓는다.

지표는 값싼 것 위주다: 현재가·등락(스냅샷) · 최근 자본조달 평균 CAR(사전계산 인덱스) ·
누적 희석·자본조달 횟수(인덱스) · 감사의견(회사당 1콜). 라이브 무거운 모듈은 피해 지연을 잡는다.
"""

from __future__ import annotations

CAP_KINDS = {"전환사채", "유상증자", "신주인수권부사채", "교환사채"}

COLUMNS = ["현재가", "등락", "시장", "자본조달", "누적희석", "평균CAR", "감사의견"]


def _row(ticker: str, name: str, client, conn) -> dict:
    import audit_opinion
    import car_index
    import index_store
    import prices

    snap = prices.snapshot(ticker) or {}
    cars = [c["car_d0"] for c in car_index.get(conn, ticker) if c.get("car_d0") is not None]
    mean_car = round(sum(cars) / len(cars), 2) if cars else None
    evs = index_store.query_events(conn, ticker=ticker.zfill(6), limit=80)
    caps = [r for r in evs if r["event_kind"] in CAP_KINDS]
    cum_dil = sum(r["values"].get("dilutionPct") or 0 for r in caps)

    opinion = None
    try:
        ap = audit_opinion.build(ticker, client=client, company=name)
        opinion = ap.current.opinion if ap.current else None
    except Exception:
        pass

    return {
        "name": name, "ticker": ticker.zfill(6),
        "market": snap.get("market", ""),
        "last": snap.get("last"), "changePct": snap.get("changePct"),
        "capRaises": len(caps),
        "cumDilution": round(cum_dil, 1) if cum_dil else 0,
        "meanCar": mean_car,
        "opinion": opinion,
    }


def build(companies: list[tuple[str, str]], client=None) -> dict:
    """companies=[(ticker,name),...] → 비교 그리드 dict."""
    import index_store
    conn = index_store.connect()
    rows = [_row(tk, nm, client, conn) for tk, nm in companies]
    return {"type": "compare", "columns": COLUMNS, "rows": rows,
            "text": render_text(rows)}


def render_text(rows: list[dict]) -> str:
    parts = [f"종목 비교 ({len(rows)}개)"]
    for r in rows:
        chg = "" if r["changePct"] is None else f" {r['changePct']:+.2f}%"
        car = "-" if r["meanCar"] is None else f"{r['meanCar']:+.2f}%"
        op = r["opinion"] or "-"
        parts.append(
            f"  {r['name']}({r['ticker']}) · {r['market']} · "
            f"{('%s원'%format(int(r['last']),',')) if r['last'] else '가격 없음'}{chg} · "
            f"자본조달 {r['capRaises']}회 · 누적희석 {r['cumDilution']}% · "
            f"공시후 평균CAR {car} · 감사의견 {op}")
    parts.append("  ※ 값싼 지표 위주의 나란히 보기입니다. 각 항목은 공시·시세 기반 사실입니다.")
    return "\n".join(parts)


if __name__ == "__main__":
    import json
    out = build([("005930", "삼성전자"), ("000660", "SK하이닉스"), ("001470", "삼부토건")])
    print(out["text"])
