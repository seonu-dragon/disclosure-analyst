"""기능 ① 커버리지 브리핑 — "판단이 필요한 공시만" 골라낸다.

기획서: 중요도 = 공시 유형 가중치 × 규모(시총 대비) × 과거 유사 공시 평균 주가 반응.

**세 번째 항(주가 반응)은 현재 계산할 수 없다.** 레이어2 가 없고, 주가 데이터 확보 자체가
외부 수집 허용 여부(08.06 확인)에 걸려 있다. 그래서 지금은 두 항으로 점수를 내고,
**빠진 항이 무엇인지 점수 옆에 명시**한다 — 완전한 척하는 점수가 제일 위험하다.

규모 항의 대용치로 **희석률**을 쓴다. 시가총액을 못 구해도 `dilutionPct` 는 DS005 가
직접 주고(기발행주식 대비 %), 증자·사채 이벤트에서는 이게 곧 주주 관점의 충격 크기다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, timedelta

import index_store

# 공시 유형 가중치. 애널리스트가 "열어봐야 하는" 정도.
TYPE_WEIGHT = {
    "유상증자": 1.0,
    "전환사채": 0.95,
    "신주인수권부사채": 0.9,
    "교환사채": 0.6,          # 발행사 희석이 없다 → 주주 충격이 작다
    "합병": 1.0,
    "분할": 0.95,
    "감자": 1.0,
    "자기주식 취득": 0.6,      # 통상 호재 방향이라 긴급도는 낮다
    "자기주식 처분": 0.7,
    "자기주식 신탁계약 체결": 0.5,
    "자기주식 신탁계약 해지": 0.65,
    "무상증자": 0.4,
    "유무상증자": 0.7,
}
DEFAULT_WEIGHT = 0.3

# 희석률이 **주주 충격**을 뜻하는 유형. 여기 없는 유형에 희석률을 곱하면 안 된다.
#
# 무상증자가 대표적인 함정이다. 1:1 무상증자는 발행주식이 두 배가 되니 희석률이 99.7% 로
# 찍히지만, 모든 주주가 지분율대로 신주를 받으므로 **경제적 희석이 아니다**(주식분할에 가깝다).
# 이걸 그대로 규모 점수에 넣으면 무상증자가 브리핑 최상단을 차지한다.
DILUTIVE_KINDS = {"유상증자", "유무상증자", "전환사채", "신주인수권부사채", "감자"}


# 리스크성 수시공시 — 제목만으로 긴급도가 갈리는 유형. 브리핑의 1급 대상이다.
# (자본조달만 보던 인덱스로는 안 잡혔다. 짧은 창 벌크 스캔으로 합류시킨다.)
#   가중치는 자본조달 최고치(≈1.0)를 넘겨 **존속 위협이 항상 상단**에 오게 한다.
RISK_TITLE_WEIGHT = [
    ("회생절차", 1.45, "존속 위협 — 회생절차"),
    ("부도발생", 1.45, "존속 위협 — 부도"),
    ("파산", 1.45, "존속 위협 — 파산"),
    ("상장폐지", 1.40, "상장 위협 — 상장폐지 관련"),
    ("해산사유", 1.35, "존속 위협 — 해산사유"),
    ("감사의견거절", 1.35, "감사 비적정 — 의견거절"),
    ("횡령", 1.30, "횡령·배임 발생"),
    ("배임", 1.30, "횡령·배임 발생"),
    # '거래정지' 는 뺐다 — 대부분 주식병합·분할·전자등록에 따른 **정기적 기술 정지**라
    # 노이즈가 크다. 상장폐지에 따른 정지는 '상장폐지' 키워드가 이미 잡는다(실측 확인).
    ("영업정지", 1.20, "영업 타격 — 영업정지"),
    ("채권은행", 1.15, "채권은행 관리절차"),
    ("불성실공시", 0.95, "공시 신뢰성 — 불성실공시"),
    ("소송등의제기", 0.90, "소송 제기"),
    ("신주발행금지", 0.95, "자본조달 제동 — 가처분"),
]


def _risk_title_hit(title: str) -> tuple[float, str] | None:
    for key, weight, label in RISK_TITLE_WEIGHT:
        if key in title:
            return weight, label
    return None


def _size_score(dilution_pct: float | None) -> float:
    if dilution_pct is None:
        return 0.4                     # 알 수 없음 — 중립보다 약간 낮게
    if dilution_pct >= 20:
        return 1.0
    if dilution_pct >= 10:
        return 0.8
    if dilution_pct >= 5:
        return 0.6
    return 0.3


@dataclass
class BriefItem:
    rcept_no: str
    ticker: str
    company: str
    event_kind: str
    file_date: str
    score: float
    reasons: list[str] = field(default_factory=list)
    values: dict = field(default_factory=dict)

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    def line(self) -> str:
        kind = self.event_kind
        rt = self.values.get("riskTitle")
        if rt:                     # 리스크 공시는 실제 제목을 보여준다
            kind = rt[:40]
        head = f"{self.score:4.2f}  {self.company}({self.ticker}) {kind}"
        why = " · ".join(self.reasons)
        return f"{head}\n        {why}\n        {self.url}"


def score_event(row: dict) -> BriefItem:
    kind = row["event_kind"]
    values = row["values"]
    weight = TYPE_WEIGHT.get(kind, DEFAULT_WEIGHT)
    dilution = row.get("dilution_pct")
    dilutive = kind in DILUTIVE_KINDS

    size = _size_score(dilution) if dilutive else 0.5
    score = weight * size
    reasons: list[str] = [f"유형 가중치 {weight:.2f}"]
    if not dilutive:
        if dilution is not None:
            # 숫자는 보여주되 점수에는 안 넣는다는 걸 분명히 한다.
            reasons.append(f"발행주식 증가 {dilution:.1f}% (지분비례 배정 — 희석 아님)")
    elif dilution is not None:
        reasons.append(f"희석률 {dilution:.2f}%")
    else:
        reasons.append("희석률 미상")

    # 가산 요인 — 조건 자체가 신호인 것들.
    if row.get("has_refix") == 1:
        score += 0.10
        floor_pct = values.get("refixFloorPct")
        reasons.append(f"리픽싱 있음" + (f"(하한 {floor_pct}%)" if floor_pct else ""))
    if values.get("fundingMix", {}).get("채무상환자금"):
        score += 0.10
        reasons.append(f"채무상환 비중 {values['fundingMix']['채무상환자금']}%")
    if values.get("counterpartyRelation"):
        score += 0.05
        reasons.append(f"상대회사 관계: {values['counterpartyRelation']}")
    if values.get("shareholderAllocation") is False:
        score += 0.10
        reasons.append("물적분할 형태(기존 주주 신주배정 없음)")
    if values.get("externalValuation") in ("미해당", "아니오"):
        score += 0.05
        reasons.append("외부평가 미실시")

    return BriefItem(
        rcept_no=row["rcept_no"], ticker=row["ticker"], company=row["company"],
        event_kind=kind, file_date=row["file_date"],
        score=round(min(score, 1.5), 3), reasons=reasons, values=values,
    )


def _risk_items(begin: date, end: date, tickers: set[str] | None,
                client) -> list[BriefItem]:
    """짧은 창 벌크 스캔으로 리스크성 수시공시(회생·부도·영업정지·소송 등)를 모은다.

    인덱스(자본조달)로는 안 잡히지만 브리핑의 1급 대상이다. 창이 짧아(브리핑은 3~7일)
    벌크 스캔이 싸다 — 3일 ≈ 1,400건·4초로 확인됐다(크로스섹션의 2년 스캔과는 다르다).
    """
    rows, _ = client.list_disclosures(begin, end, corp_cls=("K", "Y"))
    seen: set[str] = set()
    out: list[BriefItem] = []
    for r in rows:
        if tickers and r["ticker"] not in tickers:
            continue
        hit = _risk_title_hit(r["title"])
        if not hit or r["rceptNo"] in seen:
            continue
        seen.add(r["rceptNo"])
        weight, label = hit
        corrected = "정정" in r["title"]
        out.append(BriefItem(
            rcept_no=r["rceptNo"], ticker=r["ticker"], company=r["company"],
            event_kind="리스크 공시", file_date=r["fileDate"],
            score=round(weight - (0.1 if corrected else 0), 3),
            reasons=[label] + (["[정정]"] if corrected else []),
            values={"riskTitle": r["title"]}))
    return out


def brief(tickers: list[str] | None = None, *, days: int = 3,
          end: date | None = None, min_score: float = 0.35,
          limit: int = 20, client=None, include_risk: bool = True) -> dict:
    """등록 종목군(없으면 전체)의 최근 공시 중 판단이 필요한 것만.

    자본조달은 인덱스에서(API 0회), 리스크성 수시공시(회생·부도·영업정지·소송)는
    짧은 창 벌크 스캔에서 모아 합친다. 리스크 스캔은 `client` 가 있고 `include_risk`
    일 때만 돈다 — 실패해도 인덱스 브리핑은 그대로 나간다(부분 실패 허용).
    """
    conn = index_store.connect()
    end = end or date.today()
    begin = end - timedelta(days=days)

    rows = index_store.query_events(
        conn, begin=begin.isoformat(), end=end.isoformat(), limit=2000)
    want = {t.zfill(6) for t in tickers} if tickers else None
    if want:
        rows = [r for r in rows if r["ticker"] in want]

    items = [score_event(r) for r in rows]
    items = [i for i in items if i.score >= min_score]

    risk_count = 0
    if include_risk and client is not None:
        try:
            risk = _risk_items(begin, end, want, client)
            risk_count = len(risk)
            items.extend(risk)          # 리스크는 min_score 필터를 거치지 않는다(항상 상단)
        except Exception:
            pass                        # 벌크 스캔 실패는 인덱스 브리핑을 막지 않는다

    items.sort(key=lambda i: (-i.score, i.file_date))

    # 수집 결손을 브리핑에도 그대로 노출한다. 조용히 빠진 날은 "공시 없음" 으로 보인다.
    ingested = {r["day"] for r in conn.execute("SELECT day FROM ingest_log")}
    span = [d for d in (begin + timedelta(n) for n in range((end - begin).days + 1))
            if d.weekday() < 5]
    missing = [d.isoformat() for d in span if d.isoformat() not in ingested]

    return {
        "기간": f"{begin} ~ {end}",
        "대상": f"{len(tickers)}종목" if tickers else "전체",
        "검토 대상 이벤트": len(rows) + risk_count,
        "리스크 공시": risk_count,
        "브리핑 선별": len(items),
        "items": items[:limit],
        "미수집일": missing,
        "_점수한계": ("점수는 '유형 가중치 × 희석률' + 리스크성 공시(회생·부도·영업정지·"
                    "소송 등) 가산으로 냅니다. 기획서의 세 번째 항(과거 유사 공시의 "
                    "평균 주가 반응)은 레이어2 미구현으로 빠져 있습니다."),
    }


def render_brief(result: dict) -> str:
    lines = [f"[커버리지 브리핑] {result['기간']} · {result['대상']}",
             f"이벤트 {result['검토 대상 이벤트']}건 중 {result['브리핑 선별']}건 선별"]
    if result["미수집일"]:
        lines.append(f"※ 미수집일 {len(result['미수집일'])}일: {', '.join(result['미수집일'][:5])}"
                     + (" 외" if len(result["미수집일"]) > 5 else ""))
    lines.append("")
    for it in result["items"]:
        lines.append(it.line())
    lines.append("")
    lines.append(result["_점수한계"])
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--end")
    ap.add_argument("--tickers", help="쉼표 구분 6자리 코드")
    ap.add_argument("--min-score", type=float, default=0.35)
    args = ap.parse_args()

    tickers = args.tickers.split(",") if args.tickers else None
    end = date.fromisoformat(args.end) if args.end else date(2026, 7, 16)
    print(render_brief(brief(tickers, days=args.days, end=end, min_score=args.min_score)))
