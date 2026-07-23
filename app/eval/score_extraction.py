"""경로 B(LLM 추출) 정확도 계측기.

## 왜 필요한가

경로 A(DS005 정형)는 LLM 을 통과하지 않으므로 정확도를 잴 필요가 없다 — API 값이 곧 정답이다.
**측정이 필요한 곳은 경로 B 뿐**이다: 옵션 조항, 정정 내역.

HCX 가 오면 "얼마나 나아졌나" 를 말해야 하는데, **비교 기준이 없으면 '좋아진 것 같다'
밖에 못 쓴다.** 임시 백엔드 점수와 HCX 점수를 같은 자로 재려면 자를 먼저 만들어야 한다.

## 채점 방식

필드 단위로 센다. 세 가지를 구분한다:

- **정답** — 골드셋과 일치
- **오답** — 값이 다름 (가장 나쁘다)
- **누락** — 골드셋에 값이 있는데 추출이 null

**환각(골드셋이 null 인데 값을 만들어냄)은 오답보다 무겁게 본다.** 없는 걸 지어내는 것이
이 프로젝트가 가장 피하려는 실패다.

    py -X utf8 eval/score_extraction.py            # 현재 백엔드로 채점
    py -X utf8 eval/score_extraction.py --backend stub
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

GOLD = Path(__file__).resolve().parent / "goldset.json"


@dataclass
class Score:
    correct: int = 0
    wrong: int = 0
    missing: int = 0
    hallucinated: int = 0
    # ⚠️ **추출 실패(예외)를 오답으로 세면 안 된다.** 쿼터 소진·네트워크 장애는
    #    모델이 틀린 게 아니라 측정을 못 한 것이다. 섞으면 정확도가 인프라 상태에 따라
    #    출렁이고, 그걸 모델 품질로 오독하게 된다(실제로 96.6% → 94.1% → 82.4% 로
    #    흔들렸는데 전부 쿼터 때문이었다).
    failed_cases: int = 0
    details: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.correct + self.wrong + self.missing + self.hallucinated

    @property
    def accuracy(self) -> float:
        """**측정에 성공한 필드 기준** 정확도. 실패 건은 분모에서 제외한다."""
        return self.correct / self.total * 100 if self.total else 0.0

    def merge(self, other: "Score") -> None:
        self.correct += other.correct
        self.wrong += other.wrong
        self.missing += other.missing
        self.hallucinated += other.hallucinated
        self.failed_cases += other.failed_cases
        self.details.extend(other.details)


def _norm(v):
    """비교용 정규화. 숫자는 수치로, 문자열은 공백 제거."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s or s.lower() in ("null", "none", "-"):
        return None
    t = s.replace(",", "").replace("%", "").replace("원", "")
    try:
        return float(t)
    except ValueError:
        # 문자열 폴백도 쉼표 제거본(t)을 쓴다 — s 를 쓰면 "7,311,941" 과 "7311941" 이
        # 다른 값으로 비교된다(긴 합성 문자열에서 실제로 오답 2건을 만들었다).
        return t.replace(" ", "")


def compare_field(label: str, gold, got) -> tuple[str, str]:
    """(결과종류, 설명) — correct | wrong | missing | hallucinated"""
    g, o = _norm(gold), _norm(got)
    if g is None and o is None:
        return "correct", ""
    if g is None and o is not None:
        return "hallucinated", f"{label}: 골드 없음인데 '{got}' 를 생성"
    if o is None:
        return "missing", f"{label}: 골드 '{gold}' 인데 추출 없음"
    if isinstance(g, float) and isinstance(o, float):
        ok = abs(g - o) < 1e-6
    else:
        ok = str(g) == str(o)
    return ("correct", "") if ok else ("wrong", f"{label}: 골드 '{gold}' vs 추출 '{got}'")


def score_options(backend: str | None) -> Score:
    import options

    gold = json.loads(GOLD.read_text(encoding="utf-8"))["options"]
    s = Score()
    for case in gold:
        try:
            got = options.extract_options(case["rcept_no"], backend=backend)
        except Exception as exc:
            s.failed_cases += 1
            s.details.append(f"[{case['company']}] 측정 불가(모델 오류 아님): "
                             f"{type(exc).__name__}")
            continue

        for side in ("put", "call"):
            gside, oside = case.get(side, {}), got.get(side, {}) or {}
            for key, gval in gside.items():
                kind, msg = compare_field(f"{case['company']}.{side}.{key}",
                                          gval, oside.get(key))
                setattr(s, kind, getattr(s, kind) + 1)
                if msg:
                    s.details.append(msg)
    return s


def score_corrections(backend: str | None) -> Score:
    import corrections

    gold = json.loads(GOLD.read_text(encoding="utf-8"))["corrections"]
    s = Score()
    for case in gold:
        try:
            c = corrections.parse(case["rcept_no"], use_llm=True)
        except Exception as exc:
            s.failed_cases += 1
            s.details.append(f"[{case['company']}] 측정 불가(모델 오류 아님): "
                             f"{type(exc).__name__}")
            continue

        # 기대 항목이 추출 결과에 있는가
        for want in case.get("expect_items", []):
            needle = want["field_contains"]
            hit = next((it for it in c.items if needle in it.field_name), None)
            if hit is None:
                s.missing += 1
                s.details.append(f"[{case['company']}] 항목 '{needle}' 누락")
                continue
            for side in ("before", "after"):
                kind, msg = compare_field(f"{case['company']}.{needle}.{side}",
                                          want.get(side), getattr(hit, side))
                setattr(s, kind, getattr(s, kind) + 1)
                if msg:
                    s.details.append(msg)

        # 악재 신호가 잡히는가
        adverse = " ".join(c.adverse_signals)
        for needle in case.get("expect_adverse", []):
            if needle in adverse:
                s.correct += 1
            else:
                s.missing += 1
                s.details.append(f"[{case['company']}] 악재 신호 '{needle}' 미검출")

        if case.get("first_filed") and c.first_filed:
            kind, msg = compare_field(f"{case['company']}.최초제출일",
                                      case["first_filed"], c.first_filed)
            setattr(s, kind, getattr(s, kind) + 1)
            if msg:
                s.details.append(msg)
    return s


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", help="hcx | gemini | stub (기본: 자동)")
    ap.add_argument("--only", choices=("options", "corrections"))
    args = ap.parse_args()

    import llm as llm_mod
    backend = llm_mod.get_llm(args.backend)
    print(f"백엔드: {backend.name}")
    if not getattr(backend, "compliant", False):
        print("[경고] HyperCLOVA X 가 아닙니다. 이 점수는 제출물에 쓸 수 없습니다.\n")

    total = Score()
    if args.only != "corrections":
        s = score_options(args.backend)
        print(f"[옵션 조항]   정답 {s.correct} · 오답 {s.wrong} · 누락 {s.missing} "
              f"· 환각 {s.hallucinated}  → 정확도 {s.accuracy:.1f}%"
              + (f"  (측정불가 {s.failed_cases}건 제외)" if s.failed_cases else ""))
        total.merge(s)
    if args.only != "options":
        s = score_corrections(args.backend)
        print(f"[정정 내역]   정답 {s.correct} · 오답 {s.wrong} · 누락 {s.missing} "
              f"· 환각 {s.hallucinated}  → 정확도 {s.accuracy:.1f}%"
              + (f"  (측정불가 {s.failed_cases}건 제외)" if s.failed_cases else ""))
        total.merge(s)

    print(f"\n종합 {total.accuracy:.1f}%  (필드 {total.total}개)")
    if total.hallucinated:
        print(f"★ 환각 {total.hallucinated}건 — 없는 값을 만들어냈습니다. "
              f"정확도보다 먼저 봐야 할 지표입니다.")
    for d in total.details[:15]:
        print(f"  · {d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
