"""경로 B 첫 대상 — 사채 옵션 조항(풋/콜) 추출.

## 왜 이게 첫 대상인가

DS005 는 풋옵션·콜옵션을 **주지 않는다**(2026.07.18 원문 대조로 확인). 그런데 둘 다
CB 분석의 1차 지표다:

- **풋옵션(조기상환청구권)** — 투자자가 원금을 돌려받을 수 있는 시점. 이게 언제 열리느냐가
  오버행 압력의 실질적 시작점이다. 만기보다 풋 개시일이 중요하다.
- **콜옵션(매도청구권)** — 발행사·최대주주가 사채를 되사올 수 있는 권리. **한도 비율(%)이
  핵심 지표**다. 최대주주가 사재 출연 없이 지분을 늘리는 통로로 쓰인다는 지적이 오래됐고,
  그래서 비율 자체가 지배구조 시그널로 읽힌다.

## 왜 규칙만으로 안 되는가 (= 왜 LLM 이 필요한가)

표본 4건 실측 — 같은 조항인데 용어가 제각각이다:

    다보링크  "콜옵션" 0회 / "매도청구권" 17회
    그래피    "콜옵션" 7회 / "매도청구권" 27회
    라이콤    "콜옵션" 0회 / "매도청구권" 77회

위치도 다르다. 다보링크는 `23. 기타 투자판단에 참고할 사항` 자유기재란 안에, 그래피는
`9-1. 옵션에 관한 사항` 절에 있다. 기획서 난제 #2(표현 비표준)·#4(문서 간 분산)가
그대로 나타나는 자리다.

## 그래서 2단 구조

1. **구간 추출 (규칙, 결정적)** — 앵커로 옵션 조항 근처만 잘라낸다. LLM 없이 동작하고
   지금 검증 가능하다. 원문 전량(1~2만자)을 모델에 넣지 않아 비용·지연을 아낀다.
2. **구조화 (LLM, HyperCLOVA X)** — 잘라낸 구간을 스키마로 채운다.

이 분리 덕에 모델 없이도 1단은 지금 회귀 테스트할 수 있고, 2단이 실패해도 원문 근거는
사용자에게 그대로 보여줄 수 있다(근거 링크 + 원문 대조 = 검증 가능한 도구 포지셔닝).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

import document
import llm as llm_mod

# 풋·콜 조항이 등장하는 표현들. 하나만 믿으면 안 되는 게 실측으로 드러났다.
PUT_ANCHORS = ("조기상환청구권", "Put Option", "풋옵션", "조기상환율", "조기상환지급기일")
CALL_ANCHORS = ("매도청구권", "Call Option", "콜옵션")
SECTION_ANCHORS = ("옵션에 관한 사항", "기타 투자판단에 참고할 사항")

ALL_ANCHORS = PUT_ANCHORS + CALL_ANCHORS + SECTION_ANCHORS


@dataclass
class OptionEvidence:
    """1단 결과 — 규칙으로 잘라낸 근거 구간."""
    rcept_no: str
    text: str
    put_hits: int = 0
    call_hits: int = 0
    anchors_found: list[str] = field(default_factory=list)

    @property
    def has_put(self) -> bool:
        return self.put_hits > 0

    @property
    def has_call(self) -> bool:
        return self.call_hits > 0


def collect_evidence(rcept_no: str, *, max_chars: int = 6000) -> OptionEvidence:
    """1단 — 원문에서 옵션 조항 구간만 잘라낸다. LLM 불필요."""
    plain = document.fetch_plain(rcept_no)
    text = document.extract(plain, ALL_ANCHORS, max_chars=max_chars)
    found = [a for a in ALL_ANCHORS if a in plain]
    return OptionEvidence(
        rcept_no=rcept_no,
        text=text,
        put_hits=sum(plain.count(a) for a in PUT_ANCHORS),
        call_hits=sum(plain.count(a) for a in CALL_ANCHORS),
        anchors_found=found,
    )


# --------------------------------------------------------------------- 2단: 구조화

SCHEMA_HINT = """{
  "put": {
    "exists": true/false,
    "firstExerciseDate": "YYYY-MM-DD 또는 null",
    "intervalMonths": 숫자 또는 null,
    "redemptionRatePct": 숫자 또는 null,
    "note": "특이 조건 한 줄 또는 null"
  },
  "call": {
    "exists": true/false,
    "limitPct": 숫자 또는 null,
    "exerciseStart": "YYYY-MM-DD 또는 null",
    "exerciseEnd": "YYYY-MM-DD 또는 null",
    "holder": "행사 주체(발행사/최대주주 등) 또는 null",
    "note": "특이 조건 한 줄 또는 null"
  }
}"""

SYSTEM = """너는 한국 기업 공시의 사채 발행 조건을 읽는 분석 보조 도구다.

규칙:
- 주어진 원문에 **명시된 사실만** 추출한다. 추론하거나 관행으로 메우지 않는다.
- 원문에 없으면 반드시 null 을 넣는다. 그럴듯한 값을 지어내지 않는다.
- 조항이 아예 없으면 exists 를 false 로 한다. 조항은 있는데 세부값이 없으면
  exists 는 true, 해당 필드만 null 이다. 이 둘을 혼동하지 마라.
- 설명 문장 없이 JSON 객체만 출력한다."""

USER_TEMPLATE = """다음은 전환사채 발행결정 공시 원문의 옵션 조항 부분이다.

`limitPct` 는 **콜옵션(매도청구권)으로 되사올 수 있는 사채의 총 한도 비율(%)** 이다.
원문의 표현은 회사마다 다르다 — 기준 금액을 "전자등록총액", "발행총액", "권면총액",
"사채총액" 등으로 부르고, "OO%를 총 한도로" 같은 형태로 쓴다.
**특정 표현을 기대하지 말고 의미로 판단하라.** 한도가 명시되지 않았으면 null 이다.

--- 원문 시작 ---
{evidence}
--- 원문 끝 ---

아래 형식의 JSON 으로만 답하라:
{schema}"""


def structure(evidence: OptionEvidence, *, backend: str | None = None) -> dict:
    """2단 — 잘라낸 구간을 스키마로 채운다. HyperCLOVA X 사용."""
    if not evidence.text.strip():
        return {"put": {"exists": False}, "call": {"exists": False},
                "_note": "옵션 조항 구간을 찾지 못했다"}

    model = llm_mod.get_llm(backend)
    data = llm_mod.complete_json(model, [
        llm_mod.Message("system", SYSTEM),
        llm_mod.Message("user", USER_TEMPLATE.format(
            evidence=evidence.text, schema=SCHEMA_HINT)),
    ], temperature=0.0)

    # 규칙 신호와 LLM 결론이 어긋나면 그대로 두되 표시한다. 조용히 덮어쓰면
    # 어느 쪽이 틀렸는지 영영 모른다 — 골드셋 없이 회귀를 잡는 유일한 단서다.
    warnings = []
    for kind, has_hits in (("put", evidence.has_put), ("call", evidence.has_call)):
        claimed = bool((data.get(kind) or {}).get("exists"))
        if has_hits and not claimed:
            warnings.append(f"{kind}: 원문에 앵커가 있는데 LLM 은 부재로 판단")
        if claimed and not has_hits:
            warnings.append(f"{kind}: 원문 앵커가 없는데 LLM 은 존재로 판단 — 환각 의심")
    if warnings:
        data["_warnings"] = warnings

    data["_evidenceChars"] = len(evidence.text)
    data["_rceptNo"] = evidence.rcept_no
    return data


def extract_options(rcept_no: str, *, backend: str | None = None) -> dict:
    return structure(collect_evidence(rcept_no), backend=backend)


# --------------------------------------------------------------------- 점검용

def audit(rcept_nos: list[str]) -> None:
    """1단만 돌려 앵커 적중과 구간 크기를 본다. LLM 키 없이 실행 가능."""
    print(f"{'rcept_no':<18}{'put':>5}{'call':>6}{'구간':>8}  앵커")
    print("-" * 78)
    for rc in rcept_nos:
        try:
            ev = collect_evidence(rc)
        except Exception as exc:
            print(f"{rc:<18}  실패: {type(exc).__name__}: {exc}")
            continue
        anchors = ", ".join(ev.anchors_found[:4])
        print(f"{rc:<18}{ev.put_hits:>5}{ev.call_hits:>6}{len(ev.text):>8}  {anchors}")


if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    if not args:
        args = ["20260716000759", "20260713000436", "20260709000563", "20260708000402"]
    audit(args)
