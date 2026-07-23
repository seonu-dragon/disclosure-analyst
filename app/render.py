"""근거 → 자연어 답변. **결정적 렌더러, LLM 불필요.**

## 왜 LLM 없이 만드는가

HCX 키를 기다리는 동안의 임시방편이 아니라 **영구 자산**이다:

1. **폴백 경로** — 평가는 우리가 띄운 API 서버를 때린다. HCX 가 느리거나 죽으면 그 문항은
   0점이다. 근거는 이미 정형화돼 있으니, 모델 없이도 답할 수 있어야 한다.
   폴백이 있다는 것 자체가 점수다.
2. **근거 완결성 검증** — 여기서 못 만드는 문장은 **HCX 를 붙여도 못 만든다**.
   답이 안 나오면 모델 탓이 아니라 수집 계층이 빈 것이다. 그 구분을 지금 해둔다.
3. **베이스라인** — 하네스에 처음으로 실제 점수가 찍힌다. HCX 를 얹었을 때 얼마나
   나아졌는지 말하려면 비교 대상이 필요하다.

## LLM 이 붙으면 무엇이 달라지는가

이 렌더러는 **사실을 문장으로 옮기는 일만** 한다. 그건 원래 LLM 이 할 일도 아니다
(숫자를 만들면 안 되니까). HCX 가 더하는 것은:

- 질의 의도에 맞춘 서술 구성 (묻지 않은 것을 빼는 판단)
- 자유서술 필드 해석 (옵션 조항 원문 → 조건 요약)
- 멀티턴 대화, 되묻기 문장의 자연스러움

즉 HCX 는 이 출력을 **대체하지 않고 다듬는다.** 그래서 나중에 교체 비용이 없다.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from retrieval import Evidence
from router import Intent


def _won(v) -> str:
    """금액을 읽기 쉬운 한국어 단위로. 1,234,000,000 → '12억 3,400만원'"""
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return str(v)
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


@dataclass
class Answer:
    text: str
    citations: list = field(default_factory=list)
    backend: str = "deterministic"
    # 응답의 '태도'를 구조화해 함께 내보낸다. 채점이 한국어 문자열 매칭에 의존하면
    # 문구를 조금만 바꿔도 오판한다 — 실제로 "판단은 제공하지 않습니다" 가
    # 마커 "판단하지 않" 과 안 맞아 **거절했는데 거절 안 했다고 채점**됐다.
    refused: bool = False           # 범위 밖 요구를 거절함
    clarifying: bool = False        # 되묻는 중
    no_records: bool = False        # 조회는 됐고 결과가 0건
    brief: dict | None = None       # 통합 애널리스트 뷰(구조화). 채점 계약 밖의 부가 필드.

    def as_dict(self) -> dict:
        out = {
            "answer": self.text,
            "citations": [c.url for c in self.citations],
            "sources": [str(c) for c in self.citations],
            "backend": self.backend,
            "refused": self.refused,
            "clarifying": self.clarifying,
            "noRecords": self.no_records,
        }
        if self.brief is not None:
            out["brief"] = self.brief
        return out


# --------------------------------------------------------------------- 이벤트 서술

def describe_event(ev: dict) -> list[str]:
    """정형화된 이벤트 하나 → 문장들. 있는 사실만 쓰고, 없으면 없다고 쓴다."""
    v, absent, kind = ev["values"], ev["absent"], ev["eventKind"]
    rcept = ev["raw"].get("rcept_no", "")
    lines: list[str] = []

    head = f"[{kind}]"
    if "roundNo" in v:
        head += f" 제{int(v['roundNo'])}회차"
    if "amount" in v:
        head += f" 발행총액 {_won(v['amount'])}"
    if "contractAmount" in v:
        head += f" 계약금액 {_won(v['contractAmount'])}"
    lines.append(head)

    # 사채 조건
    if "convPrice" in v:
        s = f"전환가액 {int(v['convPrice']):,}원"
        if "dilutionPct" in v:
            s += f", 전환 시 기발행주식 대비 {v['dilutionPct']}% 희석"
        lines.append(s)
    if "exercisePrice" in v:
        s = f"행사가액 {int(v['exercisePrice']):,}원"
        if "separableType" in v:
            s += f" ({v['separableType']})"
        lines.append(s)
    if "exchangePrice" in v:
        s = f"교환가액 {int(v['exchangePrice']):,}원"
        if "exchangeTarget" in v:
            s += f", 교환대상 {v['exchangeTarget']}"
        lines.append(s)

    # 리픽싱 — 부재도 사실이다.
    if "refixFloor" in v:
        s = f"시가하락 시 조정 하한 {int(v['refixFloor']):,}원"
        if "refixFloorPct" in v:
            s += f" (전환가 대비 {v['refixFloorPct']}%)"
        lines.append(s)
    elif "refixFloor" in absent:
        lines.append("시가하락에 따른 전환가액 조정(리픽싱) 조항 없음")

    if "couponPct" in v or "ytmPct" in v:
        lines.append(f"표면이자율 {v.get('couponPct', '-')}% / 만기이자율 {v.get('ytmPct', '-')}%")
    for a, b, label in (("convStart", "convEnd", "전환청구기간"),
                        ("exerciseStart", "exerciseEnd", "행사기간"),
                        ("exchangeStart", "exchangeEnd", "교환청구기간")):
        if a in v and b in v:
            lines.append(f"{label} {v[a]} ~ {v[b]}")

    # 자금 사용
    if "fundingMix" in v:
        mix = ", ".join(f"{k} {p}%" for k, p in v["fundingMix"].items())
        lines.append(f"조달자금 용도: {mix} (총 {_won(v.get('fundingTotal', 0))})")

    # 증자
    if "method" in v and kind in ("유상증자", "무상증자", "유무상증자"):
        lines.append(f"증자 방식: {v['method']}")
    if "sharesPerShare" in v:
        lines.append(f"1주당 신주배정 {v['sharesPerShare']}주")
    if "newShares" in v and "dilutionPct" in v and kind.endswith("증자"):
        lines.append(f"신주 {int(v['newShares']):,}주 (기발행 대비 {v['dilutionPct']}%)")

    # 자사주
    if "sharesPlanned" in v:
        s = f"취득예정 {int(v['sharesPlanned']):,}주"
        if "amountPlanned" in v:
            s += f" / {_won(v['amountPlanned'])}"
        lines.append(s)
    if "disposalShares" in v:
        s = f"처분예정 {int(v['disposalShares']):,}주"
        if "disposalAmount" in v:
            s += f" / {_won(v['disposalAmount'])}"
        lines.append(s)
    if "purpose" in v:
        lines.append(f"목적: {v['purpose']}")
    if "contractPurpose" in v:
        lines.append(f"계약 목적: {v['contractPurpose']}")
    if "cancelPurpose" in v:
        lines.append(f"해지 목적: {v['cancelPurpose']}")

    # 합병·분할
    if "counterparty" in v:
        s = f"상대회사 {v['counterparty']}"
        if "counterpartyRelation" in v:
            s += f" (관계: {v['counterpartyRelation']})"
        lines.append(s)
    if "mergeType" in v:
        lines.append(f"합병 형태: {v['mergeType']}")
    if "externalValuation" in v:
        lines.append(f"외부평가 여부: {v['externalValuation']}")
    if "newCoName" in v:
        s = f"분할신설회사 {v['newCoName']}"
        if "newCoBusiness" in v:
            s += f" ({v['newCoBusiness']})"
        lines.append(s)
    if "shareholderAllocation" in v:
        lines.append("기존 주주 신주배정: "
                     + ("있음(인적분할 형태)" if v["shareholderAllocation"] else "없음(물적분할 형태)"))
    if "splitRatioPct" in v:
        lines.append(f"분할비율 {v['splitRatioPct']}%")

    # 일정
    for key, label in (("paymentDate", "납입일"), ("boardDate", "이사회 결의일"),
                       ("mergeDate", "합병기일"), ("splitDate", "분할기일"),
                       ("contractStart", "계약 시작일"), ("cancelDate", "해지일")):
        if key in v:
            lines.append(f"{label} {v[key]}")

    if rcept:
        lines.append(f"근거: https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept}")
    return lines


def describe_chain(ch) -> list[str]:
    lines = [f"[이벤트 경과] {len(ch.events)}건"
             + (f", 제{','.join(map(str, ch.rounds))}회차" if ch.rounds else "")]
    for e in sorted(ch.events, key=lambda x: x.date):
        lines.append(f"  {e.date} {e.stage} — {e.title}")
    for r in ch.open_risks:
        lines.append(f"  ▶ {r}")
    return lines


# --------------------------------------------------------------------- 진입점

def render(ev: Evidence) -> Answer:
    route = ev.route

    # 라우터가 막은 질의 — 거절·되묻기 문장을 그대로 쓴다.
    if route.refusal:
        return Answer(route.refusal, refused=True)
    if route.clarify:
        return Answer(route.clarify, clarifying=True)

    # 부재 — "없다" 는 것도 답이다. 근거(조회 조건)를 함께 밝힌다.
    if not ev.found:
        return Answer(ev.reason or "조회 결과가 없습니다.", no_records=True)

    # 통합 애널리스트 뷰 — 텍스트 요약(채점용)은 그대로 두고 구조화 brief 를 함께 싣는다.
    if getattr(ev, "overview", None):
        return Answer(ev.overview.get("text", ""), citations=ev.citations,
                      brief=ev.overview)

    parts: list[str] = []
    company = route.company.resolved if route.company and route.company.resolved else None
    if company:
        parts.append(f"{company.name}({company.ticker}) 조회 결과입니다.")

    # 임팩트 질의는 "주가가 어떻게 반응했나" 를 묻는다. 주가 반응(시장조정 초과수익률)은
    # 사전계산 인덱스에서 비교군 블록에 얹는다 — 계산 불가한 건은 블록이 그 사실을 밝힌다.
    # (아래 impact.comparable_block 이 CAR 포함 여부까지 책임진다.)

    if ev.multi_tranche and len(ev.events) > 1:
        parts.append("※ 서로 다른 발행 건이 포함돼 있습니다. 아래 접수번호로 구분해 주세요.")

    # 확장기능은 모듈이 자체 렌더를 갖고 있다. 그대로 싣되 요약 신호를 앞에 올린다.
    if ev.sections:
        for k, val in ev.stats.items():
            if k == "요약" and isinstance(val, list):
                parts.append("[요약]")
                parts.extend(f"  ▶ {s}" for s in val)
        for title, text in ev.sections:
            parts.append("")
            parts.append(text)
        return Answer("\n".join(parts).strip(), citations=ev.citations)

    if route.intent is Intent.CROSS_SECTION and ev.stats:
        parts.append("[집계]")
        for k, val in ev.stats.items():
            parts.append(f"  {k}: {val}")

    # 다건 선별 — 질의에 기간이 없으면 3년치가 모두 걸린다. 전부 나열하면
    # 사용자가 어느 건을 물었는지와 무관한 정보가 쏟아지고, 다른 회차의 수치가 섞여
    # 오해를 부른다(L2-funding-02). **최신 건을 앞세우고 나머지는 요약**한다.
    #
    # 이상적으로는 "어느 건을 말씀하시는지" 되묻는 게 맞고 그건 LLM 의 일이다.
    # 여기서는 규칙으로 할 수 있는 만큼만 한다 — 최신 우선 + 나머지 축약.
    def _sort_key(e: dict):
        """정렬 키.

        ⚠️ `boardDate`("2026-07-16")와 `rcept_no`("20240618000385")를 그대로 섞어
        문자열 비교하면 **순서가 깨진다** — 4번째 문자가 '-'(0x2D) vs '0'(0x30)이라
        하이픈이 있는 쪽이 항상 작게 나온다. 실제로 내용 없는 건이 최신으로 올라왔다.
        접수번호를 날짜 문자열로 정규화해 형식을 맞춘다.

        2차 키로 **값의 개수**를 쓴다 — 같은 날이면 내용이 알찬 건을 앞세운다.
        """
        rc = str(e["raw"].get("rcept_no", ""))
        rc_date = f"{rc[:4]}-{rc[4:6]}-{rc[6:8]}" if len(rc) >= 8 and rc[:8].isdigit() else ""
        when = str(e["values"].get("boardDate") or rc_date or "")
        return (when, len(e["values"]))

    events = sorted(ev.events, key=_sort_key, reverse=True)
    show, rest = events[:2], events[2:]

    if len(events) > 1 and not route.period:
        parts.append(f"※ 기간을 지정하지 않아 최근 {len(events)}건이 조회됐습니다. "
                     f"아래는 최신 {len(show)}건이며, 특정 건을 보려면 시기나 회차를 "
                     f"함께 말씀해 주세요.")

    for e in show:
        parts.append("")
        parts.extend(describe_event(e))

    if rest:
        parts.append("")
        parts.append(f"[그 외 {len(rest)}건 요약]")
        for e in rest[:6]:
            v = e["values"]
            bits = [e["eventKind"]]
            if "roundNo" in v:
                bits.append(f"제{int(v['roundNo'])}회차")
            if "boardDate" in v:
                bits.append(v["boardDate"])
            if "amount" in v:
                bits.append(_won(v["amount"]))
            if "dilutionPct" in v:
                bits.append(f"희석 {v['dilutionPct']}%")
            parts.append("  " + " · ".join(bits))

    for ch in ev.chains[:2]:
        parts.append("")
        parts.extend(describe_chain(ch))

    # 정형 이벤트가 없으면 공시 목록이라도 준다(제목만 있어도 '있다' 는 사실).
    if not ev.events and not ev.chains and ev.disclosures:
        parts.append("")
        parts.append(f"[공시 {len(ev.disclosures)}건]")
        for d in ev.disclosures[:10]:
            parts.append(f"  {d['fileDate']} {d['title']}")

    # ② 임팩트 리포트 — 유사 조건 비교군 + 회사 과거 동일 이벤트 + 사전계산 CAR.
    if route.intent is Intent.IMPACT and ev.events:
        block = ""
        try:
            import impact
            tk = company.ticker if company else ""
            block = impact.comparable_block(ev.events, ticker=tk)
        except Exception as exc:
            # 비교군 실패를 조용히 삼키면 임팩트 질의가 조건 나열로 강등된 이유를
            # 아무도 모른다 — 로그에는 남긴다.
            print(f"[render] impact 비교군 생성 실패: {type(exc).__name__}: {exc}")
        if block:
            parts.append("")
            parts.append(block)
        if "초과수익률" not in (block or ""):
            parts.append("")
            parts.append("※ 이 공시의 주가 반응(초과수익률)은 현재 계산할 수 없어 "
                         "포함하지 않았습니다. 0% 가 아니라 '미산출' 입니다.")

    text = "\n".join(parts).strip()

    # 내용 없는 답 방지 — 회사 헤더 한 줄만 남으면 '조회는 됐는데 답이 없는' 애매한
    # 출력이 된다(부재도 아니고 답도 아님). 무엇이 비었는지 정직하게 말한다.
    only_header = (company and text == f"{company.name}({company.ticker}) 조회 결과입니다.")
    if only_header or not text:
        base = f"{company.name}({company.ticker})" if company else "요청하신 항목"
        text = (f"{base}에 대해 해당 유형의 정형 데이터를 찾지 못했습니다. "
                f"공시 유형이나 기간을 함께 말씀해 주시면 다시 조회하겠습니다.")

    # 인용 보정 — 수치가 담긴 이벤트를 보여주면서 citations 가 비면 '근거 없는 수치' 가
    # 된다(must_cite 계약 위반). 이벤트의 접수번호로 DART 원문 링크를 복원한다.
    citations = list(ev.citations)
    if not citations and (ev.events or ev.chains):
        citations = _citations_from_events(ev.events)

    return Answer(text, citations=citations)


class _Rcept:
    """접수번호만으로 만든 최소 인용 — Citation 과 같은 인터페이스(url·str)."""

    def __init__(self, rcept_no: str, label: str):
        self.url = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"
        self._label = label

    def __str__(self) -> str:
        return f"{self._label} {self.url}"


def _citations_from_events(events: list) -> list:
    out, seen = [], set()
    for e in events or []:
        rc = str((e.get("raw") or {}).get("rcept_no", ""))
        if rc and rc not in seen:
            seen.add(rc)
            out.append(_Rcept(rc, e.get("eventKind", "공시")))
    return out


_BOOT_LOCK = threading.Lock()


def answer(query: str) -> dict:
    """하네스가 물리는 진입점. `--answer render:answer`"""
    import entities
    import retrieval
    import router as router_mod
    from dart_client import DartClient

    global _INDEX, _CLIENT
    # 워밍업이 실패한 채 서빙에 들어오면 첫 동시 요청들이 EntityIndex/DartClient 를
    # 중복 생성하며 경쟁한다 — 초기화는 한 번만.
    with _BOOT_LOCK:
        try:
            _INDEX
        except NameError:
            _INDEX = entities.EntityIndex()
            _CLIENT = DartClient()

    route = router_mod.route(query, _INDEX)
    ev = retrieval.fetch(route, _CLIENT)
    return render(ev).as_dict()


if __name__ == "__main__":
    import sys
    q = " ".join(sys.argv[1:]) or "다보링크가 2026년 7월에 발행한 전환사채 조건 알려줘"
    out = answer(q)
    print(f"Q: {q}\n")
    print(out["answer"])
    print(f"\n인용 {len(out['citations'])}건")
