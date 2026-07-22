"""확장기능 #11 — 배당에 관한 사항 · #13 증자·감자 현황.

두 API 를 한 모듈에 둔다. 둘 다 **자본 정책의 시계열**이고, 같이 봐야 의미가 나기 때문이다:
배당은 주주에게 돌려준 것, 증자는 주주에게서 받아간 것이다.

    #11 alotMatter  배당에 관한 사항 (당기/전기/전전기 3개년)
    #13 irdsSttus   증자(감자) 현황 (발행 이력 전체)

## #11 응답 형태 주의

행이 **항목별**로 온다(`se` = '주당액면가액', '(연결)당기순이익', '현금배당성향' …).
값은 `thstrm`(당기)·`frmtrm`(전기)·`lwfr`(전전기) 세 칸이다.
즉 **표를 세로로 준다** — 항목명을 키로 뒤집어야 쓸 수 있다.

## 읽히는 것

- **배당성향 추이** — 이익이 늘었는데 배당이 안 늘면 유보, 반대면 환원 강화
- **무배당 전환** — 배당하다 끊으면 강한 신호
- **증자 이력의 빈도와 방식** — 제3자배정이 반복되면 지배구조·희석 이슈
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

REPRT_ANNUAL = "11011"

# 관심 항목 → 표시 라벨. `se` 값이 회사마다 미세하게 달라 부분일치로 잡는다.
DIV_KEYS = [
    ("주당액면가액", "주당 액면가"),
    ("당기순이익", "당기순이익(백만원)"),
    ("주당순이익", "주당순이익"),
    ("현금배당금총액", "현금배당 총액(백만원)"),
    ("현금배당성향", "현금배당성향(%)"),
    ("현금배당수익률", "현금배당수익률(%)"),
    ("주당 현금배당금", "주당 현금배당금"),
    ("주식배당", "주식배당"),
]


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


@dataclass
class CapitalChange:
    date: str
    style: str          # 유상증자(제3자배정) / 주식분할 / 무상증자 …
    stock_kind: str
    quantity: float | None
    par_value: float | None
    issue_price: float | None

    def line(self) -> str:
        bits = [self.date or "?", self.style or "(방식 미상)"]
        if self.stock_kind:
            bits.append(self.stock_kind)
        if self.quantity:
            bits.append(f"{self.quantity:,.0f}주")
        if self.issue_price:
            bits.append(f"발행가 {self.issue_price:,.0f}원")
        return " · ".join(bits)


@dataclass
class CapitalPolicyProfile:
    ticker: str
    company: str = ""
    year: str = ""
    dividends: dict[str, dict[str, float | None]] = field(default_factory=dict)
    changes: list[CapitalChange] = field(default_factory=list)
    note: str = ""
    rcept_nos: list[str] = field(default_factory=list)

    @property
    def signals(self) -> list[str]:
        out: list[str] = []

        payout = self.dividends.get("현금배당성향(%)") or {}
        cur, prev = payout.get("당기"), payout.get("전기")
        if cur is not None:
            out.append(f"현금배당성향 당기 {cur:.1f}%"
                       + (f" (전기 {prev:.1f}%)" if prev is not None else ""))
            if prev is not None and prev > 0 and cur == 0:
                out.append("★ 배당 중단 — 전기 배당하던 회사가 당기 무배당")
            elif prev is not None and cur - prev >= 10:
                out.append("배당성향 확대 — 주주환원 강화")

        yld = (self.dividends.get("현금배당수익률(%)") or {}).get("당기")
        if yld:
            out.append(f"현금배당수익률 {yld:.2f}%")

        if self.changes:
            styles: dict[str, int] = {}
            for c in self.changes:
                key = c.style.split("(")[0] if c.style else "미상"
                styles[key] = styles.get(key, 0) + 1
            out.append("자본 변동 이력: "
                       + ", ".join(f"{k} {v}회" for k, v in styles.items()))
            third = [c for c in self.changes if "제3자배정" in c.style]
            if len(third) >= 3:
                out.append(f"★ 제3자배정 유상증자 {len(third)}회 — 반복 희석·지배구조 확인 필요")
        return out

    def render(self, limit: int = 10) -> str:
        lines = [f"[자본 정책] {self.company}({self.ticker}) · {self.year}년 사업보고서 기준"]
        if self.note:
            lines.append(f"  ※ {self.note}")

        if self.dividends:
            lines.append("  배당 (당기 / 전기 / 전전기):")
            for label in ("주당 현금배당금", "현금배당 총액(백만원)",
                          "현금배당성향(%)", "현금배당수익률(%)"):
                row = self.dividends.get(label)
                if not row:
                    continue
                vals = " / ".join(
                    f"{row[k]:,.2f}" if row.get(k) is not None else "-"
                    for k in ("당기", "전기", "전전기"))
                lines.append(f"    {label:20s} {vals}")
        else:
            lines.append("  배당: 기재 없음")

        if self.changes:
            lines.append(f"  자본 변동 {len(self.changes)}건 (최근순):")
            for c in self.changes[:limit]:
                lines.append(f"    {c.line()}")

        for s in self.signals:
            lines.append(f"  ▶ {s}")
        return "\n".join(lines)


def build(ticker: str, *, year: str | None = None,
          client: DartClient | None = None, company: str = "") -> CapitalPolicyProfile:
    client = client or DartClient()
    year = year or str(date.today().year - 1)
    prof = CapitalPolicyProfile(ticker=ticker.zfill(6), company=company, year=year)

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    base = {"corp_code": corp_code, "bsns_year": year, "reprt_code": REPRT_ANNUAL}

    # #11 배당 — 행이 항목별로 오므로 항목명을 키로 뒤집는다.
    d = client.get("alotMatter.json", base)
    for row in (d.get("list") or []) if str(d.get("status")) == "000" else []:
        # ⚠️ **API 가 돌려준 회사명을 우선한다.** 호출자가 넘긴 이름을 그대로 쓰면,
        #    티커·이름이 어긋났을 때 **다른 회사 데이터에 엉뚱한 이름표**가 붙는다.
        #    (테스트에서 039830=오로라 데이터를 '아이오케이이엔엠' 으로 표시한 적이 있다.
        #     제품에서 같은 일이 나면 치명적이다.)
        api_name = _text(row.get("corp_name"))
        if api_name:
            prof.company = api_name
        rc = _text(row.get("rcept_no"))
        if rc and rc not in prof.rcept_nos:
            prof.rcept_nos.append(rc)
        se = _text(row.get("se"))
        if not se:
            continue
        for needle, label in DIV_KEYS:
            if needle in se.replace(" ", ""):
                cur = prof.dividends.setdefault(label, {})
                # 주식 종류가 여러 개면 보통주 행을 우선한다.
                kind = _text(row.get("stock_knd"))
                if cur and kind and "보통" not in kind:
                    break
                cur["당기"] = _num(row.get("thstrm"))
                cur["전기"] = _num(row.get("frmtrm"))
                cur["전전기"] = _num(row.get("lwfr"))
                break

    # #13 증자·감자 현황
    d = client.get("irdsSttus.json", base)
    for row in (d.get("list") or []) if str(d.get("status")) == "000" else []:
        api_name = _text(row.get("corp_name"))
        if api_name:
            prof.company = api_name
        when = _text(row.get("isu_dcrs_de"))
        style = _text(row.get("isu_dcrs_stle"))
        if not when and not style:
            continue                    # 변동 없음 행
        prof.changes.append(CapitalChange(
            date=when, style=style,
            stock_kind=_text(row.get("isu_dcrs_stock_knd")),
            quantity=_num(row.get("isu_dcrs_qy")),
            par_value=_num(row.get("isu_dcrs_mstvdv_fval_amount")),
            issue_price=_num(row.get("isu_dcrs_mstvdv_amount"))))
    prof.changes.sort(key=lambda c: c.date, reverse=True)

    if not prof.dividends and not prof.changes:
        prof.note = f"{year}년 사업보고서에 배당·자본변동 기재가 없습니다."
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "005930"
    print(build(tk).render())
