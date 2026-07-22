"""확장기능 — M&A·구조조정 이벤트 (타법인 주식·영업 양수/양도 결정).

기획서 11장이 이벤트 커버리지 확장으로 지목했으나 13개 확장에서 빠져 있던 자리다.
전부 주요사항보고서(DS005) 계열이라 distress 와 같은 방식으로 조회된다(기간 파라미터).

    otcprStkInvscrInhDecsn  타법인 주식·출자증권 양수결정   ← 지분 인수(M&A)
    otcprStkInvscrTrfDecsn  타법인 주식·출자증권 양도결정   ← 지분 매각(구조조정·자회사 정리)
    bsnInhDecsn             영업양수결정                 ← 사업부 인수
    bsnTrfDecsn             영업양도결정                 ← 사업부 매각

## 왜 필요한가

"삼성전자 영업양수도 결정 있었어?" 같은 질의는 종전에 정형화 없이 원시 공시 목록만
덤프했다(의도 미분류 → LOOKUP 폴백). M&A·구조조정은 지배구조·재무를 통째로 바꾸는
1급 신호인데, 그 규모(총자산 대비)·상대·목적이 답에 나오지 않았다.

## 신호

- **총자산 대비 규모** — 양수(`inhdtl_tast_vs`)·양도(`trfdtl_tast_vs`)·영업(`ast_rt`).
  총자산의 상당 비중을 넘는 거래는 회사의 성격 자체를 바꾼다.
- **거래대금 없음/무상양수도** — `dl_pym` 에 명시되면 지배구조 재편(계열 정리) 신호.
- **해외 대상** — 국가(`iscmp_nt`)가 국내가 아니면 리스크·회계 난도가 다르다.
- **관계** — 상대가 '자회사' 면 내부거래(계열 재편), 제3자면 외부 M&A.

## 안전

필드명을 잘못 매핑해도 값은 빈 문자열이 되고, 날짜도 내용도 없는 행은 버린다.
즉 **오매핑은 허위 데이터가 아니라 '부재' 로 떨어진다**(distress 와 동일 원칙).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

# (API, 라벨, 방향, 필드 매핑)
#   방향: "in" = 양수(사들임) / "out" = 양도(팜)
EVENT_SPECS = [
    ("otcprStkInvscrInhDecsn", "타법인 주식 양수", "in", {
        "date": "bddd", "target": "iscmp_cmpnm", "counterparty": "dlptn_cmpnm",
        "amount": "inhdtl_inhprc", "assetRatio": "inhdtl_tast_vs",
        "relation": "dlptn_rl_cmpn", "stake": "atinh_eqrt", "purpose": "inh_pp",
        "country": "iscmp_nt", "extEval": "exevl_atn", "extEvalBy": "exevl_intn",
        "payment": "dl_pym"}),
    ("otcprStkInvscrTrfDecsn", "타법인 주식 양도", "out", {
        "date": "bddd", "target": "dlptn_cmpnm",
        "amount": "trfdtl_trfprc", "assetRatio": "trfdtl_tast_vs",
        "relation": "dlptn_rl_cmpn", "purpose": "trf_pp",
        "extEval": "exevl_atn", "extEvalBy": "exevl_intn", "payment": "dl_pym"}),
    ("bsnInhDecsn", "영업 양수", "in", {
        "date": "bddd", "target": "inh_bsn", "amount": "inh_prc",
        "assetRatio": "ast_rt", "salesRatio": "sl_rt", "debtRatio": "dbt_rt",
        "purpose": "inh_pp", "effect": "inh_af"}),
    ("bsnTrfDecsn", "영업 양도", "out", {
        "date": "bddd", "target": "trf_bsn", "amount": "trf_prc",
        "assetRatio": "ast_rt", "salesRatio": "sl_rt", "debtRatio": "dbt_rt",
        "purpose": "trf_pp", "effect": "trf_af"}),
]

# 총자산 대비 이 비율을 넘으면 '중대 거래' 로 표시한다(회사 성격을 바꿀 규모).
MATERIAL_ASSET_RATIO = 30.0


def _text(v) -> str:
    t = " ".join(str(v if v is not None else "").split()).strip()
    return "" if t == "-" else t


def _kdate(v) -> str:
    d = "".join(ch for ch in str(v or "") if ch.isdigit())
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) >= 8 else _text(v)


def _num(v):
    s = str(v if v is not None else "").replace(",", "").strip().rstrip("%")
    if s in ("", "-"):
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return None if f != f else f


def _won(v) -> str:
    n = _num(v)
    if n is None:
        return _text(v)
    if abs(n) >= 1e8:
        return f"{n/1e8:,.1f}억원"
    return f"{n:,.0f}원"


@dataclass
class MnaEvent:
    kind: str
    direction: str          # in / out
    rcept_no: str
    date: str = ""
    fields: dict[str, str] = field(default_factory=dict)

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    @property
    def asset_ratio(self) -> float | None:
        return _num(self.fields.get("assetRatio"))

    @property
    def material(self) -> bool:
        r = self.asset_ratio
        return r is not None and r >= MATERIAL_ASSET_RATIO

    @property
    def cross_border(self) -> bool:
        c = self.fields.get("country", "")
        return bool(c) and all(k not in c for k in ("한국", "대한민국", "국내"))

    @property
    def no_consideration(self) -> bool:
        pay = self.fields.get("payment", "")
        return any(k in pay for k in ("무상", "거래대금 없", "대금 없"))

    def line(self) -> str:
        arrow = "◀ 매입" if self.direction == "in" else "▶ 매각"
        mark = "★ " if self.material else ""
        head = f"{mark}{self.date or '?'}  [{self.kind}] {arrow}"
        tgt = self.fields.get("target", "")
        if tgt:
            head += f"  대상: {tgt[:60]}"
        amt = self.fields.get("amount")
        if amt:
            head += f"\n        금액: {_won(amt)}"
            r = self.asset_ratio
            if r is not None:
                head += f" (총자산 대비 {r:.1f}%)"
        for key, label in (("relation", "관계"), ("stake", "양수후 지분율(%)"),
                           ("salesRatio", "매출 대비(%)"), ("purpose", "목적"),
                           ("effect", "기대효과"), ("extEvalBy", "외부평가기관"),
                           ("payment", "대금")):
            v = self.fields.get(key)
            if v:
                head += f"\n        {label}: {v[:100]}"
        return head


@dataclass
class MnaProfile:
    ticker: str
    company: str = ""
    period: tuple[str, str] = ("", "")
    events: list[MnaEvent] = field(default_factory=list)
    note: str = ""

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        if not self.events:
            return out
        # S6 — 외부평가가 수반된 거래는 평가보고서 전문이 외부 첨부(PDF)에 있다.
        #      평가기관·의견 요약은 공시 본문/JSON 에 있으므로 그만큼은 답하고,
        #      전문은 읽을 수 없음을 정직하게 밝힌다(PDF 파서·스크래핑 없이).
        evaluated = [e for e in self.events
                     if e.fields.get("extEval", "").startswith("예")]
        if evaluated:
            import attachments
            orgs = sorted({e.fields.get("extEvalBy", "") for e in evaluated
                           if e.fields.get("extEvalBy")})
            org_s = f"평가기관 {', '.join(orgs)} · " if orgs else ""
            out.append(f"외부평가 수반 거래 {len(evaluated)}건 — {org_s}"
                       + attachments.external_note(["외부평가보고서"]))
        ins = [e for e in self.events if e.direction == "in"]
        outs = [e for e in self.events if e.direction == "out"]
        by_kind: dict[str, int] = {}
        for e in self.events:
            by_kind[e.kind] = by_kind.get(e.kind, 0) + 1
        out.append("M&A·구조조정 이벤트: "
                   + ", ".join(f"{k} {v}건" for k, v in by_kind.items()))
        material = [e for e in self.events if e.material]
        if material:
            out.append("★ 총자산 대비 중대 거래: " + ", ".join(
                f"{e.fields.get('target','대상')[:20]}({e.asset_ratio:.0f}%, {e.date})"
                for e in material[:4]))
        xb = [e for e in self.events if e.cross_border]
        if xb:
            out.append("해외 대상 거래: " + ", ".join(
                f"{e.fields.get('target','대상')[:20]}({e.fields.get('country','')})"
                for e in xb[:4]))
        nc = [e for e in self.events if e.no_consideration]
        if nc:
            out.append("무상양수도(계열 재편 신호): " + ", ".join(
                f"{e.fields.get('target','대상')[:20]}({e.date})" for e in nc[:4]))
        if ins and outs:
            out.append(f"양수 {len(ins)}건 · 양도 {len(outs)}건 — 포트폴리오 재편 진행")
        return out

    def render(self, limit: int = 12) -> str:
        lines = [f"[M&A·구조조정] {self.company}({self.ticker}) · "
                 f"{self.period[0]}~{self.period[1]}"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        if not self.events:
            lines.append("  해당 기간 타법인 주식·영업 양수도 등 M&A 공시가 없습니다.")
            return "\n".join(lines)
        for e in self.events[:limit]:
            lines.append(f"  {e.line()}")
            lines.append(f"        {e.url}")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        return "\n".join(lines)


def build(ticker: str, *, begin: str = "20230101", end: str | None = None,
          client: DartClient | None = None, company: str = "") -> MnaProfile:
    client = client or DartClient()
    end = end or date.today().strftime("%Y%m%d")
    prof = MnaProfile(ticker=ticker.zfill(6), company=company, period=(begin, end))

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    for api, label, direction, mapping in EVENT_SPECS:
        try:
            data = client.get(f"{api}.json", {"corp_code": corp_code,
                                              "bgn_de": begin, "end_de": end})
        except Exception:
            continue
        if str(data.get("status")) != "000":
            continue
        for row in data.get("list") or []:
            prof.company = prof.company or _text(row.get("corp_name"))
            fields = {}
            for key, src in mapping.items():
                if key == "date":
                    continue
                v = _text(row.get(src))
                if v:
                    fields[key] = v
            when = _kdate(row.get(mapping.get("date", "")))
            if not when and not fields:      # 빈 행 폐기 — 허위 부재 방지
                continue
            prof.events.append(MnaEvent(
                kind=label, direction=direction,
                rcept_no=_text(row.get("rcept_no")), date=when, fields=fields))

    prof.events.sort(key=lambda e: e.date, reverse=True)
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "298670"   # 씨엑스아이
    print(build(tk).render())
