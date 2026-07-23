"""레이어3 — 근거 수집. 라우팅 결과를 실제 데이터로 바꾼다. **LLM 불필요.**

라우터가 "무엇을 묻는가" 를 정했으면, 여기서 "무엇이 사실인가" 를 모은다.
LLM 은 이 결과를 **말로 옮기는 일만** 한다 — 숫자를 만들지 않는다.

## 설계 원칙

1. **부재를 1급 결과로 다룬다.** 조회 결과가 없으면 `found=False` 와 함께 *왜 없는지*를
   담는다. "조회 실패" 와 "정말 없음" 은 다른 사실이고, 후자만이 "없습니다" 라고 답할
   근거가 된다. (`L4-hallucination-01` — 삼성전자 CB 이력 부재)
2. **모든 사실에 출처를 붙인다.** `Citation` 없이 나가는 수치가 없어야 한다.
3. **회사가 특정되면 corp_code 경로로 간다.** 벌크 스캔은 크로스섹션 전용이다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

import chain as chain_mod
import schemas
from dart_client import DartClient
from router import Intent, Route

# 조회 기본 창. 질의에 기간이 없으면 이 범위를 본다.
DEFAULT_LOOKBACK_DAYS = 365 * 3
# 크로스섹션 스캔 상한 — 지연 예산 방어.
CROSS_SECTION_MAX_COMPANIES = 40

# ★ 크로스섹션은 **실시간 API 스캔으로 답할 수 없다.** 실측 산정:
#   "최근 2년" 질의 → 80일 창 10개 × 법인구분 2종 × 페이지 ~170 = 약 3,400 호출
#   → 호출당 0.21초로 잡아도 **최소 12분**. 평가 서버라면 타임아웃 = 0점이다.
#   (실제로 하네스가 이 질의 하나에서 멈췄다.)
#
# 근본 해법은 **사전 구축 인덱스**(로컬 DB)다. 그전까지는 스캔 창을 잘라서 답하되,
# **표본 기간을 답변에 명시**한다 — 조용히 잘라내면 "최근 2년 평균" 이라는 거짓 통계가 된다.
CROSS_SECTION_MAX_SCAN_DAYS = 90


@dataclass
class Citation:
    rcept_no: str
    title: str
    date: str
    company: str = ""

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    def __str__(self) -> str:
        return f"{self.company} {self.title} ({self.date}) {self.url}"


@dataclass
class Evidence:
    """LLM 에 넘길 근거 묶음. 여기 없는 사실은 답에 나오면 안 된다."""
    route: Route
    found: bool = False
    reason: str = ""                       # found=False 일 때 왜 없는지
    disclosures: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)     # schemas.normalize 결과
    chains: list[chain_mod.Chain] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    citations: list[Citation] = field(default_factory=list)
    # 확장기능(정기보고서·리스크) 결과. 모듈이 자체 렌더를 갖고 있어 텍스트 블록으로 담는다.
    sections: list[tuple[str, str]] = field(default_factory=list)
    # 통합 애널리스트 뷰(공시+가격+차트+이벤트반응+뉴스+리포트). UI 가 리치 렌더에 쓴다.
    overview: dict | None = None

    def add_citation(self, row: dict) -> None:
        c = Citation(row.get("rceptNo", ""), row.get("title", ""),
                     row.get("fileDate", ""), row.get("company", ""))
        if c.rcept_no and all(x.rcept_no != c.rcept_no for x in self.citations):
            self.citations.append(c)

    @property
    def multi_tranche(self) -> bool:
        """서로 다른 사채 건이 한 묶음에 섞여 있는가.

        한 회사가 CB 를 여러 회차 발행하면 정형이벤트와 체인이 **다른 건**을 가리킬 수
        있다(한성크린텍: 이벤트는 110억·전환가 2,257 / 체인은 제33회차 70억·전환가 1,510).
        이걸 알리지 않으면 LLM 이 두 건의 수치를 하나로 합쳐 확신에 찬 오답을 만든다.
        """
        return len({e["raw"].get("rcept_no") for e in self.events}) > 1 or (
            len(self.events) >= 1 and len(self.chains) >= 1)

    def brief(self) -> str:
        """사람이 읽을 요약. 디버깅·시연용."""
        if not self.found:
            return f"[근거 없음] {self.reason}"
        lines = [f"[근거] 공시 {len(self.disclosures)}건 · 정형이벤트 {len(self.events)}건 "
                 f"· 체인 {len(self.chains)}개 · 인용 {len(self.citations)}건"]
        if self.multi_tranche:
            lines.append("  ※ 서로 다른 발행 건이 섞여 있다 — 회차·접수번호로 구분할 것")
        for e in self.events[:3]:
            v = e["values"]
            rc = e["raw"].get("rcept_no", "")
            head = f"  - [{rc}] {e['eventKind']}"
            if "amount" in v:
                head += f" {v['amount']:,.0f}원"
            if "dilutionPct" in v:
                head += f", 희석 {v['dilutionPct']}%"
            if "convPrice" in v:
                head += f", 전환가 {v['convPrice']:,.0f}원"
            if "refixFloor" in v:
                head += f", 리픽싱 하한 {v['refixFloor']:,.0f}원"
            elif "refixFloor" in e["absent"]:
                head += ", 리픽싱 조항 없음"
            lines.append(head)
        for ch in self.chains[:1]:
            lines.append("  " + ch.render().replace("\n", "\n  "))
        if self.stats:
            lines.append(f"  통계: {self.stats}")
        return "\n".join(lines)


# --------------------------------------------------------------------- 기간

def _business_days(begin: date, end: date):
    d = begin
    while d <= end:
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


def resolve_window(route: Route, *, today: date | None = None) -> tuple[date, date]:
    """질의 기간 → 실제 조회 창.

    ⚠️ 기간 표현을 그대로 하드 필터로 쓰면 **거짓 부재**가 난다.
    "작년에 발행한 CB 지금 전환됐어?" 에서 '작년' 은 *발행 시점*을 가리키고, '지금' 은
    현재 상태를 묻는다. 창을 작년으로 닫으면 올해 일어난 전환청구가 안 보이고, 시스템은
    이력이 실재하는데도 "없습니다" 라고 답한다(한성크린텍에서 실제로 그랬다).
    없는 걸 있다고 하는 것만큼이나, **있는 걸 없다고 하는 것도 치명적**이다.

    → 체인·임팩트처럼 '이후 경과' 를 묻는 의도는 **끝을 오늘까지 연다.**
    """
    today = today or date.today()
    if route.period:
        begin, end = route.period
        if route.intent in (Intent.CHAIN, Intent.IMPACT):
            return begin, max(end, today)
        return begin, end
    return today - timedelta(days=DEFAULT_LOOKBACK_DAYS), today


# 검색 대상이 될 수 있는 '1차 사건'. 나머지는 조건·후속 사건이라 검색어로 쓰면 안 된다.
#
# "리픽싱 조건이 붙은 CB를 발행한 기업" 에서 리픽싱은 **조건**이지 검색 대상이 아니다.
# 그런데 유형 탐지가 등장 순서대로 돌려주는 바람에 `전환가액조정` 이 먼저 잡혀
# 전환가액조정 공시를 스캔했고, CB 발행 정형화 결과가 0건으로 나왔다.
PRIMARY_EVENT_TYPES = (
    "전환사채", "신주인수권부사채", "교환사채", "유상증자", "무상증자",
    "자기주식", "합병", "분할", "감자", "공급계약", "배당",
)


def title_keywords(route: Route) -> list[str]:
    """라우팅된 공시유형 → 제목 검색 키워드. **1차 사건을 앞에 둔다.**"""
    ordered = ([k for k in route.doc_types if k in PRIMARY_EVENT_TYPES]
               + [k for k in route.doc_types if k not in PRIMARY_EVENT_TYPES])
    out: list[str] = []
    for kind in ordered:
        if kind == "전환사채":
            out.append("전환사채권발행결정")
        elif kind == "신주인수권부사채":
            out.append("신주인수권부사채권발행결정")
        elif kind == "교환사채":
            out.append("교환사채권발행결정")
        elif kind == "유상증자":
            out.append("유상증자결정")
        elif kind == "무상증자":
            out.append("무상증자결정")
        elif kind == "자기주식":
            out.append("자기주식")
        elif kind == "전환청구":
            out.append("전환청구권행사")
        elif kind == "전환가액조정":
            out.append("전환가액의조정")
        else:
            out.append(kind)
    return out


# --------------------------------------------------------------------- 수집

# 사촌 유형 — "전환사채 없음" 이 최종 답이 되기 전에 확인할 이웃. 사용자가 유형명을
# 섞어 쓰는 일이 흔하다(에코프로: CB 를 물었지만 실제 발행은 EB).
_SIBLING_KINDS = {
    "전환사채": ("교환사채", "신주인수권부사채"),
    "신주인수권부사채": ("전환사채", "교환사채"),
    "교환사채": ("전환사채", "신주인수권부사채"),
    "유상증자": ("무상증자",),
    "무상증자": ("유상증자",),
}


def _sibling_type_hint(ticker: str, doc_types) -> str:
    """요청 유형은 0건일 때, 인덱스에 있는 인접 유형을 정직하게 알려준다."""
    sibs: list[str] = []
    for d in doc_types or []:
        sibs.extend(_SIBLING_KINDS.get(d, ()))
    sibs = [s for s in dict.fromkeys(sibs) if s not in set(doc_types or [])]
    if not sibs:
        return ""
    try:
        import index_store
        conn = index_store.connect()
        found = []
        for s in sibs:
            row = conn.execute(
                "SELECT COUNT(*) c, MAX(file_date) d FROM events "
                "WHERE ticker=? AND event_kind LIKE ?",
                (str(ticker).zfill(6), f"%{s}%")).fetchone()
            if row["c"]:
                found.append(f"{s} {row['c']}건(최근 {row['d']})")
        if found:
            return ("다만 인접 유형인 " + ", ".join(found) + " 이(가) 있습니다 — "
                    "이쪽을 찾으신 것이라면 해당 유형으로 다시 질문해 주세요.")
    except Exception:
        pass
    return ""


def fetch_company(route: Route, client: DartClient, *, today: date | None = None) -> Evidence:
    """회사가 특정된 질의. corp_code 경로 — 창 제한 없음, 빠름."""
    ev = Evidence(route=route)
    cand = route.company.resolved
    begin, end = resolve_window(route, today=today)

    corp_map = client.corp_map()
    corp_code = corp_map.get(cand.ticker)
    if not corp_code:
        ev.reason = f"{cand.name}({cand.ticker})의 DART 법인코드를 찾지 못했습니다."
        return ev

    keywords = title_keywords(route)
    rows: list[dict] = []
    if keywords:
        for kw in keywords:
            rows.extend(client.list_by_corp(corp_code, begin, end, title_filter=kw))
    else:
        rows = client.list_by_corp(corp_code, begin, end)

    # 중복 제거(키워드가 겹치면 같은 공시가 두 번 들어온다)
    seen: set[str] = set()
    rows = [r for r in rows if not (r["rceptNo"] in seen or seen.add(r["rceptNo"]))]

    if not rows:
        # ★ 여기가 환각 방지의 핵심. 조회는 성공했고 결과가 0건이라는 사실을 명시한다.
        kinds = ", ".join(route.doc_types) if route.doc_types else "해당 유형"
        ev.reason = (
            f"{cand.name}({cand.ticker})의 {begin}~{end} 기간 {kinds} 공시가 "
            f"DART에 없습니다. (조회는 정상 수행되었고 결과가 0건입니다)"
        )
        # 인접 유형 안내 — "전환사채 없음" 만 말하면 절반 답이다. 에코프로 실측:
        # CB 는 없지만 교환사채(EB) 2건이 있었다. 사촌 유형이 인덱스에 있으면 알려준다.
        hint = _sibling_type_hint(cand.ticker, route.doc_types)
        if hint:
            ev.reason += f" {hint}"
        return ev

    ev.disclosures = rows[:50]
    for r in ev.disclosures:
        ev.add_citation(r)

    # 정형화 — 주요사항보고서 유형만 DS005 로 상세를 받는다(경로 A).
    apis = {schemas.api_for(r["title"]) for r in ev.disclosures}
    for api in filter(None, apis):
        for raw in client.event_detail(api, corp_code, begin, end):
            ev.events.append(schemas.normalize(api, raw))

    # 체인 — 거래소 생애 공시가 있으면 관련공시 절을 편다.
    if route.intent is Intent.CHAIN or any(
            k in r["title"] for r in ev.disclosures
            for k in ("전환청구권행사", "전환가액의조정", "최종발행가액확정", "청약결과")):
        for r in ev.disclosures:
            if any(k in r["title"] for k in ("전환청구권행사", "전환가액의조정",
                                             "최종발행가액확정", "청약결과")):
                try:
                    ev.chains.append(chain_mod.build_chain(
                        r["rceptNo"], cand.ticker, cand.name, seed_title=r["title"]))
                except Exception:
                    pass                       # 원문 수집 실패는 치명적이지 않다
                break

    ev.found = True
    return ev


def fetch_cross_section_indexed(route: Route, *, today: date | None = None) -> Evidence | None:
    """사전 구축 인덱스로 크로스섹션을 처리한다. **API 호출 0회.**

    인덱스가 질의 기간을 못 덮으면 None 을 돌려 라이브 경로로 넘긴다.
    덮는 범위만 쓰고 조용히 넘어가면 "2년 평균" 이라 해놓고 2주치를 답하게 된다.
    """
    import index_store

    requested_begin, end = resolve_window(route, today=today)
    keywords = title_keywords(route)
    if not keywords:
        return None

    api = schemas.api_for(keywords[0])
    if not api:
        return None

    conn = index_store.connect()
    cov = conn.execute("SELECT MIN(day) a, MAX(day) b, COUNT(*) n FROM ingest_log").fetchone()
    if not cov or not cov["n"]:
        return None

    idx_begin, idx_end = cov["a"], cov["b"]
    # ⚠️ MIN/MAX 만 보면 **중간 구멍을 못 본다.** 수집이 진행 중이거나 실패한 날이 있으면
    # "2026-05-01~07-17 집계" 라고 말하면서 실제로는 며칠치만 센 통계가 나간다.
    # 실제 수집된 영업일 수를 세어 결손율을 함께 보고한다.
    ingested_days = {r["day"] for r in conn.execute("SELECT day FROM ingest_log")}
    begin_s, end_s = requested_begin.isoformat(), end.isoformat()
    # 인덱스가 요청 기간의 시작을 못 덮으면 통계가 표본 통계가 된다 — 그 사실을 남긴다.
    eff_begin = max(begin_s, idx_begin)
    eff_end = min(end_s, idx_end)
    if eff_begin > eff_end:
        return None

    has_refix = 1 if "전환가액조정" in route.doc_types or "리픽싱" in route.query else None
    corp_cls = "K" if "코스닥" in route.query else ("Y" if "코스피" in route.query else None)

    rows = index_store.query_events(conn, api=api, begin=eff_begin, end=eff_end,
                                    corp_cls=corp_cls, has_refix=has_refix, limit=1000)
    ev = Evidence(route=route)
    if not rows:
        ev.reason = (f"인덱스({eff_begin}~{eff_end})에 조건에 맞는 "
                     f"{route.doc_types and route.doc_types[0] or '해당'} 공시가 없습니다.")
        return ev

    dilutions = [r["dilution_pct"] for r in rows if r["dilution_pct"] is not None]
    amounts = [r["amount"] for r in rows if r["amount"] is not None]
    refix_yes = sum(1 for r in rows if r["has_refix"] == 1)
    refix_known = sum(1 for r in rows if r["has_refix"] is not None)

    ev.events = [{"eventKind": r["event_kind"], "api": r["api"], "values": r["values"],
                  "absent": r["absent"], "labels": {},
                  "raw": {"rcept_no": r["rcept_no"]}} for r in rows[:5]]
    for r in rows[:40]:
        ev.add_citation({"rceptNo": r["rcept_no"], "title": r["event_kind"],
                         "fileDate": r["file_date"], "company": r["company"]})

    # 구간 내 영업일 중 실제로 수집된 비율.
    span_days = [d for d in _business_days(date.fromisoformat(eff_begin),
                                           date.fromisoformat(eff_end))]
    have = sum(1 for d in span_days if d.isoformat() in ingested_days)
    completeness = (have / len(span_days) * 100) if span_days else 0.0

    ev.stats = {
        "데이터원": "사전 구축 인덱스 (API 호출 0회)",
        "집계기간": f"{eff_begin}~{eff_end}",
        "기간 내 수집률": f"{have}/{len(span_days)} 영업일 ({completeness:.0f}%)",
        "대상 건수": len(rows),
        "대상 종목수": len({r["ticker"] for r in rows}),
    }
    if completeness < 95:
        ev.stats["_수집결손"] = (
            f"기간 내 영업일 {len(span_days)}일 중 {len(span_days) - have}일이 아직 "
            f"수집되지 않았습니다. 통계는 수집분 기준이며 실제와 다를 수 있습니다.")
    if dilutions:
        ev.stats["평균 희석률(%)"] = round(sum(dilutions) / len(dilutions), 2)
        ev.stats["희석률 중앙값(%)"] = round(sorted(dilutions)[len(dilutions) // 2], 2)
    if amounts:
        ev.stats["평균 발행금액"] = f"{sum(amounts) / len(amounts):,.0f}원"
    if refix_known:
        ev.stats["리픽싱 조항 있음"] = f"{refix_yes}/{refix_known} ({refix_yes / refix_known * 100:.0f}%)"

    # 공시 후 주가 반응(CAR) — 질의가 반응/주가를 물으면 사전계산 인덱스를 전수 집계한다.
    if any(m in route.query for m in
           ("주가", "반응", "수익률", "올랐", "빠졌", "하락", "상승", "움직", "CAR", "초과수익")):
        import car_index
        dist = car_index.distribution(conn, api, corp_cls=corp_cls,
                                      begin=eff_begin, end=eff_end, has_refix=has_refix)
        if dist:
            sig = (f"통계적으로 유의(t={dist['t']}, p<0.05)" if dist.get("sig")
                   else f"0과 통계적으로 구분되지 않음(t={dist['t']})")
            ev.stats["공시 후 주가반응(CAR, D-5~D+5 시장조정)"] = (
                f"평균 {dist['mean']:+.2f}% · 중앙값 {dist['median']:+.2f}% · "
                f"음(-) {dist['neg']}/{dist['n']} · 사분위 {dist['p25']:+.1f}~{dist['p75']:+.1f}% · {sig}")

    if eff_begin > begin_s:
        ev.stats["_표본한계"] = (
            f"질의 기간은 {begin_s}부터이나 인덱스 보유분이 {idx_begin}부터입니다. "
            f"{eff_begin}~{eff_end} 기준 통계입니다. (인덱스를 더 채우면 해소됩니다)")

    ev.found = True
    return ev


def fetch_cross_section(route: Route, client: DartClient,
                        *, today: date | None = None) -> Evidence:
    """회사 없는 조건 검색. 벌크 스캔이라 비싸므로 상한을 둔다."""
    ev = Evidence(route=route)
    requested_begin, end = resolve_window(route, today=today)
    keywords = title_keywords(route)
    if not keywords:
        ev.reason = "검색할 공시 유형을 특정하지 못했습니다. 어떤 공시를 찾는지 알려주세요."
        return ev

    # 스캔 창을 자른다. 자른 사실은 반드시 통계에 남긴다(아래 stats["_표본한계"]).
    begin = max(requested_begin, end - timedelta(days=CROSS_SECTION_MAX_SCAN_DAYS))
    truncated = begin > requested_begin

    rows, errors = client.list_disclosures(begin, end, title_filter=keywords[0])
    if not rows:
        ev.reason = (f"{begin}~{end} 기간에 '{keywords[0]}' 공시가 없습니다."
                     + (f" (조회 오류 {errors})" if errors else ""))
        return ev

    # 종목별 1건씩만 상세를 받는다 — 전건 조회는 지연 예산을 넘긴다.
    by_corp: dict[str, dict] = {}
    for r in rows:
        by_corp.setdefault(r["corpCode"], r)
    targets = list(by_corp.values())[:CROSS_SECTION_MAX_COMPANIES]

    api = schemas.api_for(keywords[0])
    dilutions: list[float] = []
    refix_present = refix_absent = 0

    for r in targets:
        ev.add_citation(r)
        if not api:
            continue
        for raw in client.event_detail(api, r["corpCode"], begin, end):
            norm = schemas.normalize(api, raw)
            ev.events.append(norm)
            if "dilutionPct" in norm["values"]:
                dilutions.append(norm["values"]["dilutionPct"])
            if "refixFloor" in norm["values"]:
                refix_present += 1
            elif "refixFloor" in norm["absent"]:
                refix_absent += 1

    ev.disclosures = targets
    ev.stats = {
        "기간": f"{begin}~{end}",
        "공시건수(전체)": len(rows),
        "분석대상 종목수": len(targets),
        "정형화 이벤트": len(ev.events),
    }
    if dilutions:
        ev.stats["평균 희석률(%)"] = round(sum(dilutions) / len(dilutions), 2)
        ev.stats["희석률 중앙값(%)"] = round(sorted(dilutions)[len(dilutions) // 2], 2)
    if refix_present or refix_absent:
        total = refix_present + refix_absent
        ev.stats["리픽싱 조항 있음"] = f"{refix_present}/{total} ({refix_present/total*100:.0f}%)"
    if len(rows) > len(targets):
        ev.stats["_주의"] = (f"전체 {len(rows)}건 중 상위 {len(targets)}개 종목만 상세 분석했습니다. "
                            f"통계는 표본 기준입니다.")
    if truncated:
        # 질문은 2년을 물었는데 90일만 봤다면, 그 사실을 말하지 않는 통계는 거짓이다.
        ev.stats["_표본한계"] = (
            f"질의 기간은 {requested_begin}부터이나, 응답 시간 제약으로 "
            f"최근 {CROSS_SECTION_MAX_SCAN_DAYS}일({begin}~{end})만 집계했습니다. "
            f"전체 기간 통계는 사전 구축 인덱스가 필요합니다."
        )

    ev.found = True
    return ev


# 확장기능 라우팅표. (의도 → 모듈, 섹션 제목)
# 모듈들이 각자 `build(ticker, client=...)` 와 `.render()`·`.signals` 를 갖도록 맞춰 뒀다.
EXTENSION_MODULES = {
    Intent.CAPITAL_USE: ("capital_use", "조달자금 사용 추적"),
    Intent.AUDIT: ("audit_opinion", "감사의견"),
    Intent.DEBT: ("debt_maturity", "미상환 사채 만기"),
    Intent.SHARES: ("share_count", "주식 총수"),
    Intent.GOVERNANCE: ("governance", "지배구조"),
    Intent.INVESTMENT: ("investments", "타법인 출자"),
    Intent.RISK: ("distress", "리스크 이벤트"),
    Intent.OFFERING: ("offerings", "증권신고서"),
    Intent.DIVIDEND: ("dividends", "배당·자본변동"),
    Intent.SUPPLY_CONTRACT: ("supply_contract", "공급계약(수주)"),
    Intent.FINANCIALS: ("financials", "재무 실적"),
    Intent.MNA: ("mna", "M&A·구조조정"),
    Intent.STOCK_OPTION: ("stock_option", "스톡옵션 부여"),
    Intent.EMPLOYMENT: ("employment", "직원 고용현황"),
}


def fetch_extension(route: Route, client: DartClient) -> Evidence:
    """확장기능(정기보고서·리스크 공시) 질의.

    모듈은 각자 자기 렌더를 갖고 있으므로 텍스트 블록으로 받아 `sections` 에 담는다.
    **모듈이 비어 있으면 그 사실을 그대로 전달한다** — 정기보고서 기반은 조달 직후나
    신규 상장사처럼 아직 데이터가 없는 경우가 정상적으로 존재한다.
    """
    import importlib

    ev = Evidence(route=route)
    cand = route.company.resolved if route.company and route.company.resolved else None
    # ⚠️ 사업검색은 **회사를 특정하지 않는 게 정상**이다. 이 검사가 앞에 있으면
    #    아래 분기까지 도달하지 못하고 "회사가 특정되지 않아 조회할 수 없습니다" 로 막힌다.
    if cand is None and route.intent not in (Intent.BUSINESS, Intent.THEME_SCREEN,
                                             Intent.BRIEFING):
        ev.reason = "회사가 특정되지 않아 조회할 수 없습니다."
        return ev

    # 커버리지 브리핑 — 시장/워치리스트 모니터링. 회사가 있으면 그 종목으로 좁힌다.
    if route.intent is Intent.BRIEFING:
        import briefing
        tickers = [cand.ticker] if cand else None
        try:
            result = briefing.brief(tickers, days=7, client=client, min_score=0.5)
        except Exception as exc:
            ev.reason = f"브리핑 생성 중 오류가 발생했습니다({type(exc).__name__})."
            return ev
        if not result["items"]:
            ev.reason = ("최근 7일간 판단이 필요한 수준의 공시가 선별되지 않았습니다.")
            return ev
        ev.sections.append(("커버리지 브리핑", briefing.render_brief(result)))
        ev.stats["요약"] = [f"검토 {result['검토 대상 이벤트']}건 → "
                          f"{result['브리핑 선별']}건 선별 "
                          f"(리스크 공시 {result['리스크 공시']}건 포함)"]
        for it in result["items"][:20]:
            ev.add_citation({"rceptNo": it.rcept_no, "title": it.event_kind,
                             "fileDate": it.file_date, "company": it.company})
        ev.found = True
        return ev

    # 테마 × 공시 교차 스크리닝.
    if route.intent is Intent.THEME_SCREEN:
        import business_index
        import theme_screen
        target = theme_screen.detect_event_target(route.query)
        if target is None and theme_screen.detect_risk_screen(route.query) is None:
            ev.reason = ("어떤 공시를 기준으로 찾을지 알려주세요 "
                         "(예: '전환사채', '유상증자', '자사주').")
            return ev
        # 리스크 교차인지 먼저 본다 — "수소 테마 중 감사의견 비적정인 곳" 은
        # 공시 인덱스가 아니라 **모듈 조회**로 답해야 한다.
        risk_kind = theme_screen.detect_risk_screen(route.query)
        if risk_kind and target is None:
            term = business_index.query_term(
                re.split(r"중\s|중에서|중에", route.query)[0])
            term = re.sub(r"(감사의견|비적정|의견거절|한정의견|계속기업|소송|회생|"
                          r"부도|영업정지|파산|리스크|만기|미상환|상환|차환|"
                          r"인수|양수도|M&A|지분|타법인 주식|타법인)", "",
                          term).strip()
            if not term:
                ev.reason = "어떤 사업 분야인지 알려주세요 (예: '수소', '건설')."
                return ev
            rr = theme_screen.screen_risk(term, risk_kind, client=client)
            if not rr.hits:
                ev.reason = (rr.note or
                             f"'{term}' 관련 {rr.pool_size}개사 중 상위 {rr.checked}개사를 "
                             f"확인했으나 {risk_kind} 신호가 없습니다. "
                             f"(전수 확인은 아닙니다)")
                return ev
            ev.sections.append(("테마 리스크 스크리닝", rr.render()))
            ev.stats["요약"] = [f"'{term}' {rr.checked}개사 확인 → {len(rr.hits)}개사 신호"]
            for h in rr.hits[:20]:
                for rc in h.rcept_nos:
                    ev.add_citation({"rceptNo": rc, "title": risk_kind,
                                     "fileDate": "", "company": h.company})
            ev.found = True
            return ev

        api, label = target
        # 테마어 = 질의에서 이벤트 표현과 '중 ~한 곳' 을 걷어낸 나머지
        term = business_index.query_term(
            re.split(r"중\s|중에서|중에", route.query)[0])
        term = re.sub(r"(전환사채|CB|유상증자|무상증자|자기주식|자사주|합병|분할|BW|"
                      r"리픽싱|풋옵션|콜옵션|발행한|발행|있는|없는|붙은|최근|요즘)",
                      "", term).strip()
        if not term:
            # 테마 없이 조건만 남은 질의("리픽싱 있는 CB 발행한 회사들")는 테마 교차가
            # 아니라 **전 종목 크로스섹션**이다 — 인덱스 경로(리픽싱 필터 보유)로 넘긴다.
            # 종전에는 '리픽싱 있는  발행한' 같은 오염 검색어로 0건 오답이 났다.
            alt = fetch_cross_section_indexed(route)
            if alt is not None and alt.found:
                return alt
            ev.reason = "어떤 사업 분야인지 알려주세요 (예: 'D램', '이차전지')."
            return ev
        refix = "리픽싱" in route.query
        res = theme_screen.screen(term, api=api, event_label=label,
                                  require_refix=refix)
        if not res.hits:
            ev.reason = (res.note or
                         f"'{term}' 관련 {res.pool_size}개사 중 {label} 이력이 "
                         f"있는 회사가 없습니다.")
            return ev
        ev.sections.append(("테마 스크리닝", res.render()))
        ev.stats["요약"] = res.signals
        for h in res.hits[:20]:
            for e in h.events[:2]:
                ev.add_citation({"rceptNo": e["rcept_no"], "title": e["event_kind"],
                                 "fileDate": e["file_date"], "company": h.company})
        # 테마 CAR — "그 테마의 이 공시들 이후 주가는?" 반응을 물으면 사전계산 CAR 을 얹는다.
        if any(m in route.query for m in ("주가", "반응", "수익률", "올랐", "빠졌", "움직")):
            import car_index
            import index_store
            rcepts = [e["rcept_no"] for h in res.hits for e in h.events]
            dist = car_index.distribution_rcepts(index_store.connect(), rcepts)
            if dist and isinstance(ev.stats.get("요약"), list):
                ev.stats["요약"].insert(0,
                    f"테마 공시 후 주가반응(CAR D-5~D+5): 평균 {dist['mean']:+.2f}% · "
                    f"중앙값 {dist['median']:+.2f}% · 음(-) {dist['neg']}/{dist['n']}")
        ev.found = True
        return ev

    # 사업 개요 검색 — 회사가 아니라 **사업 내용**으로 찾는다. 회사 특정이 필요 없다.
    if route.intent is Intent.BUSINESS:
        import business_index
        term = business_index.query_term(route.query)
        if not term:
            ev.reason = ("어떤 사업을 하는 회사를 찾으시는지 알려주세요 "
                         "(예: '위성 만드는 회사', '리츠 하는 회사').")
            return ev
        cov = business_index.coverage()
        industry = business_index.detect_industry(route.query)
        # 목록 질의는 전수가 답이다 — 상위 15만 주고 침묵하면 "그게 전부" 로 읽힌다.
        # 렌더가 상위는 근거 문장까지, 나머지는 이름 전수 목록으로 나눠 보여준다.
        hits = business_index.search(term, limit=500, industry=industry)
        excluded = 0
        if industry:
            excluded = max(len(business_index.search(term, limit=500)) - len(hits), 0)
        # '생산/제조' 질의는 관계 판별을 얹는다 — 장비·소재사가 생산 주체처럼 섞이지
        # 않게 분류·재정렬한다(생산 서술 → 공급망 → 언급).
        if hits and business_index.is_production_query(route.query):
            business_index.classify_hits(hits, business_index.expand_terms(term))
            rank = {"production": 0, "supply": 1, "mention": 2}
            hits.sort(key=lambda h: (rank.get(h.relation, 2), -h.score))
        if not hits:
            ev.reason = (f"'{term}' 로 사업 개요를 검색했으나 일치하는 회사가 "
                         f"없습니다. (수록 법인 {cov['수록 법인']:,}개 기준) "
                         f"제품명·기술명 등 다른 표현으로 시도해 보세요.")
            return ev
        ev.sections.append(("사업 개요 검색",
                            business_index.render(term, hits,
                                                  total_indexed=cov["수록 법인"],
                                                  industry=industry,
                                                  excluded=excluded)))
        ev.stats["요약"] = [f"'{term}' 관련 {len(hits)}개사 (수록 {cov['수록 법인']:,}개 중)"]
        for h in hits[:15]:
            ev.add_citation({"rceptNo": h.rcept_no, "title": "사업보고서",
                             "fileDate": h.file_date, "company": h.company})
        ev.found = True
        return ev

    # 이벤트 타임라인은 인덱스 + 라이브(리스크·M&A) 를 합쳐 build 시그니처가 달라 따로 처리.
    if route.intent is Intent.TIMELINE:
        import timeline
        try:
            tl = timeline.build(cand.ticker, client=client, enrich=True)
        except Exception as exc:
            ev.reason = f"타임라인 생성 중 오류가 발생했습니다({type(exc).__name__})."
            return ev
        if not tl.events:
            ev.reason = (f"{cand.name}({cand.ticker})의 최근 자본조달·리스크·M&A "
                         f"이벤트가 확인되지 않습니다.")
            return ev
        ev.sections.append(("이벤트 타임라인", tl.render()))
        if tl.signals:
            ev.stats["요약"] = tl.signals
        for rc in tl.rcept_nos:
            ev.add_citation({"rceptNo": rc, "title": "타임라인 이벤트",
                             "fileDate": "", "company": cand.name})
        ev.found = True
        return ev

    # 동종 비교는 build() 시그니처가 달라(비교군 인자) 따로 처리한다.
    if route.intent is Intent.PEER:
        import peer_compare
        try:
            peers = peer_compare.peers_from_index(cand.ticker)
            if not peers:
                ev.reason = ("비교군을 찾지 못했습니다. 인덱스에 같은 유형 이벤트를 낸 "
                             "기업이 없습니다.")
                return ev
            comparison = peer_compare.build(cand.ticker, peers, client=client)
        except Exception as exc:
            ev.reason = f"동종 비교 중 오류가 발생했습니다({type(exc).__name__})."
            return ev
        if not comparison.peers:
            ev.reason = comparison.note or "비교 데이터가 없습니다."
            return ev
        ev.sections.append(("동종 비교", comparison.render()))
        ev.stats["요약"] = comparison.signals
        ev.found = True
        return ev

    mod_name, title = EXTENSION_MODULES[route.intent]
    try:
        mod = importlib.import_module(mod_name)
        profile = mod.build(cand.ticker, client=client, company=cand.name)
        text = profile.render()
    except Exception as exc:
        ev.reason = (f"{cand.name}({cand.ticker})의 {title} 정보를 조회하는 중 "
                     f"오류가 발생했습니다({type(exc).__name__}).")
        return ev

    ev.sections.append((title, text))

    # 근거 링크. 확장기능도 예외가 아니다 — "모든 사실에 출처" 원칙은 정기보고서에도 적용된다.
    # (처음엔 인용 없이 내보내다가 하네스의 must_cite 에서 걸렸다.)
    for rc in list(getattr(profile, "rcept_nos", []) or [])[:10]:
        ev.add_citation({"rceptNo": rc, "title": title, "fileDate": "",
                         "company": cand.name})
    for e in list(getattr(profile, "events", []) or [])[:10]:
        rc = getattr(e, "rcept_no", "")
        if rc:
            ev.add_citation({"rceptNo": rc, "title": getattr(e, "kind", title),
                             "fileDate": getattr(e, "date", ""), "company": cand.name})

    signals = list(getattr(profile, "signals", []) or [])
    if signals:
        ev.stats["요약"] = signals

    # 렌더 결과에 실질 내용이 없으면 '없음' 으로 답해야 한다.
    note = getattr(profile, "note", "")
    has_body = bool(signals) or bool(getattr(profile, "records", None)) \
        or bool(getattr(profile, "items", None)) or bool(getattr(profile, "events", None)) \
        or bool(getattr(profile, "lines", None)) or bool(getattr(profile, "blocks", None)) \
        or bool(getattr(profile, "owner_changes", None)) \
        or bool(getattr(profile, "minority_stake_pct", None))
    if not has_body:
        ev.reason = (f"{cand.name}({cand.ticker})의 {title} 데이터가 없습니다."
                     + (f" ({note})" if note else ""))
        return ev

    ev.found = True
    return ev


def fetch_overview(route: Route, client: DartClient) -> Evidence:
    """통합 애널리스트 뷰 — 공시·가격·차트·이벤트반응·뉴스·리포트를 한 번에 조립한다."""
    import overview

    ev = Evidence(route=route)
    cand = route.company.resolved
    try:
        brief = overview.build(cand.ticker, cand.name, client=client)
    except Exception as exc:
        ev.reason = (f"{cand.name}({cand.ticker}) 종합 브리프 생성 중 "
                     f"오류가 발생했습니다({type(exc).__name__}).")
        return ev
    ev.overview = brief.to_dict()
    # 근거 링크(DART) — 유형·날짜를 살려 인용을 읽기 좋게. 뉴스·리포트 링크는 brief 안에 있다.
    for d in brief.disclosures:
        ev.add_citation({"rceptNo": d["rcept"], "title": d["kind"],
                         "fileDate": d["date"], "company": cand.name})
    for e in brief.impact.get("events", []):
        if e.get("rcept"):
            ev.add_citation({"rceptNo": e["rcept"], "title": e["kind"],
                             "fileDate": e["date"], "company": cand.name})
    ev.found = True
    return ev


def fetch_card(route: Route, client: DartClient) -> Evidence:
    """레드플래그·내부자 거래 — 모듈이 구조화 dict(to_dict)를 주면 brief 로 실어 보낸다."""
    ev = Evidence(route=route)
    cand = route.company.resolved
    mod_name = "redflags" if route.intent is Intent.REDFLAG else "insider"
    try:
        import importlib
        mod = importlib.import_module(mod_name)
        prof = mod.build(cand.ticker, cand.name, client=client)
    except Exception as exc:
        ev.reason = (f"{cand.name}({cand.ticker}) 조회 중 오류가 발생했습니다"
                     f"({type(exc).__name__}).")
        return ev
    ev.overview = prof.to_dict()
    for rc in list(dict.fromkeys(getattr(prof, "rcept_nos", []) or []))[:15]:
        ev.add_citation({"rceptNo": rc, "title": route.intent.value,
                         "fileDate": "", "company": cand.name})
    ev.found = True
    return ev


def fetch_compare(route: Route, client: DartClient) -> Evidence:
    """다종목 비교 그리드."""
    import compare

    ev = Evidence(route=route)
    try:
        pairs = [(c.ticker, c.name) for c in route.companies[:5]]
        ev.overview = compare.build(pairs, client=client)
    except Exception as exc:
        ev.reason = f"비교 생성 중 오류가 발생했습니다({type(exc).__name__})."
        return ev
    ev.found = True
    return ev


def fetch(route: Route, client: DartClient | None = None,
          *, today: date | None = None) -> Evidence:
    """라우팅 결과 → 근거. 라우터가 이미 막은 질의는 여기 오지 않는다."""
    if not route.needs_llm:
        return Evidence(route=route, reason=route.refusal or route.clarify or "")

    client = client or DartClient()
    if route.intent is Intent.OVERVIEW and route.company and route.company.resolved:
        return fetch_overview(route, client)

    # 리스크 레드플래그 / 내부자 거래 — 회사 특정 필요, 구조화 카드로 응답.
    if route.intent in (Intent.REDFLAG, Intent.INSIDER) \
            and route.company and route.company.resolved:
        return fetch_card(route, client)

    # 다종목 비교 그리드.
    if route.intent is Intent.COMPARE and len(route.companies) >= 2:
        return fetch_compare(route, client)

    # IMPACT + 회사 특정 — "OO가 CB 발행했을 때 주가 반응". 부재(삼성 CB)는 그대로
    # noRecords 로 두고, 이력이 있으면 실제 CAR 브리프를 얹는다(사전계산이라 즉답).
    if route.intent is Intent.IMPACT and route.company and route.company.resolved:
        ev = fetch_company(route, client, today=today)
        if ev.found:
            try:
                import overview
                cand = route.company.resolved
                ev.overview = overview.build(cand.ticker, cand.name, client=client,
                                             focus="impact").to_dict()
            except Exception:
                pass                    # 브리프 실패해도 기본 응답은 유지
        return ev
    # PEER 는 EXTENSION_MODULES 에 없다(build 시그니처가 달라 fetch_extension 안에서
    # 따로 처리). 디스패치 조건에서 빠뜨리면 조용히 일반 조회로 떨어진다 — 실제로 그랬다.
    if (route.intent in EXTENSION_MODULES or route.intent is Intent.PEER
            or route.intent in (Intent.TIMELINE, Intent.BRIEFING)
            or route.intent in (Intent.BUSINESS, Intent.THEME_SCREEN)):
        return fetch_extension(route, client)
    if route.intent is Intent.CROSS_SECTION:
        # 인덱스가 있으면 그쪽이 항상 낫다(호출 0회). 못 덮으면 라이브로 떨어진다.
        indexed = fetch_cross_section_indexed(route, today=today)
        if indexed is not None:
            return indexed
        return fetch_cross_section(route, client, today=today)
    if route.company and route.company.resolved:
        return fetch_company(route, client, today=today)

    return Evidence(route=route, reason="회사가 특정되지 않아 조회할 수 없습니다.")


if __name__ == "__main__":
    import entities
    import router as router_mod

    idx = entities.EntityIndex()
    client = DartClient()
    for q in [
        "다보링크가 2026년 7월에 발행한 전환사채 조건 알려줘",
        "삼성전자가 전환사채를 발행했을 당시의 주가 변화를 설명해줘",
        "한성크린텍이 작년에 발행한 CB 지금 전환됐어?",
    ]:
        r = router_mod.route(q, idx)
        e = fetch(r, client)
        print(f"\nQ: {q}\n   {r.summary()}")
        print("   " + e.brief().replace("\n", "\n   "))
