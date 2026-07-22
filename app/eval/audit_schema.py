"""스키마 감사 — 선언한 필드가 실제 응답에 존재하는가.

## 왜 필요한가

DS005 필드명은 약어라 의미를 추측하기 쉽고, 추측은 계속 틀렸다:

- `rs_sm_atn` 을 "조기상환권" 으로 읽음 → 실제는 **증권신고서 제출대상 여부**
- `ex_sm_r` 을 "콜옵션" 으로 읽음 → 실제는 **제출면제 사유(전매제한)**
- `aq_pd_bgd` 를 "취득 시작일" 로 선언 → **그런 필드는 없다** (실제는 `aqexpd_bgd`)

존재하지 않는 필드는 조용히 `None` 이 되어 "부재" 로 기록된다. 즉 **버그가 데이터처럼
보인다** — "이 회사는 취득기간을 공시하지 않았다" 는 그럴듯한 오답이 나온다.

이 도구는 두 가지를 잡는다:
1. **유령 필드** — 선언했는데 응답에 한 번도 안 나오는 것 (십중팔구 이름이 틀렸다)
2. **미수집 필드** — 응답에 있는데 스키마가 안 쓰는 것 (놓치고 있는 정보)

    py -X utf8 eval/audit_schema.py [--days 90]
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import schemas  # noqa: E402
from dart_client import DartClient  # noqa: E402

# 감사 대상: (공시 제목 키워드, API). schemas.TITLE_TO_API 와 같은 짝이지만
# 표본을 찾기 위해 제목 키워드가 필요하다.
# (제목 키워드, API, 과거로 얼마나 넓게 볼지)
#
# `lookback_years` 가 필요한 이유: **정정공시는 최근에 뜨지만 원 결정은 과거**다.
# 분할이 특히 그렇다 — 좁은 창으로 event_detail 을 부르면 0건이 나오고, 스키마가 멀쩡한데도
# 유령 24개로 보고된다(실제로 그렇게 잘못 읽었다). corp_code 경로는 기간 제한이 없으므로
# 이런 유형은 넓게 잡는다.
TARGETS = [
    ("전환사채권발행결정", "cvbdIsDecsn", 0),
    ("신주인수권부사채권발행결정", "bdwtIsDecsn", 0),
    ("교환사채권발행결정", "exbdIsDecsn", 0),
    ("유상증자결정", "piicDecsn", 0),
    ("무상증자결정", "fricDecsn", 0),
    ("자기주식취득결정", "tsstkAqDecsn", 0),
    ("자기주식처분결정", "tsstkDpDecsn", 0),
    ("자기주식취득신탁계약체결결정", "tsstkAqTrctrCnsDecsn", 0),
    ("자기주식취득신탁계약해지결정", "tsstkAqTrctrCcDecsn", 0),
    ("회사합병결정", "cmpMgDecsn", 0),
    ("회사분할결정", "cmpDvDecsn", 3),
]

# 어느 스키마도 쓰지 않지만 모든 응답에 붙는 메타 필드. 미수집으로 보고하지 않는다.
META = {"rcept_no", "corp_cls", "corp_code", "corp_name"}


def audit(days: int = 90, max_samples: int = 12) -> int:
    client = DartClient()
    end = date.today()
    begin = end - timedelta(days=days)
    rows, _ = client.list_disclosures(begin, end, corp_cls=("K", "Y"))
    print(f"공시 풀: {len(rows)}건 ({begin}~{end})\n")

    problems = 0
    for keyword, api, lookback_years in TARGETS:
        detail_begin = (begin.replace(year=begin.year - lookback_years)
                        if lookback_years else begin)
        fields = schemas.FIELDS_BY_API.get(api, ())
        # sparse 필드(자금조달 목적처럼 상호배타적인 것)는 표본에서 안 보이는 게 정상이다.
        # 유령으로 세면 신호가 묻혀 **진짜 이름 오류가 안 보인다**.
        declared = {f.src: f.key for f in fields if not f.sparse}
        sparse_declared = {f.src: f.key for f in fields if f.sparse}
        # 넓게 보는 유형은 정정공시도 후보로 쓴다 — 그게 최근 창에 잡히는 유일한 흔적이고,
        # 상세는 어차피 corp_code + 넓은 기간으로 원 결정을 되찾아온다.
        hits = [r for r in rows if keyword in r["title"]
                and (lookback_years > 0 or "정정" not in r["title"])]

        seen: Counter = Counter()
        samples = 0
        tried: set[str] = set()
        for row in hits:
            if samples >= max_samples:
                break
            if row["corpCode"] in tried:
                continue                       # 같은 법인을 두 번 조회하지 않는다
            tried.add(row["corpCode"])
            try:
                details = client.event_detail(api, row["corpCode"], detail_begin, end)
            except Exception:
                continue
            for raw in details:
                samples += 1
                for key, value in raw.items():
                    s = str(value).strip()
                    if s and s != "-":
                        seen[key] += 1

        if samples == 0:
            print(f"[{api}] {keyword}: 표본 0건 — 검증 불가 "
                  f"(공시 {len(hits)}건, 기간을 넓히거나 유형을 확인할 것)")
            continue

        ghosts = [src for src in declared if seen.get(src, 0) == 0]
        uncollected = [k for k in seen
                       if k not in declared and k not in sparse_declared and k not in META]

        status = "OK" if not ghosts else "!!"
        print(f"[{status}] {api:22s} {keyword[:18]:20s} 표본 {samples:3d}건 "
              f"선언 {len(declared):2d} · 응답필드 {len(seen):2d}")
        if ghosts:
            problems += len(ghosts)
            for src in ghosts:
                print(f"       유령 필드: {src} (→ {declared[src]}) — 응답에 한 번도 없음")
        if uncollected:
            top = sorted(uncollected, key=lambda k: -seen[k])[:8]
            print(f"       미수집: {', '.join(f'{k}({seen[k]})' for k in top)}"
                  + (f" 외 {len(uncollected)-len(top)}개" if len(uncollected) > len(top) else ""))

    print(f"\n유령 필드 {problems}개")
    return 1 if problems else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--samples", type=int, default=12)
    args = ap.parse_args()
    raise SystemExit(audit(args.days, args.samples))
