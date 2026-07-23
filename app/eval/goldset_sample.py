"""골드셋 확장 샘플러 — 정확도 입증을 위해 라벨링 대상 이벤트를 뽑아 템플릿을 만든다.

현재 골드셋 16건은 신뢰 입증에 너무 작다. 실무 도입엔 유형·연도별 수백 건 규모가 필요하다.
이 스크립트는 인덱스에서 유형별로 **골고루 표본을 뽑아** (접수번호·현재 추출값) 을 담은
라벨링 템플릿을 만든다. 사람이 원문과 대조해 `verified` 를 채우면 골드셋이 된다.

    py -X utf8 eval/goldset_sample.py --per-type 30 > eval/goldset_candidates.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import index_store     # noqa: E402

TYPES = ["cvbdIsDecsn", "piicDecsn", "bdwtIsDecsn", "exbdIsDecsn", "tsstkAqDecsn"]


def sample(per_type: int) -> list[dict]:
    conn = index_store.connect()
    out = []
    for api in TYPES:
        rows = index_store.query_events(conn, api=api, limit=100000)
        if not rows:
            continue
        # 연도별로 고르게: 파일일자 앞 4자리로 버킷팅해 라운드로빈.
        by_year: dict[str, list] = {}
        for r in rows:
            by_year.setdefault(r["file_date"][:4], []).append(r)
        picked, i = [], 0
        years = sorted(by_year)
        while len(picked) < per_type and any(by_year.values()):
            y = years[i % len(years)]
            if by_year[y]:
                picked.append(by_year[y].pop())
            i += 1
            if i > per_type * 10:
                break
        for r in picked:
            out.append({
                "id": f"GS-{api}-{r['rcept_no']}",
                "api": api, "rcept_no": r["rcept_no"],
                "company": r["company"], "date": r["file_date"],
                "extracted": r["values"],          # 현재 추출값(경로 A)
                "verified": None,                  # 사람이 원문 대조 후 채움
                "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={r['rcept_no']}",
            })
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-type", type=int, default=30)
    args = ap.parse_args()
    cands = sample(args.per_type)
    print(json.dumps(cands, ensure_ascii=False, indent=2))
    print(f"\n// {len(cands)}건 후보 생성 (유형당 최대 {args.per_type}). "
          f"verified 를 채워 골드셋으로 승격.", file=sys.stderr)
