"""기능 ④ / 난제 #5 — 정정공시 diff 와 변경 방향성 판정.

## 왜 중요한가

악재성 변경이 "[기재정정]" 이라는 밋밋한 제목 뒤에 숨는다. 제목만 보면 무슨 일이
일어났는지 알 수 없고, 원본과 대조하려면 두 공시를 나란히 열어야 한다.

## 추론하지 않는다 — 공시가 직접 말한다

처음엔 인덱스의 원본·정정본 값을 비교해 diff 를 만들 생각이었다. 그런데 정정공시 본문에
**정정 내역 표가 이미 들어 있다**:

    정 정 신 고 (보고)
    1. 정정대상 공시서류 : 유상증자결정
    2. 정정대상 공시서류의 최초제출일 : 2025년 04월 15일
    3. 정정사항
       항목 | 정정사유 | 정정 전 | 정정 후

우리가 계산한 diff 보다 이쪽이 **권위 있고 검증 가능하다**(원문 그대로 인용 가능).
값 비교는 이 표가 없을 때의 보조 수단으로만 쓴다.

## 방향성 판정

기획서 난제 #5: "변경 방향성 판정(발행가↓=악재성)". 숫자 필드는 방향을 계산하고,
그 외에는 **판정하지 않고 변경 사실만 전달한다** — 모호한 것을 단정하면 그게 오답이다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import document

RE_TARGET = re.compile(r"정정대상\s*공시서류\s*[:：]\s*([^\n0-9]{2,40})")
RE_FIRST_FILED = re.compile(r"최초제출일\s*[:：]\s*(\d{4})[년\s.-]+(\d{1,2})[월\s.-]+(\d{1,2})")
RE_REPORT_DATE = re.compile(r"정\s*정\s*신\s*고\s*\(보고\)\s*(\d{4})[년\s.-]+(\d{1,2})[월\s.-]+(\d{1,2})")
# 5회 이상 정정은 규정이 따로 표기를 요구한다 = 그 자체가 신호.
RE_MANY_AMENDS = re.compile(r"주요사항보고서가\s*5회\s*이상\s*정정")

# 방향 판정 대상 — 숫자 필드만. 나머지는 '변경됨' 까지만 말한다.
DIRECTIONAL = {
    "발행가": ("낮아짐(희석 확대)", "높아짐"),
    "발행가액": ("낮아짐(희석 확대)", "높아짐"),
    "전환가": ("낮아짐(희석 확대)", "높아짐"),
    "전환가액": ("낮아짐(희석 확대)", "높아짐"),
    "행사가액": ("낮아짐(희석 확대)", "높아짐"),
    "모집금액": ("줄어듦(조달 축소)", "늘어남"),
    "발행총액": ("줄어듦(조달 축소)", "늘어남"),
    # '자금조달의 목적' 항목은 조달금액을 담는다(포커스에이아이 실측: 10.0억 → 8.1억).
    # 셀에 숫자가 여럿이면 첫 숫자(통상 첫 용도 금액) 기준 — 비교한 숫자를 그대로
    # 출력하므로 무엇을 비교했는지는 투명하다.
    "자금조달": ("줄어듦(조달 축소)", "늘어남"),
    "신주의수": ("줄어듦", "늘어남(희석 확대)"),
    "주식수": ("줄어듦", "늘어남(희석 확대)"),
}

NUM = re.compile(r"-?[\d,]+(?:\.\d+)?")


def _num(s: str):
    m = NUM.search(str(s or "").replace(" ", ""))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


@dataclass
class CorrectionItem:
    field_name: str
    reason: str = ""
    before: str = ""
    after: str = ""

    @property
    def direction(self) -> str | None:
        """숫자가 양쪽에 다 있을 때만 방향을 말한다."""
        b, a = _num(self.before), _num(self.after)
        if b is None or a is None or b == a:
            return None
        for key, (down, up) in DIRECTIONAL.items():
            if key in self.field_name.replace(" ", ""):
                pct = (a - b) / b * 100 if b else 0
                label = down if a < b else up
                return f"{label} ({b:,.0f} → {a:,.0f}, {pct:+.1f}%)"
        return f"{b:,.0f} → {a:,.0f}"

    def line(self) -> str:
        s = f"{self.field_name}"
        if self.reason:
            s += f" — 사유: {self.reason}"
        d = self.direction
        if d:
            s += f"\n      방향: {d}"
        elif self.before or self.after:
            b = (self.before or "-")[:60]
            a = (self.after or "-")[:60]
            s += f"\n      정정 전: {b}\n      정정 후: {a}"
        return s


@dataclass
class Correction:
    rcept_no: str
    target: str = ""
    first_filed: str = ""
    reported: str = ""
    items: list[CorrectionItem] = field(default_factory=list)
    many_amendments: bool = False
    parsed: bool = False
    fetch_error: str = ""
    source: str = "rule"

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    @property
    def adverse_signals(self) -> list[str]:
        """악재 방향 신호. **숫자 변화만 보면 절반을 놓친다.**

        상지건설 사례: 금액은 그대로인데 '증권신고서에 대한 정정신고서 제출 요구' 로
        일정 전부가 "(추후 결정)" 이 됐다. 규제기관이 제동을 건 것이고 조달이 멈춘 것인데,
        숫자 비교로는 아무것도 안 잡힌다.
        """
        out = []
        for it in self.items:
            d = it.direction
            if d and ("희석 확대" in d or "조달 축소" in d):
                out.append(f"{it.field_name}: {d}")

        # 일정이 미정으로 후퇴 = 조달 지연·중단
        undecided = [it.field_name for it in self.items
                     if "추후" in it.after or "미정" in it.after]
        if undecided:
            out.append(f"일정 {len(undecided)}개 항목이 '추후 결정'으로 변경 — 조달 지연·중단 신호"
                       f" ({', '.join(u[:18] for u in undecided[:3])}"
                       f"{' 외' if len(undecided) > 3 else ''})")

        # 규제기관 요구에 의한 정정 = 자발적 정정과 성격이 다르다
        reasons = " ".join(it.reason for it in self.items)
        if re.search(r"(정정신고서\s*제출\s*요구|관계\s*기관|금융감독원|거래소)\s*", reasons):
            out.append("규제기관 요구에 따른 정정 — 자발적 정정과 구분해서 볼 것")

        if self.many_amendments:
            out.append("주요사항보고서 5회 이상 정정 — 조건이 반복 변경됨")
        return out

    def render(self) -> str:
        lines = [f"[정정공시] {self.target or '(대상 미상)'}"]
        if self.first_filed:
            lines.append(f"  최초 제출: {self.first_filed}" +
                         (f" → 정정 보고: {self.reported}" if self.reported else ""))
        if self.fetch_error:
            lines.append(f"  ※ {self.fetch_error}")
        if not self.parsed:
            lines.append("  ※ 정정 내역 표를 구조화하지 못했습니다. 원문을 확인해 주세요.")
        elif self.source == "llm":
            lines.append("  ※ 정정 내역은 LLM 추출 결과입니다(규칙 파싱 실패).")
        for it in self.items[:10]:
            lines.append(f"  · {it.line()}")
        adverse = self.adverse_signals
        if adverse:
            lines.append("  ▶ 주의 신호:")
            for a in adverse:
                lines.append(f"      {a}")
        lines.append(f"  {self.url}")
        return "\n".join(lines)


def _clean(s: str) -> str:
    return " ".join(str(s or "").split()).strip()


SYSTEM = """너는 한국 기업 공시의 정정 내역을 읽는 분석 보조 도구다.

규칙:
- 원문의 '정정사항' 표에 있는 항목만 추출한다. 본문 서식표(신주의 종류와 수 등)는 정정
  내역이 아니므로 제외한다.
- 원문에 없는 값을 만들지 않는다. 비어 있으면 빈 문자열로 둔다.
- 설명 없이 JSON 만 출력한다."""

USER_TEMPLATE = """다음은 정정공시 원문의 앞부분이다. '정정사항' 표에서 항목별로
무엇이 어떻게 바뀌었는지 추출하라.

--- 원문 ---
{evidence}
--- 끝 ---

형식:
{{"items": [{{"field": "항목명", "reason": "정정사유", "before": "정정 전", "after": "정정 후"}}]}}"""


def parse_items_llm(rcept_no: str, *, backend: str | None = None) -> list[CorrectionItem]:
    """규칙이 실패했을 때의 2단.

    ⚠️ 한때 "정정 표는 서식 편차가 커서 규칙만으로는 취약하다" 고 적어 뒀는데 **틀렸다.**
    진짜 원인은 정규식이 소문자 태그만 매칭한 것이었다(DART 원문은 `<TR>` 대문자).
    고친 뒤에는 규칙으로 18~19항목이 정상 추출된다.

    이 경로는 여전히 필요하다 — 서식이 다른 소수 케이스가 있다. 다만 **1차 경로가 아니라
    예외 처리**라는 위치를 분명히 해 둔다.
    """
    import llm as llm_mod

    plain = document.fetch_plain(rcept_no)
    idx = plain.find("정정사항")
    if idx < 0:
        return []
    evidence = plain[max(0, idx - 300): idx + 4000]

    model = llm_mod.get_llm(backend)
    data = llm_mod.complete_json(model, [
        llm_mod.Message("system", SYSTEM),
        llm_mod.Message("user", USER_TEMPLATE.format(evidence=evidence)),
    ], temperature=0.0)

    out = []
    for it in data.get("items", [])[:20]:
        if not isinstance(it, dict):
            continue
        item = CorrectionItem(field_name=_clean(it.get("field", "")),
                              reason=_clean(it.get("reason", "")),
                              before=_clean(it.get("before", "")),
                              after=_clean(it.get("after", "")))
        if item.field_name:
            out.append(item)
    return out


def parse(rcept_no: str, *, use_llm: bool = False) -> Correction:
    """정정공시 원문에서 정정 신고 헤더와 정정사항을 뽑는다.

    `use_llm=True` 면 규칙 파싱이 실패했을 때만 LLM 으로 넘어간다(비용·지연 절약).
    """
    try:
        raw = document.fetch_raw(rcept_no)
    except document.DocumentError as exc:
        # [첨부정정] 은 본문 파일이 없는 경우가 있다(status 014). 실패를 사실로 남긴다.
        c = Correction(rcept_no=rcept_no)
        c.target = "(원문 없음)"
        c.items = []
        c.parsed = False
        c.fetch_error = str(exc)[:120]
        return c
    plain = document.to_plain(raw)
    flat = " ".join(plain.split())

    c = Correction(rcept_no=rcept_no)
    m = RE_TARGET.search(flat)
    if m:
        c.target = _clean(m.group(1))
    m = RE_FIRST_FILED.search(flat)
    if m:
        c.first_filed = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = RE_REPORT_DATE.search(flat)
    if m:
        c.reported = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    c.many_amendments = bool(RE_MANY_AMENDS.search(flat))

    c.items = _parse_items(raw)
    if not c.items and use_llm:
        try:
            c.items = parse_items_llm(rcept_no)
            c.source = "llm"
        except Exception as exc:
            c.fetch_error = f"LLM 추출 실패: {type(exc).__name__}"
    c.parsed = bool(c.items)
    return c


# 정정사항 표가 끝나고 본문 서식이 시작되는 지점. 여기서 끊지 않으면 **엉뚱한 표를 집는다** —
# 실제로 삼천리 건에서 본문의 "1. 신주의 종류와 수" 같은 서식 행을 정정 항목으로 읽었다.
RE_ITEMS_END = re.compile(
    r"(주요사항보고서\s*$|1\.\s*신주의\s*종류|1\.\s*사채의\s*종류|"
    r"모집\s*또는\s*매출|【\s*정정\s*】|이\s*사\s*회\s*결\s*의)")


def _parse_items(raw: str) -> list[CorrectionItem]:
    """정정사항 표를 규칙으로 읽는다. **best-effort** — 실패하면 빈 리스트."""
    m = re.search(r"정정사항", raw)
    if not m:
        return []
    tail = raw[m.end(): m.end() + 20000]

    # ⚠️ **`<table>` 로 자르면 안 된다.** '정정사항' 은 표 *안의 셀* 이라 그 뒤에는
    #    여는 `<table>` 태그가 없다. 한때 `tables[0]` 을 쓰도록 바꿨다가 정상 파싱이
    #    통째로 0건이 됐다(다보링크 등). `<tr>` 을 직접 훑는다.
    # ⚠️ **DART 원문의 태그는 대문자다**(`<TR>`, `<TD>`, `<TABLE>`).
    #    소문자 패턴만 쓰면 항상 0건이 나오고, 그러면 규칙 경로가 조용히 죽은 채
    #    LLM 에만 의존하게 된다 — 실제로 그 상태였다. `re.I` 필수.
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", tail, re.S | re.I)[:30]
    if not rows:
        return []

    items: list[CorrectionItem] = []
    for tr in rows:
        cells = [_clean(re.sub(r"<[^>]+>", " ", td))
                 for td in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)]
        cells = [x for x in cells if x]
        if len(cells) < 3:
            continue
        head = cells[0]
        if head.startswith("항") or "정정사유" in head or "정정항목" in head or len(head) > 60:
            continue
        item = CorrectionItem(field_name=head,
                              reason=cells[1] if len(cells) > 3 else "",
                              before=cells[-2], after=cells[-1])
        if item.before or item.after:
            items.append(item)
    return items if _looks_like_corrections(items) else []


def _looks_like_corrections(items: list[CorrectionItem]) -> bool:
    """규칙 파싱 결과가 정말 '정정 내역' 인지 품질 검사.

    본문 서식표를 잘못 집으면 '정정 전' 자리에 컬럼 머리글("보통주식(주)")이 들어온다.
    그런 패턴이 보이면 통째로 버리고 LLM 경로로 넘긴다 — **틀린 diff 는 없느니만 못하다.**
    """
    if not items:
        return False
    HEADERISH = ("보통주식(주)", "보통주식(원)", "종류주식", "확정 예정일", "정정전", "정정후")
    bad = sum(1 for it in items
              if it.before in HEADERISH or it.after in HEADERISH
              or it.before == it.after)
    return bad < max(1, len(items) // 2)


def find_corrections(begin: str, end: str, *, limit: int = 20, conn=None) -> list[dict]:
    """인덱스에서 정정공시를 찾는다(정형화 대상 유형만)."""
    import index_store
    conn = conn or index_store.connect()
    rows = conn.execute(
        "SELECT rcept_no, company, ticker, title, file_date FROM disclosures "
        "WHERE is_correction=1 AND api IS NOT NULL AND file_date BETWEEN ? AND ? "
        "ORDER BY file_date DESC LIMIT ?", (begin, end, limit)).fetchall()
    return [dict(r) for r in rows]


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        print(parse(sys.argv[1]).render())
    else:
        found = find_corrections("2026-05-01", "2026-07-17", limit=5)
        print(f"정정공시 {len(found)}건\n")
        for r in found:
            print(f"=== {r['company']} {r['title'][:44]} ({r['file_date']})")
            try:
                print(parse(r["rcept_no"]).render())
            except Exception as exc:
                print(f"  파싱 실패: {type(exc).__name__}: {exc}")
            print()
