"""확장기능 #2 — 감사의견 · 핵심감사사항(KAM) · 감사인 이력.

## 왜 정형 필드가 반가운가

기획서 난제 #6(완곡어법)은 "존속능력 유의적 의문" 같은 표현이 서술 속에 묻혀 있다는
문제였다. 그런데 `accnutAdtorNmNdAdtOpinion` 는 **정형 필드로 준다**:

    adt_opinion              감사의견 (적정/한정/부적정/의견거절)
    emphs_matter             강조사항
    core_adt_matter          핵심감사사항(KAM)
    adt_reprt_spcmnt_matter  특기사항
    adtor                    감사인

원문 파싱 없이 감사의견 상태를 알 수 있다. 남는 일은 **해석**이다.

## ⚠️ 기수(期) 구분이 이 기능의 핵심 위험

응답은 당기·전기·전전기를 **한꺼번에** 돌려준다:

    만호제강  제71기 (전전기)  의견거절     ← 과거
    삼부토건  제72기 (당기)    의견거절     ← 현재

기수를 안 보고 "의견거절" 만 집으면 **3년 전 일을 현재 상태로 보고**하게 된다.
회사의 신용에 직결되는 사실이라 절대 뭉개면 안 된다. 여기서는 당기/전기/전전기를
분리해 담고, '현재 상태' 는 **당기만** 근거로 삼는다.

## 표기 흔들림

같은 '없음' 이 `-`, `해당사항 없음`, `특기사항 없음`, `None` 으로 온다. 강조사항 칸에
`주13)` 처럼 **주석 번호만** 적힌 경우도 있다(내용은 주석에 있어 이 API 로는 못 본다).
그런 건 '있음' 으로 세되 **내용 확인 불가**로 표시한다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from dart_client import DartClient

REPRT_ANNUAL = "11011"

# '없음' 의 여러 표기. 이걸 안 걸면 "강조사항 있음" 이 무의미하게 부풀려진다.
EMPTY_MARKERS = ("-", "", "none", "해당사항없음", "해당없음", "없음",
                 "특기사항없음", "해당사항 없음", "기재생략")

# 내용 없이 주석 번호만 적힌 경우: "주13)", "주석 39", "주3), 주15)"
RE_NOTE_ONLY = re.compile(r"^(주석?\s*\d+\s*\)?[,\s]*)+$")

# 계속기업 불확실성 — 감사보고서에서 가장 무거운 표현.
GOING_CONCERN = ("계속기업", "존속능력", "존속 능력", "going concern",
                 "중요한 불확실성", "유의적 의문")

# 기수 라벨
RE_PERIOD = re.compile(r"\((당기|전기|전전기)\)")
RE_TERM = re.compile(r"제\s*(\d+)\s*기")

OPINION_RANK = {"적정의견": 0, "한정의견": 2, "부적정의견": 3, "의견거절": 3}


def _empty(v) -> bool:
    return str(v if v is not None else "").strip().replace(" ", "").lower() in EMPTY_MARKERS


def _clean(v) -> str:
    return " ".join(str(v if v is not None else "").split()).strip()


@dataclass
class AuditRecord:
    period: str = ""            # 당기 | 전기 | 전전기 | (미상)
    term_no: int | None = None  # 제N기
    auditor: str = ""
    opinion: str = ""
    emphasis: str = ""
    kam: str = ""
    special: str = ""
    year: str = ""

    @property
    def adverse(self) -> bool:
        return OPINION_RANK.get(self.opinion, 0) >= 2

    @property
    def going_concern(self) -> bool:
        blob = f"{self.emphasis} {self.kam} {self.special}"
        return any(k in blob for k in GOING_CONCERN)

    @property
    def emphasis_note_only(self) -> bool:
        """강조사항이 주석 번호만 적혀 내용을 알 수 없는 경우."""
        return bool(self.emphasis) and bool(RE_NOTE_ONLY.match(self.emphasis))

    def line(self) -> str:
        bits = [f"{self.period or '미상'}"]
        if self.term_no:
            bits.append(f"제{self.term_no}기")
        bits.append(self.opinion or "의견 미상")
        if self.auditor:
            bits.append(f"· {self.auditor}")
        s = " ".join(bits)
        if self.emphasis:
            s += ("\n      강조사항: " +
                  ("(주석 참조 표기만 — 내용 확인 불가)" if self.emphasis_note_only
                   else self.emphasis[:110]))
        if self.kam:
            s += f"\n      KAM: {self.kam[:110]}"
        return s


@dataclass
class AuditProfile:
    ticker: str
    company: str = ""
    records: list[AuditRecord] = field(default_factory=list)
    note: str = ""
    # 근거 접수번호. 정기보고서 응답의 rcept_no 를 모아 인용으로 내보낸다.
    rcept_nos: list[str] = field(default_factory=list)

    @property
    def current(self) -> AuditRecord | None:
        """**현재 상태는 당기만** 근거로 삼는다."""
        return next((r for r in self.records if r.period == "당기"), None)

    @property
    def history(self) -> list[AuditRecord]:
        return [r for r in self.records if r.period != "당기"]

    @property
    def auditor_changes(self) -> list[str]:
        """감사인 교체 이력. 잦은 교체는 그 자체로 확인 대상이다."""
        order = {"전전기": 0, "전기": 1, "당기": 2}
        # **기수당 감사인 하나**로 접고 나서 비교한다. 같은 기수에 연결·별도 행이 여러 개
        # 실리는데 그대로 이어 비교하면 같은 기수 안에서 '교체' 가 잡힌다.
        by_period: dict[str, str] = {}
        for r in self.records:
            if r.period in order and r.auditor and r.period not in by_period:
                by_period[r.period] = r.auditor

        seq = sorted(by_period.items(), key=lambda kv: order[kv[0]])
        return [f"{p0} {a0} → {p1} {a1}"
                for (p0, a0), (p1, a1) in zip(seq, seq[1:]) if a0 != a1]

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        cur = self.current

        if cur and cur.adverse:
            out.append(f"★ 당기 감사의견 '{cur.opinion}' — 상장 적격성에 직결되는 사안")
        if cur and cur.going_concern:
            out.append("★ 당기 감사보고서에 계속기업 관련 언급 존재")

        # 과거 이력은 **현재와 분리해서** 말한다.
        past_adverse = [r for r in self.history if r.adverse]
        if past_adverse:
            out.append("과거 비적정 이력: " +
                       ", ".join(f"{r.period} {r.opinion}" for r in past_adverse)
                       + " (현재 상태 아님)")
        past_gc = [r for r in self.history if r.going_concern]
        if past_gc and not (cur and cur.going_concern):
            out.append("과거 계속기업 언급: " +
                       ", ".join(r.period for r in past_gc) + " (당기에는 없음)")

        for ch in self.auditor_changes:
            out.append(f"감사인 교체: {ch}")

        if cur and cur.emphasis_note_only:
            out.append("강조사항이 주석 번호로만 표기됨 — 내용은 재무제표 주석 확인 필요")
        if not cur:
            out.append("당기 감사의견을 확인하지 못했습니다(정기보고서 미제출 또는 표기 상이).")
        return out

    def render(self) -> str:
        lines = [f"[감사의견] {self.company}({self.ticker})"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        for r in self.records:
            lines.append(f"  {r.line()}")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        return "\n".join(lines)


def _parse(row: dict, year: str) -> AuditRecord:
    label = _clean(row.get("bsns_year"))
    m = RE_PERIOD.search(label)
    t = RE_TERM.search(label)
    return AuditRecord(
        period=m.group(1) if m else "",
        term_no=int(t.group(1)) if t else None,
        # ⚠️ `-` 는 _clean 을 그대로 통과한다(공백만 정리하므로). 빈 값 판정은
        #    반드시 _empty 를 거쳐야 한다 — 안 그러면 "의견 미상 · -" 행이 살아남는다.
        auditor="" if _empty(row.get("adtor")) else _clean(row.get("adtor")),
        opinion="" if _empty(row.get("adt_opinion")) else _clean(row.get("adt_opinion")),
        emphasis="" if _empty(row.get("emphs_matter")) else _clean(row.get("emphs_matter")),
        kam="" if _empty(row.get("core_adt_matter")) else _clean(row.get("core_adt_matter")),
        special="" if _empty(row.get("adt_reprt_spcmnt_matter"))
                else _clean(row.get("adt_reprt_spcmnt_matter")),
        year=year,
    )


def build(ticker: str, *, year: str | None = None,
          client: DartClient | None = None, company: str = "") -> AuditProfile:
    from datetime import date

    client = client or DartClient()
    year = year or str(date.today().year - 1)
    prof = AuditProfile(ticker=ticker.zfill(6), company=company)

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    data = client.get("accnutAdtorNmNdAdtOpinion.json",
                      {"corp_code": corp_code, "bsns_year": year,
                       "reprt_code": REPRT_ANNUAL})
    if str(data.get("status")) != "000":
        prof.note = f"감사의견 조회 결과 없음 (status={data.get('status')}, {year}년 사업보고서)"
        return prof

    seen: set[tuple] = set()
    for row in data.get("list") or []:
        rec = _parse(row, year)
        prof.company = prof.company or _clean(row.get("corp_name"))
        # 의견도 감사인도 없는 행은 정보가 없다. 남겨두면 "의견 미상 · -" 로 표시되고,
        # 감사인 교체 판정에서 **허위 교체**를 만들어낸다(인덕 → '-' → 인덕).
        if not rec.opinion and not rec.auditor:
            continue
        # 연결/별도가 같은 기수로 중복 실린다 — 기수+의견+감사인으로 접는다.
        key = (rec.period, rec.term_no, rec.opinion, rec.auditor)
        if key in seen:
            continue
        seen.add(key)
        prof.records.append(rec)
        rc = str(row.get("rcept_no") or "").strip()
        if rc and rc not in prof.rcept_nos:
            prof.rcept_nos.append(rc)

    order = {"당기": 0, "전기": 1, "전전기": 2}
    prof.records.sort(key=lambda r: order.get(r.period, 9))
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "001470"
    print(build(tk).render())
