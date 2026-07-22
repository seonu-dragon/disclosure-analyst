"""공시 제목 → API 매핑이 **의미상** 맞는지 검증한다.

## 왜 스키마 감사로는 부족한가

`audit_schema.py` 는 선언한 필드가 응답에 존재하는지만 본다. 그래서 **일관되게 뒤집힌
매핑은 통과한다.** 실제로 그랬다:

    "자기주식취득신탁계약체결결정" → tsstkAqTrctrCcDecsn  (= 해지 API)

해지 스키마로 해지 데이터를 읽으니 필드는 전부 맞았고 감사는 OK 를 냈다. 하지만 사용자가
"이 회사 자사주 신탁계약 체결했어?" 라고 물으면 **해지 정보를 근거로 답하게 된다** —
정반대 사실이다. 이름(Cns=conclusion, Cc=cancel contract)이 직관과 어긋나는 게 원인이었다.

## 검증 방법

한쪽 공시만 낸 법인을 고른다. 그 법인에 두 API 를 모두 물어, **제목에 대응하는 API 만**
데이터를 돌려주는지 본다. 양쪽 다 낸 법인은 판별에 못 쓴다.

    py -X utf8 eval/test_api_mapping.py
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import schemas  # noqa: E402
from dart_client import DartClient  # noqa: E402

# 제목 표본은 좁은 창(리스트 조회는 ~3개월 상한)에서 고르되,
# 상세 조회는 넓은 창으로 부른다. corp_code 경로는 기간 제한이 없고 비용도 거의 없다
# (README '반복해서 물린 함정 — 정정공시와 조회 창' 참조). 좁은 창으로 event_detail 을
# 부르면 원 결정이 창 밖이라 멀쩡한 매핑이 0건으로 잡힌다.
BEGIN, END = date(2026, 5, 1), date(2026, 7, 17)
DETAIL_BEGIN = date(2023, 7, 1)

# (제목 키워드, 기대 API, 헷갈리기 쉬운 짝 API)
# 이름만 보면 뒤집기 쉬운 짝들을 명시적으로 건다.
PAIRS = [
    ("신탁계약체결결정", "tsstkAqTrctrCnsDecsn", "tsstkAqTrctrCcDecsn"),
    ("신탁계약해지결정", "tsstkAqTrctrCcDecsn", "tsstkAqTrctrCnsDecsn"),
    ("자기주식취득결정", "tsstkAqDecsn", "tsstkDpDecsn"),
    ("자기주식처분결정", "tsstkDpDecsn", "tsstkAqDecsn"),
]


def main() -> int:
    client = DartClient()
    rows, _ = client.list_disclosures(BEGIN, END, corp_cls=("K", "Y"))
    failures = 0

    for keyword, expected_api, sibling_api in PAIRS:
        # 1) TITLE_TO_API 가 기대 API 를 가리키는가
        sample_title = f"주요사항보고서({keyword})"
        mapped = schemas.api_for(sample_title)
        if mapped != expected_api:
            print(f"[FAIL] {keyword}: TITLE_TO_API → {mapped} (기대 {expected_api})")
            failures += 1
            continue

        # 2) 실제 데이터가 기대 API 에서만 나오는가 (한쪽 공시만 낸 법인으로)
        #
        # ⚠️ **정정공시는 표본에서 뺀다.** 정정은 최근에 뜨지만 원 결정은 과거라,
        #    좁은 창으로 event_detail 을 부르면 0건이 나온다. 매핑이 멀쩡한데도 FAIL 로
        #    보고된다 — 실제로 코칩·호텔신라에서 그랬다(3년 창에선 5건·1건 정상).
        #    같은 함정에 분할 스키마에서도 한 번 빠졌다.
        def codes_for(kw: str) -> set[str]:
            return {r["corpCode"] for r in rows
                    if kw in r["title"] and "정정" not in r["title"]}

        other_kw = next(k for k, e, _ in PAIRS if e == sibling_api)
        # 표본을 **정렬**해 결정적으로 고른다. set 을 그대로 슬라이스하면 해시 순서라
        # 실행마다 다른 법인이 뽑혀 PASS/FAIL 이 출렁인다(이 테스트가 실제로 그랬다).
        clean = sorted(codes_for(keyword) - codes_for(other_kw))

        if not clean:
            print(f"[SKIP] {keyword}: 한쪽만 낸 법인을 못 찾음 — 판별 불가")
            continue

        # 개별 법인의 '기대 API 0건' 은 실패가 아니다. 자회사 경영사항 대납 공시처럼
        # 상세가 어느 API 에도 안 잡히는 표본이 있고, 좁은 창 표본에서 뺐어도 과거에
        # 반대 이벤트를 낸 법인은 넓은 창 상세에서 sibling>0 이 뜬다(양쪽 발행).
        # 우리가 잡으려는 건 Cns/Cc 처럼 **전면 반전**뿐이다:
        #   기대 API 가 어느 법인에서도 데이터를 안 주는데 반대 API 만 준다.
        confirmed = 0   # 기대 API 가 데이터를 준 법인 수
        inverted = 0    # 기대 0건인데 반대만 데이터를 준 법인 수 (반전 징후)
        checked = 0
        # 넓은 창 상세 조회는 라이브 호출이라 비싸다. 확인이 서면 조기 종료한다
        # (전면 반전이면 어느 법인에서도 confirmed 가 안 서므로 표본 소진까지 돈다).
        for code in clean:
            if confirmed >= 1 or checked >= 5:
                break
            n_expected = len(client.event_detail(expected_api, code, DETAIL_BEGIN, END))
            checked += 1
            if n_expected > 0:
                confirmed += 1
                continue
            # 기대 API 가 0건일 때만 반대 API 를 물어 반전 여부를 본다(호출 절약)
            if len(client.event_detail(sibling_api, code, DETAIL_BEGIN, END)) > 0:
                inverted += 1
            # 양쪽 0건 → 판별 불가 표본, 무시

        if confirmed >= 1:
            status, note = "PASS", f"확인 {confirmed}건" + (f" · 양쪽발행 {inverted}건" if inverted else "")
        elif inverted >= 1:
            status, note = "FAIL", f"기대 API 전무 · 반대만 {inverted}건 — 매핑 반전"
        else:
            status, note = "SKIP", "판별 가능한 표본 없음"

        print(f"[{status}] {keyword:22s} → {expected_api:22s} ({note}, {checked}개 조회)")
        failures += (status == "FAIL")

    print(f"\n{len(PAIRS) - failures}/{len(PAIRS)} 통과")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
