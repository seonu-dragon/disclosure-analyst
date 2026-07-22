"""확장기능 #1 — 조달자금 실제 사용 추적 ("약속 대비 이행").

## 왜 이게 차별화인가

발행 공시는 **"운영자금 100억을 조달하겠다"** 고 말한다. 그 돈을 실제로 어디에 썼는지는
**1~2년 뒤 정기보고서**의 「사모(공모)자금의 사용내역」에 실린다. 두 문서는 시점도
종류도 다르고, 사람이 이어보지 않으면 그냥 지나간다.

    발행 시점 (수시공시 DS005)  →  fundingMix: 운영자금 100%
                                    ↓  1~2년
    사후 (정기보고서 DS002)      →  실제: 원부자재 매입 외, 계획의 40%만 집행

**검색 도구는 이걸 못 한다.** 공시를 찾아주는 것과, 시점을 넘어 약속과 결과를 잇는 것은
다른 일이다. 기획서의 "질문 → 근거 → 행동 가능한 답" 구조에 정확히 맞는 기능이다.

## 데이터

- `prvsrpCptalUseDtls` — 사모자금 사용내역
- `pssrpCptalUseDtls` — 공모자금 사용내역

두 API 의 필드 구성이 조금 다르다(공모는 계획 필드가 비어 오는 경우가 있다). 없는 값을
0 으로 채우지 않고 **미기재로 구분**한다 — 0 과 '안 적음' 은 다른 사실이다.

## 신호 판정

1. **목적 변경** — 계획 용도와 실제 용도가 다르다
2. **금액 괴리** — 실제 집행액이 계획 조달액에 크게 못 미친다
3. **사유 미기재** — 괴리가 있는데 `dffrnc_occrrnc_resn` 이 공란

3번이 특히 중요하다. 규정은 차이가 나면 사유를 적게 돼 있는데, 비어 있는 건이 실제로 있다
(HLB이노베이션: 계획 250억 → 실제 100억, 사유 '-'). **미집행 잔액일 수도 있으므로
단정하지 않고 "확인 필요" 로 표시한다.**
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

REPRT_ANNUAL = "11011"
# 계획 대비 이 비율 미만이면 괴리로 본다. 미집행 잔액일 수 있어 단정하지 않는다.
SHORTFALL_RATIO = 0.7


def _num(s):
    t = str(s if s is not None else "").replace(",", "").strip()
    if not t or t in ("-", "None"):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _text(s):
    t = str(s if s is not None else "").strip()
    return None if t in ("-", "", "None") else t


# 자금 용도 범주 사전. 계획은 범주 라벨로, 실제는 자유서술로 오기 때문에
# **범주 단위로 견줘야** 한다. 키워드가 하나라도 맞으면 그 범주로 본다.
PURPOSE_CATEGORIES: dict[str, tuple[str, ...]] = {
    "운영": ("운영", "운용", "원부자재", "원자재", "매입", "인건비", "급여", "퇴직연금",
             "ERP", "경비", "임차", "마케팅", "연구", "개발", "R&D"),
    "시설": ("시설", "공장", "설비", "장비", "증설", "건축", "부동산", "토지", "사옥"),
    "타법인": ("타법인", "지분", "인수", "자회사", "출자", "M&A", "주식취득", "편입"),
    "채무상환": ("채무", "상환", "차입금", "사채상환", "borrow"),
    "영업양수": ("영업양수", "사업양수", "양수"),
}


def _categories(text: str) -> set[str]:
    t = (text or "").lower()
    return {cat for cat, keys in PURPOSE_CATEGORIES.items()
            if any(k.lower() in t for k in keys)}


@dataclass
class CapitalUse:
    corp_name: str
    kind: str                       # 사모 | 공모
    security: str = ""              # 유상증자 / 전환사채 등
    tranche: str = ""               # 회차
    pay_date: str = ""              # 납입일
    plan_purpose: str | None = None
    plan_amount: float | None = None
    real_purpose: str | None = None
    real_amount: float | None = None
    diff_reason: str | None = None
    year: str = ""

    @property
    def purpose_changed(self) -> bool | None:
        """계획 용도와 실제 용도가 **다른 범주**인가.

        ⚠️ 문자열 비교만으로 판정하면 안 된다. 계획은 보통 **범주 라벨**("운영자금")이고
        실제는 **자유서술 상세**("퇴직연금, ERP개발, 원부자재 매입")라, 글자가 다르다고
        목적이 바뀐 게 아니다. 첫 구현이 그렇게 판정해 오탐을 냈다.

        '목적 변경' 은 회사에 대한 무거운 주장이므로, **범주가 실제로 어긋날 때만**
        True 를 돌려주고 애매하면 None(판단 보류)으로 둔다.
        """
        if not self.plan_purpose or not self.real_purpose:
            return None

        a = self.plan_purpose.replace(" ", "").replace("\n", "")
        b = self.real_purpose.replace(" ", "").replace("\n", "")
        if a in b or b in a:
            return False

        plan_cats = _categories(a)
        real_cats = _categories(b)
        if not plan_cats or not real_cats:
            return None                     # 범주를 못 읽으면 단정하지 않는다
        if plan_cats & real_cats:
            return False                    # 같은 범주 — 상세 표현만 다르다
        return True

    @property
    def execution_ratio(self) -> float | None:
        if not self.plan_amount or self.real_amount is None:
            return None
        return self.real_amount / self.plan_amount

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        changed = self.purpose_changed
        if changed:
            out.append(f"목적 변경: 계획 '{self.plan_purpose}' → 실제 '{self.real_purpose}'")

        ratio = self.execution_ratio
        if ratio is not None and ratio < SHORTFALL_RATIO:
            out.append(f"집행 미달: 계획 {self.plan_amount/1e8:,.1f}억 → "
                       f"실제 {self.real_amount/1e8:,.1f}억 ({ratio*100:.0f}%)")
        elif ratio is not None and ratio > 1.3:
            out.append(f"계획 초과 집행: {ratio*100:.0f}%")

        has_gap = bool(changed) or (ratio is not None and
                                    (ratio < SHORTFALL_RATIO or ratio > 1.3))
        if has_gap and not self.diff_reason:
            out.append("※ 계획과 차이가 있으나 차이 발생 사유가 기재되지 않음 — 확인 필요")
        return out

    def line(self) -> str:
        head = f"{self.pay_date or '?'} [{self.kind}] {self.security}"
        if self.tranche:
            head += f" {self.tranche}회"
        plan = (f"{self.plan_purpose or '미기재'} "
                f"{self.plan_amount/1e8:,.1f}억" if self.plan_amount else
                f"{self.plan_purpose or '미기재'}")
        real = (f"{self.real_purpose or '미기재'} "
                f"{self.real_amount/1e8:,.1f}억" if self.real_amount else
                f"{self.real_purpose or '미기재'}")
        return f"{head}\n      계획: {plan}\n      실제: {real}" + (
            f"\n      사유: {self.diff_reason}" if self.diff_reason else "")


@dataclass
class CapitalUseReport:
    ticker: str
    company: str
    records: list[CapitalUse] = field(default_factory=list)
    years_checked: list[str] = field(default_factory=list)
    note: str = ""
    # 근거 접수번호. 정기보고서 응답의 rcept_no 를 모아 인용으로 내보낸다.
    rcept_nos: list[str] = field(default_factory=list)

    @property
    def flagged(self) -> list[CapitalUse]:
        return [r for r in self.records if r.signals]

    def render(self) -> str:
        lines = [f"[조달자금 사용 추적] {self.company}({self.ticker}) · "
                 f"{len(self.records)}건 (조회연도 {', '.join(self.years_checked)})"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        for r in self.records:
            lines.append(f"  {r.line()}")
            for s in r.signals:
                lines.append(f"      ▶ {s}")
        if not self.records:
            lines.append("  해당 기간 조달자금 사용내역 공시가 없습니다.")
        lines.append("")
        lines.append("※ 집행 미달은 미집행 잔액일 수 있습니다. 사용내역은 정기보고서 "
                     "기준이라 조달 직후에는 아직 실릴 수 없습니다.")
        return "\n".join(lines)


def _is_noise(rec: CapitalUse) -> bool:
    """표에 섞여 오는 비-레코드 행을 거른다.

    응답에 **합계 행과 빈 행이 그대로 들어온다.** 그대로 두면
    "합 계 155.0억" 이 하나의 조달 건처럼 보이고, 빈 행은 "? [사모] -" 로 나온다.
    """
    joined = f"{rec.real_purpose or ''} {rec.plan_purpose or ''} {rec.security}"
    if "합계" in joined.replace(" ", ""):
        return True
    # 날짜도 금액도 용도도 없으면 레코드가 아니다.
    if not rec.pay_date and rec.real_amount is None and rec.plan_amount is None \
            and not rec.real_purpose and not rec.plan_purpose:
        return True
    return False


def _parse(row: dict, kind: str, year: str) -> CapitalUse:
    return CapitalUse(
        corp_name=str(row.get("corp_name") or "").strip(),
        kind=kind,
        security=" ".join(str(row.get("se_nm") or "").split()),
        tranche=_text(row.get("tm")) or "",
        pay_date=_text(row.get("pay_de")) or "",
        plan_purpose=_text(row.get("mtrpt_cptal_use_plan_useprps")),
        plan_amount=_num(row.get("mtrpt_cptal_use_plan_prcure_amount")),
        real_purpose=_text(row.get("real_cptal_use_dtls_cn")),
        real_amount=_num(row.get("real_cptal_use_dtls_amount")),
        diff_reason=_text(row.get("dffrnc_occrrnc_resn")),
        year=year,
    )


def build(ticker: str, *, years: list[str] | None = None,
          client: DartClient | None = None, company: str = "") -> CapitalUseReport:
    client = client or DartClient()
    years = years or [str(date.today().year - 1), str(date.today().year - 2)]

    rep = CapitalUseReport(ticker=ticker.zfill(6), company=company, years_checked=years)
    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        rep.note = "DART 법인코드를 찾지 못했습니다."
        return rep

    seen: set[tuple] = set()
    for year in years:
        for api, kind in (("prvsrpCptalUseDtls", "사모"), ("pssrpCptalUseDtls", "공모")):
            data = client.get(f"{api}.json", {"corp_code": corp_code,
                                              "bsns_year": year,
                                              "reprt_code": REPRT_ANNUAL})
            if str(data.get("status")) != "000":
                continue
            for row in data.get("list") or []:
                rec = _parse(row, kind, year)
                rep.company = rep.company or rec.corp_name
                if _is_noise(rec):
                    continue
                # 같은 조달 건이 연도별 보고서에 반복 실린다 — 중복 제거.
                # ⚠️ 종류 표기가 회사 입력값이라 흔들린다(같은 건이 '스펙합병'/'스팩합병'
                #    으로 두 번 실린 사례). 종류를 키에 그대로 쓰면 중복이 살아남으므로
                #    **납입일 + 금액**을 1차 키로 쓴다.
                key = (rec.kind, rec.pay_date, rec.real_amount, rec.plan_amount)
                if key in seen:
                    continue
                seen.add(key)
                rep.records.append(rec)
                rc = str(row.get("rcept_no") or "").strip()
                if rc and rc not in rep.rcept_nos:
                    rep.rcept_nos.append(rc)

    rep.records.sort(key=lambda r: r.pay_date, reverse=True)
    return rep


def link_to_issuance(ticker: str, *, conn=None, client: DartClient | None = None) -> list[str]:
    """발행 시점의 자금목적(인덱스)과 사후 사용내역을 잇는다.

    이게 이 기능의 핵심이다 — 두 소스를 잇지 않으면 '약속 대비 이행' 이 성립하지 않는다.
    다만 **납입일 기준 매칭이 항상 되지는 않는다**(사용내역의 납입일 표기가 '2024.06.28'
    처럼 점 구분이고, 발행 공시의 납입일과 하루 이틀 어긋나는 경우도 있다).
    매칭 실패는 조용히 넘기지 않고 결과에 남긴다.
    """
    import index_store

    conn = conn or index_store.connect()
    client = client or DartClient()
    rep = build(ticker, client=client)
    events = index_store.query_events(conn, ticker=ticker.zfill(6), limit=200)

    out: list[str] = []
    for rec in rep.records:
        pay = rec.pay_date.replace(".", "-")
        match = next((e for e in events
                      if e["values"].get("paymentDate") == pay), None)
        if not match:
            out.append(f"{rec.pay_date} {rec.security}: 발행 공시와 매칭되지 않음 "
                       f"(인덱스 기간 밖이거나 납입일 표기 상이)")
            continue
        mix = match["values"].get("fundingMix")
        out.append(f"{rec.pay_date} {rec.security}: 발행 시 목적 {mix} → "
                   f"실제 '{rec.real_purpose or '미기재'}'")
    return out


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "340360"
    print(build(tk).render())
