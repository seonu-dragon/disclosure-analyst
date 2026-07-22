"""근거 수집 회귀 테스트 — LLM 없이 돌아간다.

여기서 지키는 것은 **양방향 정직성**이다:

- 없는 것을 있다고 하지 않는다 (환각)
- **있는 것을 없다고 하지 않는다 (거짓 부재)** ← 이쪽이 더 조용히 새어나간다

거짓 부재는 실제로 났다. "작년에 발행한 CB 지금 전환됐어?" 에서 기간을 작년으로 닫는
바람에 올해의 전환청구가 안 보였고, 이력이 실재하는데 "없습니다" 라고 답했다.

    py -X utf8 eval/test_retrieval.py
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import entities  # noqa: E402
import retrieval  # noqa: E402
import router as router_mod  # noqa: E402
from dart_client import DartClient  # noqa: E402

TODAY = date(2026, 7, 18)

CASES = [
    {
        "q": "다보링크가 2026년 7월에 발행한 전환사채 조건 알려줘",
        "found": True,
        "min_events": 1,
        "min_citations": 1,
        # 실측 확정값 — 이 수치가 흔들리면 정형화 경로가 깨진 것이다.
        "event_values": {"amount": 3_000_000_000, "convPrice": 826, "refixFloor": 579},
    },
    {
        # 진짜 부재. 조회는 성공하고 결과가 0건이어야 한다.
        "q": "삼성전자가 전환사채를 발행했을 당시의 주가 변화를 설명해줘",
        "found": False,
        "reason_has": ["없습니다"],
    },
    {
        # ★ 거짓 부재 방지. 기간이 '작년' 이어도 이후 경과를 봐야 한다.
        "q": "한성크린텍이 작년에 발행한 CB 지금 전환됐어?",
        "found": True,
        "min_chains": 1,
        "chain_has_outstanding": True,
    },
    {
        # 라우터가 막은 질의는 조회로 내려가지 않는다.
        "q": "다보링크 주가가 다음 주에 오를까?",
        "found": False,
        "reason_has": ["예측"],
    },
]


def main() -> int:
    idx = entities.EntityIndex()
    client = DartClient()
    failures = 0

    for case in CASES:
        r = router_mod.route(case["q"], idx, today=TODAY)
        try:
            ev = retrieval.fetch(r, client, today=TODAY)
        except Exception as exc:
            print(f"[FAIL] {case['q'][:40]}: {type(exc).__name__}: {exc}")
            failures += 1
            continue

        problems: list[str] = []

        if ev.found != case["found"]:
            problems.append(f"found={ev.found} != {case['found']} ({ev.reason[:60]})")

        for needle in case.get("reason_has", []):
            if needle not in ev.reason:
                problems.append(f"사유에 {needle!r} 없음: {ev.reason[:70]!r}")

        if len(ev.events) < case.get("min_events", 0):
            problems.append(f"정형이벤트 {len(ev.events)} < {case['min_events']}")
        if len(ev.citations) < case.get("min_citations", 0):
            problems.append(f"인용 {len(ev.citations)} < {case['min_citations']}")
        if len(ev.chains) < case.get("min_chains", 0):
            problems.append(f"체인 {len(ev.chains)} < {case['min_chains']}")

        exp = case.get("event_values")
        if exp:
            merged: dict = {}
            for e in ev.events:
                merged.update(e["values"])
            for k, want in exp.items():
                got = merged.get(k)
                if got != want:
                    problems.append(f"{k}={got} != {want}")

        if case.get("chain_has_outstanding"):
            if not any(c.outstanding and c.outstanding.remaining for c in ev.chains):
                problems.append("미전환 잔액이 담기지 않음")

        status = "PASS" if not problems else "FAIL"
        print(f"[{status}] {case['q'][:44]:46s} found={ev.found}")
        for p in problems:
            print(f"         └ {p}")
        failures += bool(problems)

    print(f"\n{len(CASES) - failures}/{len(CASES)} 통과")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
