"""확장기능 #5·#6·#8 — 지배구조 프로필.

세 API 를 하나로 묶는다. 각각은 작지만 **같은 질문**에 답하기 때문이다:
"이 회사를 누가 지배하고, 그 지배력이 어떻게 변해왔고, 경영진은 얼마를 가져가는가."

    #5 hyslrChgSttus  최대주주 변동현황
    #8 mrhlSttus      소액주주 현황
    #6 indvdlByPay    이사·감사 개인별 보수 (5억 이상)

## 읽히는 이야기 (실측: 삼부토건)

    2017-09-16  (주)디에스티로봇외(3인)  32.83%  회생회사 M&A인수
    ...
    2024-08-12  (주)디와이디             7.77%  장내매도

최대주주 지분이 7년에 걸쳐 32.83% → 7.77% 로 내려왔고, 마지막 변동 원인이 **장내매도**다.
같은 회사의 감사의견은 당기 **의견거절**(#2). 두 사실은 따로 보면 각각 하나의 항목이지만
같이 보면 하나의 이야기다 — **이게 에이전트가 사람보다 잘할 수 있는 일**이다.

## ⚠️ 빈 행

변동이 없으면 모든 칸이 `-` 인 행 하나가 온다(삼성전자). 이걸 '변동 1건' 으로 세면
"최대주주가 바뀌었다" 는 정반대 사실이 된다. 앞서 감사의견에서도 같은 실수를 했다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

REPRT_ANNUAL = "11011"

# 변동 원인 분류 — 지배력 이전의 성격이 다르다.
CAUSE_TAGS = {
    "매도": "지분 매각", "매각": "지분 매각", "처분": "지분 매각",
    "담보": "담보권 실행", "반대매매": "담보권 실행", "질권": "담보권 실행",
    "M&A": "인수", "인수": "인수", "양수": "인수", "양도": "지분 이전",
    "증자": "증자 희석", "전환": "전환 희석", "상속": "상속·증여", "증여": "상속·증여",
    "회생": "회생절차",
}


def _num(v):
    t = str(v if v is not None else "").replace(",", "").replace("%", "").strip()
    if not t or t == "-":
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _text(v):
    t = " ".join(str(v if v is not None else "").split()).strip()
    return "" if t == "-" else t


def _kdate(v) -> str:
    d = "".join(ch for ch in str(v or "") if ch.isdigit())
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) >= 8 else _text(v)


@dataclass
class OwnerChange:
    date: str
    holder: str
    shares: float | None
    stake_pct: float | None
    cause: str = ""

    @property
    def cause_tag(self) -> str:
        for key, tag in CAUSE_TAGS.items():
            if key in self.cause:
                return tag
        return ""

    def line(self) -> str:
        s = f"{self.date or '?'}  {self.holder}"
        if self.stake_pct is not None:
            s += f"  {self.stake_pct:.2f}%"
        if self.cause:
            s += f"  — {self.cause}"
            if self.cause_tag:
                s += f" [{self.cause_tag}]"
        return s


@dataclass
class Compensation:
    name: str
    position: str
    total: float | None
    note: str = ""


@dataclass
class GovernanceProfile:
    ticker: str
    company: str = ""
    year: str = ""
    owner_changes: list[OwnerChange] = field(default_factory=list)
    minority_holders: int | None = None       # 소액주주 수
    minority_stake_pct: float | None = None   # 소액주주 보유비율
    pay: list[Compensation] = field(default_factory=list)
    note: str = ""
    # 근거 접수번호. 정기보고서 응답의 rcept_no 를 모아 인용으로 내보낸다.
    rcept_nos: list[str] = field(default_factory=list)

    @property
    def current_owner(self) -> OwnerChange | None:
        return self.owner_changes[-1] if self.owner_changes else None

    @property
    def signals(self) -> list[str]:
        out: list[str] = []

        if self.owner_changes:
            first, last = self.owner_changes[0], self.owner_changes[-1]
            out.append(f"최대주주 변동 {len(self.owner_changes)}회 기록 "
                       f"({first.date} ~ {last.date})")
            if first.stake_pct is not None and last.stake_pct is not None:
                delta = last.stake_pct - first.stake_pct
                if abs(delta) >= 5:
                    arrow = "확대" if delta > 0 else "축소"
                    out.append(f"최대주주 지분 {first.stake_pct:.2f}% → {last.stake_pct:.2f}% "
                               f"({delta:+.2f}%p, {arrow})")
            if last.stake_pct is not None and last.stake_pct < 15:
                out.append(f"★ 현재 최대주주 지분 {last.stake_pct:.2f}% — "
                           f"경영권 안정성·분쟁 가능성 확인 필요")
            tags = {c.cause_tag for c in self.owner_changes if c.cause_tag}
            if "담보권 실행" in tags:
                out.append("★ 담보권 실행에 의한 최대주주 변동 이력 — 대주주 자금사정 신호")
            if len(self.owner_changes) >= 5:
                out.append(f"최대주주가 {len(self.owner_changes)}회 바뀜 — 지배구조 불안정")

        if self.minority_stake_pct is not None:
            out.append(f"소액주주 보유비율 {self.minority_stake_pct:.2f}%"
                       + (f" ({self.minority_holders:,}명)" if self.minority_holders else ""))
            if self.minority_stake_pct >= 90:
                out.append("소액주주 비중이 매우 높음 — 최대주주 지배력이 낮고 "
                           "오버행·경영권 이슈에 민감")

        if self.pay:
            top = max(self.pay, key=lambda p: p.total or 0)
            if top.total:
                out.append(f"보수 최고액 {top.name}({top.position}) "
                           f"{top.total/1e8:,.1f}억 · 5억 이상 {len(self.pay)}명")
        return out

    def render(self) -> str:
        lines = [f"[지배구조] {self.company}({self.ticker}) · {self.year}년 사업보고서 기준"]
        if self.note:
            lines.append(f"  ※ {self.note}")

        if self.owner_changes:
            lines.append("  최대주주 변동:")
            for c in self.owner_changes[-8:]:
                lines.append(f"    {c.line()}")
        else:
            lines.append("  최대주주 변동: 기록 없음")

        if self.pay:
            lines.append("  보수 5억 이상:")
            for p in sorted(self.pay, key=lambda x: -(x.total or 0))[:5]:
                amt = f"{p.total/1e8:,.1f}억" if p.total else "미상"
                lines.append(f"    {p.name} ({p.position}) {amt}")

        for s in self.signals:
            lines.append(f"  ▶ {s}")
        return "\n".join(lines)


def build(ticker: str, *, year: str | None = None,
          client: DartClient | None = None, company: str = "") -> GovernanceProfile:
    client = client or DartClient()
    year = year or str(date.today().year - 1)
    prof = GovernanceProfile(ticker=ticker.zfill(6), company=company, year=year)

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    base = {"corp_code": corp_code, "bsns_year": year, "reprt_code": REPRT_ANNUAL}

    # #5 최대주주 변동
    d = client.get("hyslrChgSttus.json", base)
    for row in (d.get("list") or []) if str(d.get("status")) == "000" else []:
        prof.company = prof.company or _text(row.get("corp_name"))
        rc = str(row.get("rcept_no") or "").strip()
        if rc and rc not in prof.rcept_nos:
            prof.rcept_nos.append(rc)
        holder = _text(row.get("mxmm_shrholdr_nm"))
        when = _kdate(row.get("change_on"))
        # 변동이 없으면 전 칸이 '-' 인 행 하나가 온다. 세면 "최대주주가 바뀌었다" 는
        # 정반대 사실이 된다.
        if not holder and not when:
            continue
        prof.owner_changes.append(OwnerChange(
            date=when, holder=holder or "(미상)",
            shares=_num(row.get("posesn_stock_co")),
            stake_pct=_num(row.get("qota_rt")),
            cause=_text(row.get("change_cause"))))
    prof.owner_changes.sort(key=lambda c: c.date)

    # #8 소액주주
    d = client.get("mrhlSttus.json", base)
    for row in (d.get("list") or []) if str(d.get("status")) == "000" else []:
        prof.company = prof.company or _text(row.get("corp_name"))
        rc = str(row.get("rcept_no") or "").strip()
        if rc and rc not in prof.rcept_nos:
            prof.rcept_nos.append(rc)
        if _text(row.get("se")) != "소액주주":
            continue
        prof.minority_holders = int(_num(row.get("shrholdr_co")) or 0) or None
        prof.minority_stake_pct = _num(row.get("hold_stock_rate"))

    # #6 개인별 보수(5억 이상)
    d = client.get("indvdlByPay.json", base)
    for row in (d.get("list") or []) if str(d.get("status")) == "000" else []:
        name = _text(row.get("nm"))
        amount = _num(row.get("mendng_totamt"))
        if not name and amount is None:
            continue                       # 해당자 없음 행
        prof.pay.append(Compensation(name=name or "(미상)",
                                     position=_text(row.get("ofcps")),
                                     total=amount,
                                     note=_text(row.get("mendng_totamt_ct_incls_mendng"))))
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "001470"
    print(build(tk).render())
