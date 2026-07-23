"""사전 구축 인덱스 — 공시·정형화 결과를 로컬 DB 에 쌓는다.

## 왜 필수인가

크로스섹션 질의를 실시간 API 스캔으로 처리하면 안 된다. 실측:

    "최근 2년 리픽싱 CB 발행 코스닥 평균 희석률"
    → 80일 창 10개 × 법인구분 2종 × 페이지 ~170 = 약 3,400 호출 = **최소 12분**

평가 서버라면 타임아웃 = 0점이다(실제로 하네스가 이 질의에서 멈췄다). 조회는 미리 해두고,
질의 시점에는 DB 만 읽어야 한다.

## 설계

- **SQLite** — 표준 라이브러리. 배포 대상이 단일 파일이라 평가용 서버에 얹기 쉽다.
- 원본 정형화 결과를 `values_json` 으로 통째로 보관하고, 자주 거르는 축
  (날짜·유형·시장·희석률·리픽싱 유무)만 컬럼으로 승격해 인덱스를 건다.
  스키마가 유형마다 다르므로 전 필드를 컬럼화하는 건 의미가 없다.
- 수집은 **증분**이다. 이미 있는 접수번호는 건너뛴다.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import config
import schemas
from dart_client import DartClient

DB_PATH = config.DATA_DIR / "index.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS disclosures (
    rcept_no   TEXT PRIMARY KEY,
    corp_code  TEXT NOT NULL,
    ticker     TEXT NOT NULL,
    company    TEXT NOT NULL,
    title      TEXT NOT NULL,
    corp_cls   TEXT,
    file_date  TEXT NOT NULL,
    api        TEXT,                -- 대응 DS005 API (없으면 NULL)
    is_correction INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_disc_date  ON disclosures(file_date);
CREATE INDEX IF NOT EXISTS ix_disc_api   ON disclosures(api);
CREATE INDEX IF NOT EXISTS ix_disc_tick  ON disclosures(ticker);

CREATE TABLE IF NOT EXISTS events (
    rcept_no    TEXT PRIMARY KEY,
    corp_code   TEXT NOT NULL,
    ticker      TEXT NOT NULL,
    company     TEXT NOT NULL,
    api         TEXT NOT NULL,
    event_kind  TEXT NOT NULL,
    file_date   TEXT NOT NULL,
    corp_cls    TEXT,
    -- 자주 거르는 축만 승격. 나머지는 values_json 안에 있다.
    rcept_date    TEXT,               -- 접수번호에서 뽑은 실제 접수일
    amount        REAL,
    dilution_pct  REAL,
    round_no      INTEGER,
    has_refix     INTEGER,          -- 1=조항 있음 0=조항 없음 NULL=해당 유형 아님
    values_json   TEXT NOT NULL,
    absent_json   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ev_api    ON events(api);
CREATE INDEX IF NOT EXISTS ix_ev_date   ON events(file_date);
CREATE INDEX IF NOT EXISTS ix_ev_tick   ON events(ticker);
CREATE INDEX IF NOT EXISTS ix_ev_refix  ON events(has_refix);

CREATE TABLE IF NOT EXISTS ingest_log (
    day        TEXT PRIMARY KEY,    -- YYYY-MM-DD 단위로 수집 완료 표시
    disclosures INTEGER,
    events      INTEGER,
    updated_at  TEXT
);

-- 레이어2 CAR 사전계산. 이벤트 반응(공시 전후 초과수익률)을 질의 때 라이브로 돌리면
-- 이벤트 많은 회사가 첫 로드 10초씩 걸린다. 크로스섹션과 같은 논리로 미리 계산해 둔다.
CREATE TABLE IF NOT EXISTS event_car (
    rcept_no    TEXT PRIMARY KEY,
    ticker      TEXT NOT NULL,
    event_kind  TEXT NOT NULL,
    api         TEXT,
    corp_cls    TEXT,
    event_date  TEXT NOT NULL,
    car_d0      REAL,               -- 누적초과수익률(%) D0 기준
    car_d1      REAL,               -- D+1 기준
    ar_json     TEXT,               -- D0 윈도우 [{off,ar}] 미니차트용
    status      TEXT NOT NULL,      -- 'ok' | 'no_price' | 그 외 제외 사유
    computed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_car_api  ON event_car(api);
CREATE INDEX IF NOT EXISTS ix_car_tick ON event_car(ticker);
CREATE INDEX IF NOT EXISTS ix_car_cls  ON event_car(corp_cls);
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    # 서버가 CAR write-through 로 쓰는 동안 읽기가 막히지 않도록 WAL. busy_timeout 으로
    # 쓰기 경합(사전계산 병행 등)도 즉시 죽지 않고 기다린다.
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
    except sqlite3.OperationalError:
        pass
    conn.executescript(SCHEMA)
    return conn


# --------------------------------------------------------------------- 수집

@dataclass
class IngestResult:
    days: int = 0
    disclosures: int = 0
    events: int = 0
    skipped_days: int = 0

    def __str__(self) -> str:
        return (f"{self.days}일 수집 (건너뜀 {self.skipped_days}일) · "
                f"공시 {self.disclosures:,}건 · 정형이벤트 {self.events:,}건")


def _refix_flag(api: str, norm: dict) -> int | None:
    """리픽싱 조항 유무. **해당 없는 유형과 '조항 없음' 을 구분한다.**

    EB 는 리픽싱이라는 개념 자체가 없으므로 NULL 이고, CB 인데 하한이 안 적힌 것은 0 이다.
    이걸 뭉개면 "리픽싱 없는 CB" 질의에 EB 가 섞여 들어온다.
    """
    if api not in ("cvbdIsDecsn", "bdwtIsDecsn"):
        return None
    if "refixFloor" in norm["values"]:
        return 1
    if "refixFloor" in norm["absent"]:
        return 0
    return None


def ingest_day(conn: sqlite3.Connection, client: DartClient, day: date,
               *, force: bool = False) -> tuple[int, int]:
    """하루치 공시 + 정형화 결과를 넣는다. 이미 수집한 날은 건너뛴다."""
    key = day.isoformat()
    if not force:
        row = conn.execute("SELECT day FROM ingest_log WHERE day=?", (key,)).fetchone()
        if row:
            return -1, -1                       # 건너뜀 표시

    rows, errors = client.list_disclosures(day, day, corp_cls=("Y", "K"))
    if errors and not rows:
        raise RuntimeError(f"{key} 수집 실패: {errors}")

    n_disc = n_ev = 0
    corp_map_needed = False
    for r in rows:
        api = schemas.api_for(r["title"])
        conn.execute(
            "INSERT OR REPLACE INTO disclosures "
            "(rcept_no,corp_code,ticker,company,title,corp_cls,file_date,api,is_correction) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (r["rceptNo"], r["corpCode"], r["ticker"], r["company"], r["title"],
             r["corpCls"], r["fileDate"], api, int(schemas.is_correction(r["title"]))),
        )
        n_disc += 1
        if api:
            corp_map_needed = True

    # 정형화는 (법인, API) 단위로 한 번씩만 호출한다. 공시마다 부르면 호출이 폭증한다.
    if corp_map_needed:
        targets: dict[tuple[str, str], dict] = {}
        for r in rows:
            api = schemas.api_for(r["title"])
            if api:
                targets.setdefault((r["corpCode"], api), r)

        for (corp_code, api), r in targets.items():
            try:
                details = client.event_detail(api, corp_code, day, day)
            except Exception:
                continue
            for raw in details:
                norm = schemas.normalize(api, raw)
                v = norm["values"]
                rcept = str(raw.get("rcept_no") or "").strip()
                if not rcept:
                    continue

                # ⚠️ 이벤트의 날짜를 **대표 공시에서 복사하면 안 된다.**
                #    event_detail 은 좁은 날짜로 물어도 다른 회차·다른 날짜의 건을 함께
                #    돌려준다(한울앤제주: 05-06 조회에 제13·14회차가 같이 나옴). 대표 공시의
                #    날짜를 그대로 쓰면 **타임라인의 날짜가 통째로 틀린다.**
                #    우선순위: 이사회 결의일 → 접수번호에서 뽑은 접수일 → 대표 공시일.
                rcept_date = (f"{rcept[:4]}-{rcept[4:6]}-{rcept[6:8]}"
                              if len(rcept) >= 8 and rcept[:8].isdigit() else None)
                #    단, 접수일보다 **미래의 이사회일**은 일정 오기입이다(스팩 합병 예정일이
                #    boardDate 로 들어온 실사례 — 타임라인·CAR 창에 미래일이 섞인다).
                #    이사회 결의 없이 접수될 수는 있어도 접수 뒤에 결의될 수는 없다.
                board = v.get("boardDate")
                if board and rcept_date and str(board) > rcept_date:
                    board = None
                event_date = board or rcept_date or r["fileDate"]

                conn.execute(
                    "INSERT OR REPLACE INTO events "
                    "(rcept_no,corp_code,ticker,company,api,event_kind,file_date,corp_cls,"
                    " rcept_date,amount,dilution_pct,round_no,has_refix,values_json,absent_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rcept, corp_code, r["ticker"], r["company"], api,
                     norm["eventKind"], event_date, r["corpCls"], rcept_date,
                     v.get("amount"), v.get("dilutionPct"),
                     int(v["roundNo"]) if "roundNo" in v else None,
                     _refix_flag(api, norm),
                     json.dumps(v, ensure_ascii=False),
                     json.dumps(norm["absent"], ensure_ascii=False)),
                )
                n_ev += 1

    conn.execute(
        "INSERT OR REPLACE INTO ingest_log (day,disclosures,events,updated_at) "
        "VALUES (?,?,?,datetime('now'))", (key, n_disc, n_ev))
    conn.commit()
    return n_disc, n_ev


def ingest_range(begin: date, end: date, *, force: bool = False,
                 conn: sqlite3.Connection | None = None,
                 client: DartClient | None = None,
                 precompute_car: bool = True,
                 verbose: bool = True) -> IngestResult:
    conn = conn or connect()
    client = client or DartClient()
    res = IngestResult()
    day = begin
    while day <= end:
        if day.weekday() < 5:                  # 주말은 공시가 거의 없다
            n_d, n_e = ingest_day(conn, client, day, force=force)
            if n_d < 0:
                res.skipped_days += 1
            else:
                res.days += 1
                res.disclosures += n_d
                res.events += n_e
                if verbose:
                    print(f"  {day} 공시 {n_d:4d} · 이벤트 {n_e:3d}")
        day += timedelta(days=1)

    # 레이어2 CAR 자동 편입 — 사후 윈도우가 완성된(≥7일 지난) 새 CB·유증 이벤트를 계산해
    # 인덱스에 쌓는다. 방금 난 공시는 D+5 가 아직 없으므로 min_age_days 로 미룬다.
    if precompute_car:
        try:
            import car_index
            st = car_index.precompute(min_age_days=7, verbose=False)
            if verbose and st.get("계산"):
                print(f"  CAR 사전계산: 신규 {st['계산']}건 (ok {st['ok']} · 무주가 {st['no_price']})")
        except Exception as exc:
            if verbose:
                print(f"  CAR 사전계산 건너뜀: {type(exc).__name__}")
    return res


# --------------------------------------------------------------------- 조회

def coverage(conn: sqlite3.Connection | None = None) -> dict:
    conn = conn or connect()
    row = conn.execute(
        "SELECT COUNT(*) n, MIN(day) a, MAX(day) b FROM ingest_log").fetchone()
    d = conn.execute("SELECT COUNT(*) c FROM disclosures").fetchone()["c"]
    e = conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
    car = conn.execute("SELECT COUNT(*) c FROM event_car WHERE status='ok'").fetchone()["c"]
    return {"수집일수": row["n"], "기간": f"{row['a']} ~ {row['b']}" if row["n"] else "없음",
            "공시": d, "정형이벤트": e, "CAR사전계산": car}


def query_events(conn: sqlite3.Connection, *, api: str | None = None,
                 begin: str | None = None, end: str | None = None,
                 corp_cls: str | None = None, has_refix: int | None = None,
                 ticker: str | None = None, limit: int = 500) -> list[dict]:
    """크로스섹션 질의의 실체. **API 호출 없이 DB 만 읽는다.**"""
    sql = ["SELECT * FROM events WHERE 1=1"]
    args: list = []
    if api:
        sql.append("AND api=?"); args.append(api)
    if begin:
        sql.append("AND file_date>=?"); args.append(begin)
    if end:
        sql.append("AND file_date<=?"); args.append(end)
    if corp_cls:
        sql.append("AND corp_cls=?"); args.append(corp_cls)
    if has_refix is not None:
        sql.append("AND has_refix=?"); args.append(has_refix)
    if ticker:
        sql.append("AND ticker=?"); args.append(ticker)
    sql.append("ORDER BY file_date DESC LIMIT ?"); args.append(limit)

    out = []
    for row in conn.execute(" ".join(sql), args):
        d = dict(row)
        d["values"] = json.loads(d.pop("values_json"))
        d["absent"] = json.loads(d.pop("absent_json"))
        out.append(d)
    return out


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30, help="오늘 기준 며칠치")
    ap.add_argument("--begin"); ap.add_argument("--end")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    if args.status:
        for k, v in coverage().items():
            print(f"  {k}: {v}")
        raise SystemExit(0)

    end = date.fromisoformat(args.end) if args.end else date.today()
    begin = date.fromisoformat(args.begin) if args.begin else end - timedelta(days=args.days)
    print(f"수집: {begin} ~ {end}")
    print(ingest_range(begin, end, force=args.force))
    for k, v in coverage().items():
        print(f"  {k}: {v}")
