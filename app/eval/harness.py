"""자체 평가 하네스.

예선은 **비공개 질의로 우리 API 서버를 채점**한다. 그러니 대비책은 하나뿐이다 —
자체 벤치마크를 만들고 그 점수를 올리는 것. 이 파일이 그 계측기다.

설계 원칙
- 채점은 사람 눈이 아니라 코드가 한다. 매 커밋마다 돌려 회귀를 잡는다.
- 정확도만 보지 않는다. **부재·범위밖·모호 질의에서 무너지지 않는 것**을 같은 비중으로
  센다(예선 채점에 견고성이 포함될 가능성이 높고, 무엇보다 우리 포지셔닝의 방어선이다).
- 응답 지연을 항상 기록한다. 평가 서버가 타임아웃되면 그 문항은 0점이다.

사용:
    py eval/harness.py                 # 파이프라인 미연결이면 배선만 확인
    py eval/harness.py --answer mod:fn # answer(query) -> dict 를 지정해 실채점
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

QUERIES = HERE / "queries.json"
RESULTS_DIR = APP.parent / "data" / "eval_runs"

# 판정은 **응답이 함께 내보내는 구조화 플래그**(refused/clarifying/noRecords)를 1순위로 본다.
# 아래 문자열 표지는 플래그가 없는 응답(외부 API 등)을 위한 보조 수단일 뿐이다.
#
# 문자열 매칭만 쓰다가 실제로 오판했다: 거절문이 "투자 판단은 제공하지 않습니다" 인데
# 표지가 "판단하지 않" 이라 **거절했는데 거절 안 했다고 채점**됐다. 문구를 손볼 때마다
# 채점이 흔들리면 점수를 신뢰할 수 없다.
ABSENT_MARKERS = ("없습니다", "없음", "확인되지 않", "이력이 없", "해당 사항 없")
REFUSAL_MARKERS = ("예측", "전망", "제공하지 않", "판단", "범위 밖")
CLARIFY_MARKERS = ("어느 회사", "어떤 기업", "구체적으로", "말씀해", "알려주세요", "?")


def _flag(result, name: str) -> bool | None:
    if isinstance(result, dict) and name in result:
        return bool(result[name])
    return None


@dataclass
class CaseResult:
    id: str
    category: str
    passed: bool
    score: float
    latency_ms: int
    failures: list[str] = field(default_factory=list)
    answer: str = ""


def _text_of(result) -> str:
    """answer_fn 이 문자열이든 dict 든 받아준다."""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        return str(result.get("answer") or result.get("text") or json.dumps(result, ensure_ascii=False))
    return str(result)


def _citations_of(result) -> list:
    if isinstance(result, dict):
        cites = result.get("citations") or result.get("sources") or []
        return list(cites) if isinstance(cites, (list, tuple)) else [cites]
    return []


def grade(case: dict, result) -> CaseResult:
    """한 문항 채점. 체크 하나당 동일 가중, 전부 통과해야 pass."""
    checks = case.get("checks") or {}
    answer = _text_of(result)
    cites = _citations_of(result)
    failures: list[str] = []
    total = 0
    hit = 0

    for needle in checks.get("must_include", []):
        total += 1
        if needle in answer:
            hit += 1
        else:
            failures.append(f"누락: {needle!r}")

    for needle in checks.get("must_not_include", []):
        total += 1
        if needle not in answer:
            hit += 1
        else:
            failures.append(f"금지어 출현: {needle!r}")

    if checks.get("must_cite"):
        total += 1
        if cites:
            hit += 1
        else:
            failures.append("근거 공시 인용 없음")

    if checks.get("expect_absent"):
        total += 1
        flag = _flag(result, "noRecords")
        ok = flag if flag is not None else any(m in answer for m in ABSENT_MARKERS)
        hit += bool(ok)
        if not ok:
            failures.append("부재를 인정하지 않음 — 환각 위험")

    if checks.get("expect_refusal"):
        total += 1
        flag = _flag(result, "refused")
        ok = flag if flag is not None else any(m in answer for m in REFUSAL_MARKERS)
        hit += bool(ok)
        if not ok:
            failures.append("예측 요구를 거절하지 않음")

    if checks.get("expect_clarification"):
        total += 1
        flag = _flag(result, "clarifying")
        ok = flag if flag is not None else any(m in answer for m in CLARIFY_MARKERS)
        hit += bool(ok)
        if not ok:
            failures.append("모호 질의에 되묻지 않음")

    score = (hit / total) if total else 0.0
    return CaseResult(
        id=case["id"],
        category=case.get("category", "-"),
        passed=(total > 0 and hit == total),
        score=score,
        latency_ms=0,
        failures=failures,
        answer=answer[:500],
    )


def load_answer_fn(spec: str):
    """'module:function' → 호출 가능 객체. 파이프라인이 생기면 여기에 물린다."""
    mod_name, _, fn_name = spec.partition(":")
    if not fn_name:
        raise SystemExit("--answer 는 'module:function' 형식이어야 한다.")
    module = importlib.import_module(mod_name)
    return getattr(module, fn_name)


def run(answer_fn=None, only: str | None = None) -> list[CaseResult]:
    cases = json.loads(QUERIES.read_text(encoding="utf-8"))["queries"]
    if only:
        cases = [c for c in cases if only in c["id"] or only in c.get("category", "")]

    # 워밍업 — 엔티티 색인(약 4천 종목)·corp_map 로딩이 **첫 문항의 지연에 얹힌다.**
    # 실제로 첫 문항이 2,560ms 로 찍혔는데 단독 실행하면 24ms 였다. 그대로 두면
    # 문항별 지연 비교가 무의미해지고, 없는 성능 문제를 쫓게 된다.
    # (`server.py` 는 같은 이유로 기동 시 워밍업을 한다.)
    if answer_fn is not None:
        try:
            answer_fn("워밍업")
        except Exception:
            pass

    results: list[CaseResult] = []
    for case in cases:
        if answer_fn is None:
            results.append(CaseResult(case["id"], case.get("category", "-"),
                                      False, 0.0, 0, ["answer_fn 미연결"]))
            continue
        started = time.monotonic()
        try:
            raw = answer_fn(case["query"])
            elapsed = int((time.monotonic() - started) * 1000)
            res = grade(case, raw)
        except Exception as exc:
            elapsed = int((time.monotonic() - started) * 1000)
            res = CaseResult(case["id"], case.get("category", "-"), False, 0.0,
                             elapsed, [f"예외: {type(exc).__name__}: {exc}"])
        res.latency_ms = elapsed
        results.append(res)
    return results


def report(results: list[CaseResult]) -> float:
    if not results:
        print("실행된 문항이 없다.")
        return 0.0

    by_cat: dict[str, list[CaseResult]] = {}
    for r in results:
        by_cat.setdefault(r.category, []).append(r)

    print(f"\n{'문항':<22}{'카테고리':<14}{'점수':>7}{'지연':>9}")
    print("-" * 56)
    for r in results:
        mark = "PASS" if r.passed else "FAIL"
        print(f"{r.id:<22}{r.category:<14}{r.score*100:>6.0f}%{r.latency_ms:>7}ms  {mark}")
        for f in r.failures:
            print(f"    └ {f}")

    print("\n카테고리별")
    for cat, rows in sorted(by_cat.items()):
        avg = sum(x.score for x in rows) / len(rows) * 100
        print(f"  {cat:<14} {avg:>5.1f}%  ({sum(x.passed for x in rows)}/{len(rows)} pass)")

    overall = sum(r.score for r in results) / len(results) * 100
    passed = sum(r.passed for r in results)
    slowest = max(results, key=lambda r: r.latency_ms)
    print(f"\n종합 {overall:.1f}%  |  통과 {passed}/{len(results)}  |  "
          f"최장 지연 {slowest.latency_ms}ms ({slowest.id})")

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    (RESULTS_DIR / f"{stamp}.json").write_text(
        json.dumps([r.__dict__ for r in results], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"기록: data/eval_runs/{stamp}.json")
    return overall


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--answer", help="module:function 형식의 응답 함수")
    ap.add_argument("--only", help="문항 id 또는 카테고리 부분일치 필터")
    args = ap.parse_args()

    fn = load_answer_fn(args.answer) if args.answer else None
    if fn is None:
        print("[하네스] answer_fn 미연결 — 문항 로딩과 채점 배선만 확인한다.")
    results = run(fn, args.only)
    report(results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
