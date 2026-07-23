"""정확도·커버리지 리포트 — 실무 도입의 '신뢰 입증' 인프라.

프로 사용자는 블랙박스를 안 믿는다. **유형·필드별로 얼마나 채워지는가(충전율)**를 대규모로
측정해 공개해야 한다. 경로 A(DART 정형필드, LLM 미통과)는 **구조적으로 환각이 불가능**하므로
충전율이 사실상 정확도의 하한이다(값이 있으면 그건 DART 가 준 값 그대로다). 경로 B(LLM 추출)는
골드셋 채점(`score_extraction.py`)이 담당한다 — 여기서는 그 요약도 함께 싣는다.

    py -X utf8 eval/accuracy_report.py            # 콘솔 + data/eval_runs 에 JSON

산출물은 기술제안서·도입 검토의 근거로 쓴다.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import config          # noqa: E402
import index_store     # noqa: E402

# 유형(API)별로 '핵심 필드'가 채워지는지 본다. 경로 A 의 실질 커버리지.
KEY_FIELDS = {
    "cvbdIsDecsn": ["amount", "convPrice", "dilutionPct", "couponPct", "ytmPct",
                    "convStart", "convEnd", "refixFloor"],       # 전환사채
    "piicDecsn": ["method", "newShares", "dilutionPct", "paymentDate"],  # 유상증자
    "bdwtIsDecsn": ["amount", "exercisePrice", "dilutionPct"],   # 신주인수권부사채
    "exbdIsDecsn": ["amount", "exchangePrice"],                  # 교환사채
    "tsstkAqDecsn": ["sharesPlanned", "amountPlanned"],          # 자기주식취득
}


def field_fill_rates(conn) -> dict:
    out = {}
    for api, fields in KEY_FIELDS.items():
        rows = index_store.query_events(conn, api=api, limit=100000)
        n = len(rows)
        if not n:
            continue
        per = {}
        for f in fields:
            have = sum(1 for r in rows if r["values"].get(f) is not None)
            per[f] = {"fill": round(have / n * 100, 1), "n": have}
        out[api] = {"events": n, "fields": per,
                    "meanFill": round(sum(v["fill"] for v in per.values()) / len(per), 1)}
    return out


def goldset_summary() -> dict:
    """경로 B(LLM 추출) 골드셋 채점 요약 — 있으면 싣는다."""
    try:
        import score_extraction  # noqa
        gpath = APP / "eval" / "goldset.json"
        gold = json.loads(gpath.read_text(encoding="utf-8"))
        return {"goldset_items": len(gold) if isinstance(gold, list) else "?",
                "note": "경로 B 필드 정확도는 score_extraction.py 로 채점"}
    except Exception as exc:
        return {"note": f"골드셋 채점 미연결({type(exc).__name__})"}


def car_summary(conn) -> dict:
    row = conn.execute(
        "SELECT status, COUNT(*) c FROM event_car GROUP BY status").fetchall()
    return {r["status"]: r["c"] for r in row}


def main():
    conn = index_store.connect()
    cov = index_store.coverage(conn)
    report = {
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "indexCoverage": cov,
        "pathA_fieldFillRates": field_fill_rates(conn),
        "pathB_goldset": goldset_summary(),
        "layer2_CAR": car_summary(conn),
        "note": ("경로 A(정형필드)는 LLM 미통과라 충전율이 정확도 하한. "
                 "경로 B(LLM)는 골드셋 채점. CAR 은 시장조정·D0/D+1·혼재표시 방법론."),
    }

    print(f"[정확도·커버리지 리포트] {report['generatedAt']}")
    print(f"  인덱스: 공시 {cov['공시']:,} · 정형이벤트 {cov['정형이벤트']:,} · "
          f"CAR {cov.get('CAR사전계산', 0):,}")
    print("\n  경로 A 정형필드 충전율(환각 불가 영역):")
    for api, d in report["pathA_fieldFillRates"].items():
        print(f"    {api} ({d['events']:,}건) 평균 {d['meanFill']}%")
        for f, v in d["fields"].items():
            print(f"       {f:<14} {v['fill']:>5}%")
    print(f"\n  경로 B 골드셋: {report['pathB_goldset']}")
    print(f"  레이어2 CAR: {report['layer2_CAR']}")

    outdir = config.DATA_DIR / "eval_runs"
    outdir.mkdir(parents=True, exist_ok=True)
    fp = outdir / f"accuracy-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    fp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  기록: {fp}")


if __name__ == "__main__":
    main()
