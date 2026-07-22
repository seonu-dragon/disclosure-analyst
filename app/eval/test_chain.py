"""이벤트 체인 회귀 테스트 — LLM 없이 돌아간다.

기대값은 원문을 직접 열어 확인한 것이다(2026.07.18).
여기서 지키려는 것은 두 가지 실패 유형이다:

1. **누락** — 관련공시 항목을 흘리는 것. 초기 정규식이 제목을 `[^\\d]` 로 잡는 바람에
   회차가 붙은 항목을 전부 놓쳤고, 하필 **발행결정이 통째로 빠졌다**(13건 중 5건만 파싱).
   체인의 기점이 사라지면 "발행 기록 없음" 이라는 오답이 나온다.
2. **오검출** — 관련공시 절이 끝난 뒤의 표(일별 전환청구내역, 전환사채 잔액)에서 날짜를
   주워 가짜 이벤트를 만드는 것.

    py -X utf8 eval/test_chain.py
"""

from __future__ import annotations

import sys
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import chain  # noqa: E402

CASES = [
    {
        "rcept": "20260715900640", "ticker": "377480", "name": "한울소재과학",
        "seed_title": "전환청구권행사",
        "min_events": 13,           # 원문 관련공시 13줄
        "must_stages": {"발행결정", "발행결과", "전환청구"},
        "first_date": "2023-12-01",
        "rounds": [4, 5],
        "no_ghost": True,
    },
    {
        "rcept": "20260716900772", "ticker": "322510", "name": "한성크린텍",
        "seed_title": "전환청구권행사",
        "min_events": 8,
        "must_stages": {"발행결정", "발행결과", "전환가조정", "만기전취득", "전환청구"},
        "first_date": "2023-11-17",
        "rounds": [33],
        "outstanding": {"issued": 7_000_000_000, "remaining": 2_499_998_740},
        "no_ghost": True,
    },
    {
        "rcept": "20260713900433", "ticker": "145020", "name": "휴젤",
        "seed_title": "전환청구권행사",
        "min_events": 1,
        "must_stages": {"발행결정"},
        "first_date": "2023-07-14",
        "rounds": [2],
        "no_ghost": True,
    },
    # --- 유상증자 ---
    {
        # 유증 생애 케이스. 발행가액이 1차 2,030 → 확정 1,581 로 22% 하향 확정됐고,
        # 증자결정이 5회 반복(정정)됐다.
        # 주의: 체인 길이는 **시드 공시 시점까지**만 담긴다. 같은 종목이라도 더 나중의
        # 청약결과(2026-07-13) 를 시드로 잡으면 16건이 된다. 시드를 바꾸면 기대값도 바꿀 것.
        "rcept": "20260707900227", "ticker": "011080", "name": "형지I&C",
        "seed_title": "유상증자최종발행가액확정",
        "min_events": 11,
        "must_stages": {"증자결정", "발행가액", "증권신고서"},
        "first_date": "2026-03-03",
        "rounds": [],
        "no_ghost": True,
        "issue_price": {"first": 2030.0, "final": 1581.0, "direction": "하향"},
    },
]

# 관련공시 절 밖의 표에서 새어 나오면 나타나는 흔적들.
GHOST_MARKERS = ("무기명식", "일별", "청구금액", "KRW", "잔액")


def main() -> int:
    failures = 0
    for case in CASES:
        name = case["name"]
        try:
            c = chain.build_chain(case["rcept"], case["ticker"], name,
                                  seed_title=case["seed_title"])
        except Exception as exc:
            print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
            failures += 1
            continue

        problems: list[str] = []

        if len(c.events) < case["min_events"]:
            problems.append(f"이벤트 {len(c.events)}건 < 기대 {case['min_events']}건 (누락)")

        stages = {e.stage for e in c.events}
        missing = case["must_stages"] - stages
        if missing:
            problems.append(f"단계 누락: {sorted(missing)}")

        dates = sorted(e.date for e in c.events)
        if dates and dates[0] != case["first_date"]:
            problems.append(f"최초 이벤트일 {dates[0]} != {case['first_date']}")

        if set(case["rounds"]) - set(c.rounds):
            problems.append(f"회차 {c.rounds} 에 {case['rounds']} 미포함")

        if case.get("no_ghost"):
            for e in c.events:
                if any(g in e.title for g in GHOST_MARKERS):
                    problems.append(f"가짜 이벤트(표 유출): {e.title[:40]!r}")
                    break

        exp = case.get("outstanding")
        if exp:
            o = c.outstanding
            if o is None:
                problems.append("미전환 잔액 파싱 실패")
            else:
                if o.issued != exp["issued"]:
                    problems.append(f"발행액 {o.issued} != {exp['issued']}")
                if o.remaining != exp["remaining"]:
                    problems.append(f"미전환잔액 {o.remaining} != {exp['remaining']}")

        expp = case.get("issue_price")
        if expp:
            p = c.issue_price
            if p is None:
                problems.append("발행가액 파싱 실패")
            else:
                if p.first != expp["first"]:
                    problems.append(f"1차발행가 {p.first} != {expp['first']}")
                if p.final != expp["final"]:
                    problems.append(f"확정발행가 {p.final} != {expp['final']}")
                if p.direction != expp["direction"]:
                    problems.append(f"방향 {p.direction} != {expp['direction']}")

        status = "PASS" if not problems else "FAIL"
        print(f"[{status}] {name:8s} 이벤트 {len(c.events):2d}건  회차 {c.rounds}")
        for p in problems:
            print(f"         └ {p}")
        failures += bool(problems)

    print(f"\n{len(CASES) - failures}/{len(CASES)} 통과")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
