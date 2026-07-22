"""1단(구간 추출) 회귀 테스트 — LLM 없이 지금 돌아간다.

왜 필요한가: 2단(LLM 구조화)이 아무리 좋아도 **근거 구간에 사실이 안 들어 있으면
정답이 나올 수 없다**. 추출 예산·앵커·병합 규칙을 건드릴 때마다 여기서 먼저 깨져야 한다.

여기 적힌 기대값은 전부 원문을 직접 열어 눈으로 확인한 것이다(2026.07.18).

    py -X utf8 eval/test_options_evidence.py
"""

from __future__ import annotations

import sys
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import options  # noqa: E402

# (rcept_no, 회사, 근거 구간에 반드시 살아 있어야 할 문자열들)
CASES = [
    ("20260716000759", "다보링크", [
        "조기상환청구권",          # 풋 조항 존재
        "매도청구권",              # 콜 조항 존재
        "전자등록총액 50%",        # 콜 한도 — 원문 확인
        "2027년 07월 24일",        # 풋 개시일 = 콜 개시일
    ]),
    ("20260713000436", "그래피", [
        "조기상환청구권",
        "매도청구권",
        "2029년 01월 21일",        # 콜 종료일
        "매 3개월",
    ]),
    ("20260708000402", "라이콤", [
        "매도청구권",
        "40%",                     # 콜 한도 — "발행가액 총액(전자등록총액)의 40%"
        "2029년 1월 16일",
    ]),
    ("20260709000563", "인콘", [
        "조기상환청구권",
        "매도청구권",
    ]),
]


def main() -> int:
    failures = 0
    for rcept, name, needles in CASES:
        try:
            ev = options.collect_evidence(rcept)
        except Exception as exc:
            print(f"[FAIL] {name}: 수집 실패 {type(exc).__name__}: {exc}")
            failures += 1
            continue

        missing = [n for n in needles if n not in ev.text]
        status = "PASS" if not missing else "FAIL"
        print(f"[{status}] {name:6s} 구간 {len(ev.text):>5}자  "
              f"put={ev.put_hits:<3} call={ev.call_hits:<3}")
        for n in missing:
            print(f"         └ 근거 구간에서 유실: {n!r}")
        failures += bool(missing)

        # 조항이 있는데 앵커가 하나도 안 잡히면 2단이 무조건 틀린다.
        if not ev.has_put or not ev.has_call:
            print(f"         └ 경고: put={ev.has_put} call={ev.has_call} — 앵커 보강 필요")

    print(f"\n{len(CASES) - failures}/{len(CASES)} 통과")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
