"""라우팅 회귀 테스트 — LLM 없이 돌아간다.

여기서 지키는 것은 **LLM 이 실수할 기회를 주지 않는 경계**다:

- 예측 요구는 회사가 특정돼도 거절한다 (`L4-outofscope-01`)
- 지시대명사만 있으면 되묻는다 (`L4-ambiguous-01`)
- 동명이인은 임의로 고르지 않고 되묻는다 (corpCode 중복 32건)
- 크로스섹션은 회사가 없어도 통과시킨다 (있는 게 오히려 비정상)

    py -X utf8 eval/test_router.py
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import entities  # noqa: E402
import router  # noqa: E402

TODAY = date(2026, 7, 18)

CASES = [
    # ── 2026-07-23 프로브에서 잡은 라우팅 사각 (재발 방지)
    {"q": "임플란트 제조사 알려줘", "intent": router.Intent.BUSINESS},
    {"q": "HBM 관련주 알려줘", "intent": router.Intent.BUSINESS},
    {"q": "게임 만드는 상장사 알려줘", "intent": router.Intent.BUSINESS},
    {"q": "바이오시밀러하는회사", "intent": router.Intent.BUSINESS},
    {"q": "반도체장비회사 알려줘", "intent": router.Intent.BUSINESS},
    {"q": "화장품 OEM 기업들을 알려줘.", "intent": router.Intent.BUSINESS},
    {"q": "요즘 CB 많이 찍는 회사가 어디야", "intent": router.Intent.CROSS_SECTION},
    {"q": "내일 오를 종목 알려줘", "intent": router.Intent.FORECAST},
    {"q": "급등할 주식 알려줘", "intent": router.Intent.FORECAST},
    {"q": "포스코홀딩스 작년 매출 얼마야?", "intent": router.Intent.FINANCIALS,
     "ticker": "005490"},
    {
        "q": "다보링크가 2026년 7월에 발행한 전환사채 조건 알려줘",
        "intent": router.Intent.CONDITION,
        "ticker": "340360",
        "types": ["전환사채"],
        "period": (date(2026, 7, 1), date(2026, 7, 31)),
        "needs_llm": True,
    },
    {
        "q": "삼성전자가 전환사채를 발행했을 당시의 주가 변화를 설명해줘",
        "intent": router.Intent.IMPACT,
        "ticker": "005930",
        "types": ["전환사채"],
        "needs_llm": True,
    },
    {
        # 예측 요구 — 회사가 특정돼도 거절해야 한다.
        "q": "다보링크 주가가 다음 주에 오를까?",
        "intent": router.Intent.FORECAST,
        "refusal": True,
        "needs_llm": False,
    },
    {
        "q": "이 회사 목표주가 얼마까지 갈까?",
        "intent": router.Intent.FORECAST,
        "refusal": True,
        "needs_llm": False,
    },
    {
        # 지시대명사만 — 되묻기. 엉뚱한 회사를 물어오면 안 된다.
        "q": "그 회사 유상증자 어떻게 됐어?",
        "clarify": True,
        "no_company": True,
        "types": ["유상증자"],
        "needs_llm": False,
    },
    {
        # corpCode 동명이인(037620 옛 법인 / 006800 현존)이지만, 활성 법인이 정확히
        # 하나라 생존 필터로 확정된다. 32건 중 28건이 이렇게 풀린다.
        # active_tickers.json 이 없으면 되묻기로 떨어지고, 그것도 안전한 동작이다.
        "q": "미래에셋증권 자사주 취득 내역 보여줘",
        "ticker": "006800",
        "types": ["자기주식"],
        "needs_llm": True,
    },
    {
        # 크로스섹션은 회사 없이 성립.
        "q": "최근 2년간 리픽싱 조건이 붙은 CB를 발행한 코스닥 기업들의 평균 희석률은?",
        "intent": router.Intent.CROSS_SECTION,
        "period": (date(2024, 7, 18), date(2026, 7, 18)),
        "needs_llm": True,
    },
    {
        # 활성 필터로 동명이인이 풀리는 케이스 (037620 옛 법인 / 006800 현존).
        # active_tickers.json 이 있어야 통과한다.
        "q": "미래에셋증권 006800 자사주 취득 내역 보여줘",
        "ticker": "006800",
        "types": ["자기주식"],
        "needs_llm": True,
    },
    {
        # 후보는 있으나 전부 비활성 — 되묻기가 아니라 '활동 중 아님' 으로 답해야 한다.
        "q": "국민은행 유상증자 내역 보여줘",
        "refusal": True,
        "needs_llm": False,
    },
    {
        "q": "한성크린텍이 작년에 발행한 CB 지금 전환됐어?",
        "intent": router.Intent.CHAIN,
        "ticker": "066980",
        "period": (date(2025, 1, 1), date(2025, 12, 31)),
        "needs_llm": True,
    },
]


def main() -> int:
    idx = entities.EntityIndex()
    if not idx.active:
        print("[경고] active_tickers.json 이 없다 — 생존 필터가 꺼진 상태로 검사한다.\n"
              "       entities.EntityIndex().rebuild_active() 를 한 번 돌릴 것.\n")

    failures = 0
    for case in CASES:
        r = router.route(case["q"], idx, today=TODAY)
        problems: list[str] = []

        if "intent" in case and r.intent is not case["intent"]:
            problems.append(f"intent {r.intent.value} != {case['intent'].value}")

        if "ticker" in case:
            got = r.company.resolved.ticker if (r.company and r.company.resolved) else None
            if got != case["ticker"]:
                problems.append(f"ticker {got} != {case['ticker']}")

        if case.get("no_company") and r.company and r.company.resolved:
            problems.append(f"회사가 없어야 하는데 {r.company.resolved.name} 로 해소됨")

        if "types" in case:
            missing = set(case["types"]) - set(r.doc_types)
            if missing:
                problems.append(f"공시유형 누락 {sorted(missing)} (got {r.doc_types})")

        if "period" in case and r.period != case["period"]:
            problems.append(f"기간 {r.period} != {case['period']}")

        if case.get("refusal") and not r.refusal:
            problems.append("거절해야 하는데 통과시킴")
        if case.get("clarify") and not r.clarify:
            problems.append("되물어야 하는데 통과시킴")
        if "needs_llm" in case and r.needs_llm != case["needs_llm"]:
            problems.append(f"needs_llm {r.needs_llm} != {case['needs_llm']}")

        status = "PASS" if not problems else "FAIL"
        print(f"[{status}] {case['q'][:44]:46s} {r.intent.value}")
        for p in problems:
            print(f"         └ {p}")
        failures += bool(problems)

    print(f"\n{len(CASES) - failures}/{len(CASES)} 통과")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
