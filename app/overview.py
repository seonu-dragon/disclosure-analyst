"""통합 애널리스트 뷰 — 한 회사에 대해 공시·가격·차트·이벤트반응·뉴스·리포트를 엮는다.

## 이게 "나열기"와 다른 점

기존 조회는 DART 공시를 정형화해 나열했다. 여기서는 그 위에 **애널리스트가 실제로 하는
종합**을 얹는다:

- 현재가·차트(가격 어댑터)
- 핵심 공시 **요약**(나열이 아니라 규모·희석·조건을 한 줄로)
- ★ **이벤트 반응** — "이 회사가 과거 CB/유상증자를 냈을 때 공시 전후 주가가 실제로 어떻게
  움직였나"(초과수익률 CAR). 레이어2 엔진(`event_study`)에 가격 어댑터를 붙여 계산한다.
- 주요 뉴스·증권사 리포트(근거 링크만, 해석은 사람 몫)

## 포지셔닝 방어

가격을 붙였다고 **예측하지 않는다.** 이벤트 반응은 *과거에 실제로 일어난* 초과수익률이지
전망이 아니다. "다음 주 오를까?" 는 라우터가 여전히 거절한다. 이 종합은 판단을 대신하지
않고 판단 이전의 자료 준비를 압축한다.

## 데이터 없음의 정직성

가격 소스가 죽었거나 이벤트가 없으면 그 칸은 **비운 채 '계산 불가/해당 없음'**을 남긴다.
0% 를 '반응 없음'으로 내보내지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import event_study as es
import prices


def _daydiff(a: str, b: str) -> int:
    try:
        return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)
    except Exception:
        return 999


def _prev_day(d: str) -> str:
    from datetime import timedelta
    try:
        return (date.fromisoformat(d) - timedelta(days=1)).isoformat()
    except Exception:
        return d

# 주가에 직접적 영향이 있는 자본시장 이벤트(이벤트 스터디 대상).
PRICE_IMPACT_KINDS = {"전환사채", "유상증자", "신주인수권부사채", "교환사채"}
# 핵심 공시 요약에 올리는 유형(넓게).
KEY_DISCLOSURE_KINDS = PRICE_IMPACT_KINDS | {
    "무상증자", "자기주식취득", "자기주식처분", "합병", "분할", "감자"}


def _won(v) -> str:
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return ""
    if n == 0:
        return "0원"
    sign = "-" if n < 0 else ""
    n = abs(n)
    if n >= 10**8:
        eok, rest = divmod(n, 10**8)
        man = rest // 10**4
        return f"{sign}{eok:,}억" + (f" {man:,}만원" if man else "원")
    if n >= 10**4:
        return f"{sign}{n // 10**4:,}만원"
    return f"{sign}{n:,}원"


def _disclosure_line(kind: str, v: dict) -> str:
    bits = []
    if "amount" in v:
        bits.append(f"발행 {_won(v['amount'])}")
    if "convPrice" in v:
        bits.append(f"전환가 {int(v['convPrice']):,}원")
    if "dilutionPct" in v:
        bits.append(f"희석 {v['dilutionPct']}%")
    if "refixFloor" in v:
        bits.append(f"리픽싱 하한 {int(v['refixFloor']):,}원")
    if "sharesPlanned" in v:
        bits.append(f"취득 {int(v['sharesPlanned']):,}주")
    if "method" in v and kind.endswith("증자"):
        bits.append(str(v["method"]))
    return " · ".join(bits)


@dataclass
class Brief:
    ticker: str
    name: str
    header: dict = field(default_factory=dict)
    chart: list = field(default_factory=list)
    markers: list = field(default_factory=list)        # 차트 위 공시 이벤트 표시
    movers: list = field(default_factory=list)         # 주가 급변일 + 원인(공시/뉴스)
    insights: list = field(default_factory=list)       # 관전 포인트(합성)
    disclosures: list = field(default_factory=list)
    impact: dict = field(default_factory=dict)
    news: list = field(default_factory=list)
    reports: list = field(default_factory=list)
    rcept_nos: list = field(default_factory=list)      # 근거(DART) 인용용
    text: str = ""

    def to_dict(self) -> dict:
        return {
            "type": "overview",
            "name": self.name, "ticker": self.ticker,
            "header": self.header, "chart": self.chart,
            "markers": self.markers, "movers": self.movers, "insights": self.insights,
            "disclosures": self.disclosures, "impact": self.impact,
            "news": self.news, "reports": self.reports, "text": self.text,
        }


# --------------------------------------------------------------------- 조립

def _key_events(ticker: str):
    """인덱스에서 이 종목의 정형 이벤트를 최신순으로."""
    import index_store
    conn = index_store.connect()
    return index_store.query_events(conn, ticker=ticker.zfill(6), limit=80)


_BENCH_CACHE: dict = {}


def _market_benchmark(api: str, corp_cls: str, exclude_ticker: str, src) -> dict:
    """같은 유형·같은 시장의 **시장 전체 유사 공시** 평균 CAR. 이 회사 반응의 비교 기준.

    표본을 매번 다 돌리면 느리므로 (api, 시장) 단위로 캐시한다(첫 회사만 값을 치른다).
    """
    key = (api, corp_cls or "")
    if key in _BENCH_CACHE:
        return _BENCH_CACHE[key]
    if not api:
        return {}

    import index_store
    conn = index_store.connect()
    rows = index_store.query_events(conn, api=api, corp_cls=corp_cls or None, limit=80)

    window = es.EventWindow(-5, 5)
    picked, seen, cars = [], set(), []
    for r in rows:
        t = r["ticker"]
        if t == exclude_ticker.zfill(6) or t in seen:
            continue
        seen.add(t)
        picked.append(r)
        if len(picked) >= 8:
            break
    for r in picked:
        try:
            rr = es.run_event(r["ticker"], r["file_date"], src, window, anchor="D0")
        except Exception:
            continue
        if rr.car is not None:
            cars.append(round(rr.car * 100, 2))

    out = {"n": len(cars), "meanCar": round(sum(cars) / len(cars), 2)} if cars else {}
    _BENCH_CACHE[key] = out
    return out


def _impact_block(ticker: str, rows: list) -> dict:
    """과거 자본조달 이벤트의 공시 전후 실제 초과수익률(CAR) + 시장 벤치마크.

    **CAR 은 사전계산 인덱스(`car_index`)에서 읽는다** — 있으면 즉답, 없으면 그 이벤트만
    라이브로 채우고 저장(write-through). 벤치마크도 인덱스 전수 SQL 집계라 표본이 아니다.
    """
    import car_index
    import index_store

    conn = index_store.connect()
    src = prices.FdrPriceSource()

    picked, seen = [], set()
    for r in rows:
        if r["event_kind"] not in PRICE_IMPACT_KINDS:
            continue
        key = (r["event_kind"], r["file_date"])
        if key in seen:
            continue
        seen.add(key)
        picked.append(r)
        if len(picked) >= 6:
            break

    events, cars = [], []
    for r in picked:
        c = car_index.car_for_event(conn, r, src)      # 캐시 우선, 없으면 계산·저장
        events.append({
            "kind": r["event_kind"], "date": r["file_date"], "rcept": r["rcept_no"],
            "amount": r["values"].get("amount"),
            "dilutionPct": r["values"].get("dilutionPct"),
            "carD0": c["carD0"], "carD1": c["carD1"],
            "window": c["window"],
            "note": "" if c["status"] == "ok" else "주가 데이터 없어 계산 불가",
        })
        if c["carD0"] is not None:
            cars.append(c["carD0"])

    # 혼재 이벤트 플래깅(기획서 방법론) — 같은 회사의 다른 중대공시가 ±5일 안에 있으면
    # 그 반응을 이 이벤트만의 것으로 보기 어렵다. 제외하진 않되 표시해 해석을 경계시킨다.
    all_dates = [(r["file_date"], r["rcept_no"]) for r in rows]
    confounded = 0
    for e in events:
        near = [d for d, rc in all_dates
                if rc != e["rcept"] and _daydiff(d, e["date"]) <= 5]
        if near:
            e["confounded"] = True
            e["note"] = ((e["note"] + " · ") if e["note"] else "") + \
                f"혼재 이벤트 인접(±5일 {len(near)}건)"
            confounded += 1

    summary = {}
    if cars:
        summary = {
            "n": len(cars),
            "meanCarD0": round(sum(cars) / len(cars), 2),
            "negative": sum(1 for c in cars if c < 0),
        }
        top = picked[0]
        # 벤치마크 — 인덱스 전수 집계. 사전계산이 얕으면(표본 부족) 라이브 표본으로 보강.
        bench = car_index.benchmark(conn, top["api"], top.get("corp_cls"))
        if not bench or bench["n"] < 5:
            bench = _market_benchmark(top["api"], top.get("corp_cls"), ticker, src) or bench
        if bench:
            bench["kind"] = top["event_kind"]
            summary["benchmark"] = bench

    if summary and confounded:
        summary["confounded"] = confounded

    note = ""
    if not picked:
        note = "인덱스에서 이 회사의 과거 전환사채·유상증자 이벤트를 찾지 못했습니다."
    elif not cars:
        note = "주가 데이터를 불러오지 못해 초과수익률을 계산할 수 없습니다."
    return {"events": events, "summary": summary, "note": note,
            "window": "D-5 ~ D+5 (시장조정 초과수익률 누적)"}


def _all_disclosures(ticker: str) -> dict:
    """종목의 전체 공시 {날짜: (제목, 접수번호)} — 급변 원인 매칭용(자본이벤트 밖 포함)."""
    try:
        import index_store
        conn = index_store.connect()
        out: dict = {}
        for r in conn.execute(
                "SELECT file_date,title,rcept_no FROM disclosures WHERE ticker=? "
                "ORDER BY file_date", (ticker.zfill(6),)):
            out.setdefault(r["file_date"], (r["title"], r["rcept_no"]))
        return out
    except Exception:
        return {}


def _movers(b: Brief, all_disc: dict | None = None, *, market: dict | None = None,
            min_move: float = 6.0, keep: float = 4.0, top: int = 6) -> list[dict]:
    """차트에서 이상 급변일을 찾아 **그날의 공시/뉴스를 원인으로 붙인다.**

    "이 날 왜 빠졌나" 를 과거 사실로 답하는 자리(토스·2024 대상작 패턴). 예측이 아니라
    이미 일어난 급변과 같은 날 나온 공시/뉴스를 대응시킬 뿐이다. 원인이 없으면 '미상' 으로
    정직하게 남긴다(억지로 갖다 붙이지 않는다).

    **시장보정**: 그날 지수도 같이 크게 움직였고 개별 초과분(종목−지수)이 작으면, 개별
    공시 탓으로 돌리면 오도다 → '시장 동반' 으로 표시한다(`market`= 지수 일수익률 dict).
    """
    if len(b.chart) < 3:
        return []
    rets = []
    for i in range(1, len(b.chart)):
        p0, p1 = b.chart[i - 1]["c"], b.chart[i]["c"]
        if p0:
            rets.append((b.chart[i]["d"], (p1 - p0) / p0 * 100))
    if not rets:
        return []

    big = [r for r in rets if abs(r[1]) >= min_move]
    if len(big) < 3:                       # 급변이 드물면 절대 변동 상위로 보완
        big = sorted(rets, key=lambda x: -abs(x[1]))[:top]
    big = sorted({r[0]: r for r in big}.values(), key=lambda x: x[0])

    disc_by_date = {d["date"]: d for d in b.disclosures}
    out = []
    for d, ret in big:
        if abs(ret) < keep:
            continue
        cause = None
        # 시장보정 — 지수가 같은 방향으로 크게 움직였고 초과분이 작으면 '시장 동반'.
        mkt = round((market or {}).get(d, 0.0) * 100, 2)
        excess = round(ret - mkt, 2)
        if abs(mkt) >= 4 and (mkt > 0) == (ret > 0) and abs(excess) < abs(ret) * 0.5:
            out.append({"d": d, "retPct": round(ret, 2), "market": mkt, "excess": excess,
                        "cause": {"type": "시장",
                                  "label": f"시장 동반 ({'하락' if mkt < 0 else '상승'}, "
                                           f"지수 {mkt:+.1f}%, 개별 초과 {excess:+.1f}%p)"}})
            continue
        x = disc_by_date.get(d)
        if x:
            lbl = x["kind"] + (f" · {x['line']}" if x.get("line") else "")
            cause = {"type": "공시", "label": lbl,
                     "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={x['rcept']}"}
        if not cause and all_disc:            # 자본이벤트 밖 공시(실적·계약 등)도 원인 후보
            for dd in (d, _prev_day(d)):
                hit = all_disc.get(dd)
                if hit:
                    cause = {"type": "공시", "label": hit[0],
                             "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={hit[1]}"}
                    break
        if not cause:
            for nw in b.news:
                if nw.get("date") and _daydiff(nw["date"], d) <= 1:
                    cause = {"type": "뉴스", "label": nw["title"], "url": nw.get("url", "")}
                    break
        out.append({"d": d, "retPct": round(ret, 2), "market": mkt, "excess": excess,
                    "cause": cause})
    out.sort(key=lambda m: -abs(m["retPct"]))
    return out[:top]


def _insights(b: Brief) -> list[str]:
    """관전 포인트 — 규칙 기반 합성. **관찰이지 예측이 아니다.**

    HCX 를 붙이면 이 목록을 더 자연스러운 애널리스트 서술로 다듬을 수 있다(사실은 그대로,
    문장만 모델이). 지금은 결정적 규칙으로 만들어 베이스라인이자 폴백으로 둔다.
    """
    out: list[str] = []
    h, s = b.header, b.impact.get("summary", {})
    price = h.get("last")

    caps = [d for d in b.disclosures if d["kind"] in PRICE_IMPACT_KINDS]
    yr_ago = date.today().replace(year=date.today().year - 1).isoformat()
    recent = [d for d in caps if d["date"] >= yr_ago]
    if len(recent) >= 2:
        out.append(f"최근 1년 자본조달 {len(recent)}회 — 반복 희석 부담을 점검할 구간입니다.")

    dils = [d["dilutionPct"] for d in b.disclosures if d.get("dilutionPct")]
    if len(dils) >= 2 and sum(dils) >= 10:
        out.append(f"최근 자본조달 {len(dils)}건 건별 예상희석 합산 약 {sum(dils):.0f}%"
                   f"(발행기준 상이·참고치) — 지분 희석 누적에 유의.")

    if s.get("n", 0) >= 2:
        m = s["meanCarD0"]
        if m <= -2:
            out.append(f"과거 자본조달 공시 후 5거래일 평균 초과수익률 {m:+.1f}% — "
                       f"공시가 단기 약세로 이어진 경향(과거 실측).")
        elif m >= 2:
            out.append(f"과거 자본조달 공시 후 5거래일 평균 초과수익률 {m:+.1f}% — "
                       f"공시 후 단기 강세였던 경향(과거 실측).")
        bench = s.get("benchmark")
        if bench:
            rel = "상회" if m > bench["meanCar"] else "하회"
            out.append(f"시장 유사공시({bench['kind']}) 평균 {bench['meanCar']:+.1f}% 대비 "
                       f"이 회사는 {m:+.1f}%로 {rel}.")

    floors = [d["refixFloor"] for d in b.disclosures if d.get("refixFloor")]
    if price and floors:
        f = max(floors)          # 가장 높은(=먼저 걸리는) 하한
        if price <= f * 1.15:
            out.append(f"현재가 {int(price):,}원가 리픽싱 하한 {int(f):,}원 부근/이하 — "
                       f"시가하락 시 추가 하향조정 트리거 가능(조건 확인 필요).")

    hi, lo = h.get("hi"), h.get("lo")
    if price and hi and lo and hi > lo:
        pos = (price - lo) / (hi - lo) * 100
        if pos <= 12:
            out.append(f"현재가는 최근 고저 범위 하단({pos:.0f}%) 부근입니다.")
        elif pos >= 88:
            out.append(f"현재가는 최근 고저 범위 상단({pos:.0f}%) 부근입니다.")

    return out[:5]


def _render_text(b: Brief) -> str:
    """`answer` 필드용 결정적 요약. 채점 서버가 읽는 텍스트."""
    p = b.header
    parts = [f"{b.name}({b.ticker}) 종합 브리프"]

    if b.insights:
        parts.append("")
        parts.append("[관전 포인트]")
        for s in b.insights:
            parts.append(f"  ▸ {s}")
        parts.append("")

    if p.get("last") is not None:
        chg = p.get("changePct")
        arrow = "" if chg is None else (" ▲" if chg > 0 else (" ▼" if chg < 0 else " ―"))
        parts.append(f"[현재가] {int(p['last']):,}원{arrow} "
                     f"{'' if chg is None else f'{chg:+.2f}%'} "
                     f"({p.get('market','')} · {p.get('asOf','')} 종가)")
    else:
        parts.append("[현재가] 주가 데이터를 불러오지 못했습니다.")

    if b.disclosures:
        parts.append("")
        parts.append("[핵심 공시]")
        for d in b.disclosures[:5]:
            line = f"  · {d['date']} {d['kind']}"
            if d.get("line"):
                line += f" — {d['line']}"
            parts.append(line)

    parts.append("")
    parts.append("[이벤트 반응 — 과거 자본조달 공시 전후 실제 주가]")
    imp = b.impact
    if imp.get("summary"):
        s = imp["summary"]
        parts.append(f"  과거 {s['n']}건 평균 누적초과수익률(D0 기준, {imp['window']}): "
                     f"{s['meanCarD0']:+.2f}%  (음(-) {s['negative']}/{s['n']})")
        if s.get("benchmark"):
            bm = s["benchmark"]
            parts.append(f"  시장 유사공시({bm['kind']}) {bm['n']}건 평균 {bm['meanCar']:+.2f}% "
                         f"(비교 기준)")
        for e in imp["events"][:5]:
            seg = f"  · {e['date']} {e['kind']}"
            if e.get("dilutionPct"):
                seg += f"(희석 {e['dilutionPct']}%)"
            if e["carD0"] is not None:
                seg += f" → CAR {e['carD0']:+.2f}% (D+1 기준 {e['carD1']:+.2f}%)"
                if e.get("confounded"):
                    seg += " ※혼재"
            elif e.get("note"):
                seg += f" → {e['note']}"
            parts.append(seg)
        meth = ("  ※ 방법론: 시장조정 초과수익률(종목−지수)·look-ahead 대비 D0·D+1 이중기준"
                "·혼재 이벤트(±5일) 표시. 과거 실측이며 예측이 아닙니다.")
        if imp["summary"].get("confounded"):
            meth += f" (혼재 표시 {imp['summary']['confounded']}건)"
        parts.append(meth)
    else:
        parts.append(f"  {imp.get('note','계산할 수 없습니다.')}")

    if b.movers:
        parts.append("")
        parts.append("[주가 급변일 원인]")
        for m in b.movers:
            arrow = "▲" if m["retPct"] > 0 else "▼"
            c = m.get("cause")
            src = f" ← [{c['type']}] {c['label']}" if c else " ← 원인 미상(공시·뉴스 없음)"
            parts.append(f"  {m['d']} {arrow}{m['retPct']:+.1f}%{src}")

    if b.news:
        parts.append("")
        parts.append(f"[주요 뉴스 {len(b.news)}건]")
        for n in b.news[:4]:
            parts.append(f"  · {n.get('date','')} [{n.get('source','')}] {n['title']}")
    if b.reports:
        parts.append("")
        parts.append(f"[증권사 리포트 {len(b.reports)}건]")
        for r in b.reports[:4]:
            parts.append(f"  · {r.get('date','')} [{r.get('broker','')}] {r['title']}")

    parts.append("")
    parts.append("※ 이 브리프는 공시·가격·뉴스를 종합한 자료 정리입니다. "
                 "투자 판단·전망은 제공하지 않습니다.")
    return "\n".join(parts).strip()


def build(ticker: str, name: str, client=None, focus: str = "full") -> Brief:
    """회사 하나 → 통합 브리프. 각 소스는 실패해도 나머지를 막지 않는다.

    focus="impact" 는 **가격·차트·이벤트반응·관전포인트만** 만든다(뉴스·리포트 생략).
    "CB 발행 후 주가" 같은 IMPACT 질의용 — 외부 HTTP(뉴스·리포트) 의존을 빼 빠르고 견고하다.
    채점 경로에 얹히므로 지연·flaky 를 줄인다.
    """
    b = Brief(ticker=ticker.zfill(6), name=name)

    # 외부 I/O(가격·뉴스·리포트)는 서로 독립이라 **병렬로** 받는다. 순차 3왕복 → 최대 1왕복.
    import concurrent.futures as _cf

    def _safe(fn, *a, **k):
        try:
            return fn(*a, **k)
        except Exception:
            return None

    with _cf.ThreadPoolExecutor(max_workers=3) as _ex:
        f_snap = _ex.submit(_safe, prices.snapshot, b.ticker)
        f_news = f_reports = None
        if focus != "impact":
            import news as _news_mod
            import reports as _reports_mod
            f_news = _ex.submit(_safe, _news_mod.company_news, name, limit=6)
            f_reports = _ex.submit(_safe, _reports_mod.company_reports, b.ticker, limit=5)
        snap = f_snap.result()
        b.news = (f_news.result() or []) if f_news else []
        b.reports = (f_reports.result() or []) if f_reports else []

    if snap:
        b.header = {k: snap[k] for k in
                    ("ticker", "market", "last", "prevClose", "changePct", "asOf",
                     "hi", "lo", "volume")}
        b.chart = snap["series"]
    else:
        b.header = {"ticker": b.ticker, "market": "", "last": None}

    # 인덱스 이벤트 → 핵심 공시 + 이벤트 반응
    try:
        rows = _key_events(b.ticker)
    except Exception:
        rows = []
    seen = set()
    for r in rows:
        if r["event_kind"] not in KEY_DISCLOSURE_KINDS:
            continue
        key = (r["event_kind"], r["file_date"])
        if key in seen:
            continue
        seen.add(key)
        b.disclosures.append({
            "kind": r["event_kind"], "date": r["file_date"],
            "rcept": r["rcept_no"], "line": _disclosure_line(r["event_kind"], r["values"]),
            "dilutionPct": r["values"].get("dilutionPct"),
            "refixFloor": r["values"].get("refixFloor"),
        })
        b.rcept_nos.append(r["rcept_no"])
        if len(b.disclosures) >= 8:
            break

    b.impact = _impact_block(b.ticker, rows)
    for e in b.impact.get("events", []):
        if e.get("rcept"):
            b.rcept_nos.append(e["rcept"])

    # 차트 위 이벤트 마커 — 차트 구간 안에 드는 자본조달 공시일.
    if b.chart:
        lo, hi = b.chart[0]["d"], b.chart[-1]["d"]
        for d in b.disclosures:
            if d["kind"] in PRICE_IMPACT_KINDS and lo <= d["date"] <= hi:
                b.markers.append({"d": d["date"], "kind": d["kind"]})

    # (뉴스·리포트는 위에서 가격과 함께 병렬로 이미 받았다.)
    mkt = {}
    if b.chart:
        try:
            mkt = prices.market_daily_returns(
                b.ticker, date.fromisoformat(b.chart[0]["d"]),
                date.fromisoformat(b.chart[-1]["d"]))
        except Exception:
            mkt = {}
    b.movers = _movers(b, _all_disclosures(b.ticker), market=mkt)
    b.insights = _insights(b)
    b.text = _render_text(b)
    return b


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "005930"
    nm = sys.argv[2] if len(sys.argv) > 2 else "삼성전자"
    b = build(tk, nm)
    print(b.text)
    print("\n--- 구조 요약 ---")
    print("차트 포인트:", len(b.chart), "| 공시:", len(b.disclosures),
          "| 이벤트반응:", len(b.impact.get("events", [])),
          "| 뉴스:", len(b.news), "| 리포트:", len(b.reports))
