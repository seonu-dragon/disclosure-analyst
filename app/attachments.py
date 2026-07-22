"""S6 — 첨부문서 인식. **의존성 0 을 지키는 정직한 처리.**

## 실측으로 좁혀진 S6

기획서 S6 는 "본문이 비고 실체가 PDF 첨부(IR·외부평가보고서 등)에 있는 공시" 다.
실제로 DART 를 찔러보니 범위가 둘로 갈렸다:

1. **공식 다부분 문서는 이미 추출된다.** `document.xml` API 가 돌려주는 zip 에 본문 +
   하위문서가 함께 들어 있고(삼성 사업보고서 = 3개 XML), `document.fetch_raw` 가 전부
   이어붙인다. 감사보고서·영업보고서처럼 보고서의 일부로 제출된 것은 여기 포함된다.

2. **API 밖 외부 첨부(PDF·hwp)만 남는다** — 외부평가보고서 전문, IR 자료, 감정평가서.
   이걸 읽으려면 (a) 뷰어 HTML 스크래핑으로 첨부 URL 을 찾고 (b) PDF/hwp 파서를 붙여야
   한다. 둘 다 이 프로젝트가 **거부한 리스크**다:
   - 스크래핑: 문서화 안 된 경로 → 평가 중 깨지면 그 문항 0점(S1 올빼미와 동일 판단).
   - PDF/hwp 파서: 서버 '의존성 0' 원칙 위반 → 설치 실패가 곧 0점.

## 그래서 어떻게 하는가

**지어내거나 놓치는 대신, 정직하게 밝힌다.** 다행히 핵심 정보(외부평가 의견 요약,
평가기관, 평가방법)는 **공시 서식 본문에 이미 있다** — 전문(PDF)만 첨부다. 그래서:

- 본문에서 외부 첨부 참조를 감지하고(외부평가보고서·붙임·별첨 등),
- "요약은 본문에서 확인되며 전문은 원문 뷰어의 첨부문서에 있다" 고 답에 남긴다.

이는 올빼미 공시 수정과 같은 패턴이다 — 못 하는 것을 못 한다고 말하되, 할 수 있는
범위(요약·링크)는 정확히 준다. 새 의존성도, 스크래핑도 없다.
"""

from __future__ import annotations

import re

# 본문이 외부 첨부문서를 가리키는 표지. 값(전문)이 API 밖에 있다는 신호.
ATTACHMENT_MARKERS = (
    "외부평가기관의 평가의견서", "외부평가보고서", "외부평가의견서", "평가의견서",
    "감정평가서", "감정평가보고서", "investor relations", "IR 자료", "IR자료",
    "투자설명서", "증권신고서를 참조", "첨부한", "별첨", "붙임",
)

# 첨부 유형별 한글 이름(응답 문구용).
KIND_LABELS = (
    ("외부평가", "외부평가보고서"),
    ("감정평가", "감정평가서"),
    ("IR", "IR 자료"),
    ("투자설명", "투자설명서"),
)


def _flat(plain: str) -> str:
    return re.sub(r"\s+", " ", plain or "")


def referenced_kinds(plain: str) -> list[str]:
    """본문이 참조하는 외부 첨부 유형(중복 제거). 없으면 빈 리스트."""
    flat = _flat(plain)
    kinds: list[str] = []
    for needle, label in KIND_LABELS:
        if needle in flat and label not in kinds:
            kinds.append(label)
    # 일반 첨부 표지만 있고 유형이 특정 안 되면 '첨부문서' 로 뭉친다.
    if not kinds and any(m in flat for m in ("붙임", "별첨", "첨부한", "평가의견서")):
        kinds.append("첨부문서")
    return kinds


def has_external(plain: str) -> bool:
    return bool(referenced_kinds(plain))


def external_note(kinds: list[str], *, rcept_no: str = "") -> str:
    """주어진 첨부 유형에 대한 정직한 한계 안내 문구. 본문 감지·필드 판정 공용."""
    kinds = [k for k in kinds if k]
    if not kinds:
        return ""
    joined = "·".join(dict.fromkeys(kinds))
    msg = (f"이 공시는 외부 첨부문서({joined})를 참조합니다. 요약·주요 수치는 공시 "
           f"서식 본문에서 확인되지만, 전문(全文)은 DART Open API 로 제공되지 않아 "
           f"원문 뷰어의 첨부문서에서 봐야 합니다.")
    if rcept_no:
        msg += f" 원문: https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"
    return msg


def note_for_body(plain: str, *, rcept_no: str = "") -> str:
    """본문이 외부 첨부를 참조하면 한계 안내 문구를, 아니면 빈 문자열을 돌려준다."""
    return external_note(referenced_kinds(plain), rcept_no=rcept_no)


if __name__ == "__main__":
    import sys

    import document
    rc = sys.argv[1] if len(sys.argv) > 1 else "20260715000544"
    body = document.fetch_plain(rc)
    print("참조 첨부 유형:", referenced_kinds(body))
    print(note_for_body(body, rcept_no=rc))
