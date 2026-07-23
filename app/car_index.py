"""레이어2 CAR 사전계산 인덱스 — 이벤트 반응(공시 전후 초과수익률)을 미리 계산해 둔다.

## 왜

`overview` 가 회사의 과거 CB·유증 이벤트마다 주가를 라이브로 받아 CAR 을 계산하면 이벤트
많은 회사는 첫 로드가 10초씩 걸린다(다보링크 6건 → 12+회 조회). 크로스섹션 인덱스와 똑같은
논리로, **미리 계산해 `event_car` 에 쌓고 질의 때는 읽기만** 한다. 부수 효과로 시장 벤치마크가
8건 표본이 아니라 **시장 전체 평균을 SQL 집계로 즉답**한다.

## 설계

- **캐시 우선, 없으면 즉석 계산·저장(write-through).** 사전계산을 안 돌렸어도 overview 는
  동작한다 — 처음 본 이벤트만 라이브로 채우고 그 결과를 DB 에 남긴다. 두 번째부턴 즉답.
- **증분.** 이미 계산된 접수번호는 건너뛴다(`--force` 로 재계산).
- 상태를 구분한다: `ok` / `no_price`(주가 소스 없음) / 그 외 제외 사유. 0% 를 '반응 없음' 으로
  내보내지 않기 위해, 계산 못 한 것은 CAR 을 비운다.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import event_study as es
import index_store
import prices

CAR_KINDS = ("전환사채", "유상증자", "신주인수권부사채", "교환사채")
WINDOW = es.EventWindow(-5, 5)


# --------------------------------------------------------------------- 읽기

def get(conn, ticker: str) -> list[dict]:
    """종목의 사전계산 CAR(ok) 최신순. overview 가 읽는다."""
    rows = conn.execute(
        "SELECT * FROM event_car WHERE ticker=? AND status='ok' ORDER BY event_date DESC",
        (ticker.zfill(6),)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["window"] = json.loads(d.pop("ar_json")) if d.get("ar_json") else []
        out.append(d)
    return out


def benchmark(conn, api: str, corp_cls: str | None = None) -> dict:
    """같은 유형(·시장)의 **시장 전체** 평균 CAR. 표본이 아니라 인덱스 전수 집계."""
    if not api:
        return {}
    sql = "SELECT AVG(car_d0) m, COUNT(*) n FROM event_car WHERE api=? AND status='ok'"
    args: list = [api]
    if corp_cls:
        sql += " AND corp_cls=?"
        args.append(corp_cls)
    row = conn.execute(sql, args).fetchone()
    if not row or not row["n"]:
        return {}
    return {"n": row["n"], "meanCar": round(row["m"], 2)}


def distribution(conn, api: str, corp_cls: str | None = None,
                 begin: str | None = None, end: str | None = None,
                 has_refix: int | None = None) -> dict:
    """유형(·시장·기간)별 공시 후 CAR 분포. 크로스섹션 "평균 주가 반응" 질의의 실체 —
    이벤트 스터디를 라이브로 안 돌리고 인덱스 전수를 SQL 로 집계한다."""
    import statistics
    if not api:
        return {}
    sql = ("SELECT c.car_d0 FROM event_car c "
           "JOIN events e ON e.rcept_no=c.rcept_no "
           "WHERE c.api=? AND c.status='ok'")
    args: list = [api]
    if corp_cls:
        sql += " AND c.corp_cls=?"; args.append(corp_cls)
    if begin:
        sql += " AND c.event_date>=?"; args.append(begin)
    if end:
        sql += " AND c.event_date<=?"; args.append(end)
    if has_refix is not None:
        sql += " AND e.has_refix=?"; args.append(has_refix)
    vals = sorted(r["car_d0"] for r in conn.execute(sql, args))
    if not vals:
        return {}
    mean = statistics.mean(vals)
    # 평균 CAR 이 0 과 통계적으로 구분되는가(단일표본 t). |t|>1.96 ≈ p<0.05.
    sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
    t = (mean / (sd / (len(vals) ** 0.5))) if sd else 0.0
    return {
        "n": len(vals),
        "mean": round(mean, 2),
        "median": round(statistics.median(vals), 2),
        "neg": sum(1 for v in vals if v < 0),
        "p25": round(vals[len(vals) // 4], 2),
        "p75": round(vals[len(vals) * 3 // 4], 2),
        "t": round(t, 2), "sig": abs(t) > 1.96,
    }


def distribution_rcepts(conn, rcepts) -> dict:
    """지정한 접수번호 집합의 CAR 분포 — 테마 스크리닝 결과 위에 '이들 공시 후 주가 반응'을 얹는다."""
    import statistics
    rcepts = list(dict.fromkeys(r for r in rcepts if r))
    if not rcepts:
        return {}
    q = ("SELECT car_d0 FROM event_car WHERE status='ok' AND rcept_no IN (%s)"
         % ",".join("?" * len(rcepts)))
    vals = sorted(r["car_d0"] for r in conn.execute(q, rcepts))
    if not vals:
        return {}
    return {"n": len(vals), "mean": round(statistics.mean(vals), 2),
            "median": round(statistics.median(vals), 2),
            "neg": sum(1 for v in vals if v < 0)}


def coverage(conn=None) -> dict:
    conn = conn or index_store.connect()
    by = {r["status"]: r["c"] for r in conn.execute(
        "SELECT status, COUNT(*) c FROM event_car GROUP BY status")}
    total_events = conn.execute(
        "SELECT COUNT(*) c FROM events WHERE event_kind IN (%s)"
        % ",".join("?" * len(CAR_KINDS)), CAR_KINDS).fetchone()["c"]
    return {"대상 이벤트": total_events, "계산 완료": sum(by.values()),
            "상태별": by}


# --------------------------------------------------------------------- 계산

def _status_for(res) -> str:
    if res.car is not None:
        return "ok"
    ex = res.excluded or ""
    if "소스" in ex or "데이터 없음" in ex or "거래일" in ex:
        return "no_price"
    return ex or "no_price"


def _compute_one(conn, r: dict, source) -> str:
    tk, d = r["ticker"], r["file_date"]
    try:
        r0 = es.run_event(tk, d, source, WINDOW, anchor="D0")
        r1 = es.run_event(tk, d, source, WINDOW, anchor="D+1")
    except Exception:
        status, car0, car1, ar = "error", None, None, None
    else:
        status = _status_for(r0)
        car0 = round(r0.car * 100, 2) if r0.car is not None else None
        car1 = round(r1.car * 100, 2) if r1.car is not None else None
        ar = [{"off": o, "ar": round(a * 100, 2)} for o, a in sorted(r0.ar.items())] or None
    conn.execute(
        "INSERT OR REPLACE INTO event_car "
        "(rcept_no,ticker,event_kind,api,corp_cls,event_date,car_d0,car_d1,ar_json,status,computed_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (r["rcept_no"], tk, r["event_kind"], r.get("api"), r.get("corp_cls"), d,
         car0, car1, json.dumps(ar, ensure_ascii=False) if ar else None,
         status, datetime.now().isoformat(timespec="seconds")))
    return status


def car_for_event(conn, r: dict, source=None) -> dict:
    """이벤트 하나의 CAR. **캐시에 있으면 읽고, 없으면 계산·저장 후 반환**(write-through)."""
    row = conn.execute("SELECT car_d0,car_d1,ar_json,status FROM event_car WHERE rcept_no=?",
                       (r["rcept_no"],)).fetchone()
    if row is None:
        _compute_one(conn, r, source or prices.FdrPriceSource())
        conn.commit()
        row = conn.execute("SELECT car_d0,car_d1,ar_json,status FROM event_car WHERE rcept_no=?",
                           (r["rcept_no"],)).fetchone()
    return {"carD0": row["car_d0"], "carD1": row["car_d1"], "status": row["status"],
            "window": json.loads(row["ar_json"]) if row["ar_json"] else []}


def precompute(*, begin: str | None = None, end: str | None = None,
               force: bool = False, limit: int | None = None,
               min_age_days: int = 0, verbose: bool = True) -> dict:
    """인덱스의 CB·유증 이벤트를 전수 CAR 계산. ticker 순으로 돌려 광역캐시를 재사용한다.

    `min_age_days`: 이벤트일이 이만큼 지난 것만 계산한다. 방금 난 공시는 사후 윈도우
    (D+5)가 아직 안 채워졌으므로, 완성될 때까지 기다렸다가 계산해야 부분 CAR 을 확정으로
    굳히지 않는다(일일 파이프라인 훅이 이 값을 쓴다).
    """
    conn = index_store.connect()
    sql = ("SELECT rcept_no,ticker,event_kind,api,corp_cls,file_date FROM events "
           "WHERE event_kind IN (%s)" % ",".join("?" * len(CAR_KINDS)))
    args: list = list(CAR_KINDS)
    if begin:
        sql += " AND file_date>=?"; args.append(begin)
    if end:
        sql += " AND file_date<=?"; args.append(end)
    if min_age_days:
        cutoff = (date.today() - timedelta(days=min_age_days)).isoformat()
        sql += " AND file_date<=?"; args.append(cutoff)
    sql += " ORDER BY ticker, file_date"
    if limit:
        sql += " LIMIT ?"; args.append(limit)
    rows = [dict(r) for r in conn.execute(sql, args)]

    source = prices.FdrPriceSource()
    stats = {"계산": 0, "건너뜀": 0, "ok": 0, "no_price": 0, "기타": 0}
    last_ticker = None
    for i, r in enumerate(rows, 1):
        if not force:
            ex = conn.execute("SELECT 1 FROM event_car WHERE rcept_no=?",
                              (r["rcept_no"],)).fetchone()
            if ex:
                stats["건너뜀"] += 1
                continue
        st = _compute_one(conn, r, source)
        stats["계산"] += 1
        stats["ok" if st == "ok" else ("no_price" if st == "no_price" else "기타")] += 1
        if r["ticker"] != last_ticker:
            conn.commit()                 # 종목 넘어갈 때마다 커밋(중단 안전)
            last_ticker = r["ticker"]
        if verbose and i % 100 == 0:
            print(f"  {i}/{len(rows)}  계산 {stats['계산']} · ok {stats['ok']} · "
                  f"무주가 {stats['no_price']}")
    conn.commit()
    return stats


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, help="오늘 기준 며칠치만")
    ap.add_argument("--begin"); ap.add_argument("--end")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    if args.status:
        for k, v in coverage().items():
            print(f"  {k}: {v}")
        raise SystemExit(0)

    begin = args.begin
    if args.days and not begin:
        begin = (date.today() - timedelta(days=args.days)).isoformat()
    print(f"CAR 사전계산: begin={begin or '전체'} end={args.end or '오늘'} force={args.force}")
    st = precompute(begin=begin, end=args.end, force=args.force, limit=args.limit)
    print(st)
    for k, v in coverage().items():
        print(f"  {k}: {v}")
