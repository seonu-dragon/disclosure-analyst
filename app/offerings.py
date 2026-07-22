"""확장기능 #10 — 증권신고서 (공모 발행의 상세).

## ⚠️ 이 API 는 응답 구조가 다르다

다른 DART API 는 `{"status":..., "list":[...]}` 인데, 증권신고서 계열은
**`{"status":..., "group":[{"title":"증권의종류","list":[...]}, ...]}`** 다.

`data["list"]` 만 보면 **모든 회사가 0건으로 나온다.** 실제로 8개 법인을 테스트하고
"이 API 는 데이터를 안 준다" 고 결론 낼 뻔했다. status 는 `000`(정상)이라 실패로도
안 보인다 — 원본 응답을 찍어보고서야 알았다.

## 그룹 구성 (지분증권 기준, 실측)

    증권의종류        주식수·액면가·모집가액·모집총액·모집방법
    인수인정보        인수인·인수수량·인수금액·인수방법
    자금의사용목적     용도별 금액
    매출인에관한사항   구주매출 여부
    일반청약자환매청구권 풋백옵션

## 왜 유용한가

- **인수인(증권사)** 이 누구인지, **총액인수인지 모집주선인지** — 발행의 실질을 가른다
- **자금 사용 목적**이 발행 시점 기준으로 상세히 나온다(#1 사후 추적과 짝을 이룬다)
- **구주매출** 이 섞여 있으면 신규 자금 유입이 아니라 기존 주주의 엑시트다
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

# (API, 라벨)
OFFERING_APIS = [
    ("estkRs", "지분증권"),
    ("bdRs", "채무증권"),
    ("mgRs", "합병"),
    ("dvRs", "분할"),
]


def _num(v):
    t = str(v if v is not None else "").replace(",", "").strip()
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
class Offering:
    kind: str                       # 지분증권 / 채무증권 / 합병 / 분할
    rcept_no: str = ""
    security: str = ""              # 보통주 등
    shares: float | None = None
    price: float | None = None      # 모집가액
    total: float | None = None      # 모집총액
    method: str = ""                # 일반공모 / 주주배정 등
    underwriters: list[tuple[str, str, float | None]] = field(default_factory=list)
    fund_uses: list[tuple[str, float | None]] = field(default_factory=list)
    has_secondary: bool = False     # 구주매출 포함 여부
    putback: str = ""               # 환매청구권

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        if self.has_secondary:
            out.append("★ 구주매출 포함 — 조달금액 일부가 회사가 아니라 기존 주주에게 간다")
        if self.underwriters:
            lead = self.underwriters[0]
            out.append(f"인수인 {lead[1]}"
                       + (f" ({lead[0]})" if lead[0] else "")
                       + (f", 인수방법 확인 필요" if not lead[2] else ""))
        if self.fund_uses:
            total_use = sum(a for _, a in self.fund_uses if a)
            mix = ", ".join(f"{n} {a/1e8:,.0f}억" for n, a in self.fund_uses if a)
            if mix:
                out.append(f"자금 용도: {mix}"
                           + (f" (합계 {total_use/1e8:,.0f}억)" if total_use else ""))
        if self.putback:
            out.append(f"일반청약자 환매청구권: {self.putback}")
        return out

    def line(self) -> str:
        bits = [f"[{self.kind}]"]
        if self.security:
            bits.append(self.security)
        if self.shares:
            bits.append(f"{self.shares:,.0f}주")
        if self.price:
            bits.append(f"모집가 {self.price:,.0f}원")
        if self.total:
            bits.append(f"총액 {self.total/1e8:,.1f}억")
        if self.method:
            bits.append(self.method)
        return " · ".join(bits)


@dataclass
class OfferingProfile:
    ticker: str
    company: str = ""
    period: tuple[str, str] = ("", "")
    items: list[Offering] = field(default_factory=list)
    note: str = ""

    @property
    def rcept_nos(self) -> list[str]:
        return [i.rcept_no for i in self.items if i.rcept_no]

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        if self.items:
            out.append(f"증권신고서 {len(self.items)}건")
        for i in self.items:
            out.extend(i.signals)
        return out

    def render(self, limit: int = 6) -> str:
        lines = [f"[증권신고서] {self.company}({self.ticker}) · "
                 f"{self.period[0]}~{self.period[1]}"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        if not self.items:
            lines.append("  해당 기간 증권신고서가 없습니다. "
                         "(사모·소액공모는 증권신고서 제출 대상이 아닙니다)")
            return "\n".join(lines)
        for i in self.items[:limit]:
            lines.append(f"  {i.line()}")
            for s in i.signals:
                lines.append(f"      ▶ {s}")
            lines.append(f"      {i.url}")
        return "\n".join(lines)


def _groups(data: dict) -> dict[str, list[dict]]:
    """`group` 구조를 제목 → 행 리스트로 편다."""
    out: dict[str, list[dict]] = {}
    for g in data.get("group") or []:
        out[_text(g.get("title"))] = g.get("list") or []
    # 일부 응답은 평평한 list 로 올 수도 있으니 함께 받아둔다.
    if data.get("list"):
        out.setdefault("기본", data["list"])
    return out


def build(ticker: str, *, begin: str = "20240101", end: str | None = None,
          client: DartClient | None = None, company: str = "") -> OfferingProfile:
    client = client or DartClient()
    end = end or date.today().strftime("%Y%m%d")
    prof = OfferingProfile(ticker=ticker.zfill(6), company=company, period=(begin, end))

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    for api, label in OFFERING_APIS:
        try:
            data = client.get(f"{api}.json", {"corp_code": corp_code,
                                              "bgn_de": begin, "end_de": end})
        except Exception:
            continue
        if str(data.get("status")) != "000":
            continue
        groups = _groups(data)
        if not any(groups.values()):
            continue

        off = Offering(kind=label)
        for row in groups.get("증권의종류", [])[:1]:
            prof.company = prof.company or _text(row.get("corp_name"))
            off.rcept_no = _text(row.get("rcept_no"))
            off.security = _text(row.get("stksen"))
            off.shares = _num(row.get("stkcnt"))
            off.price = _num(row.get("slprc"))
            off.total = _num(row.get("slta"))
            off.method = _text(row.get("slmthn"))
        for row in groups.get("인수인정보", []):
            off.underwriters.append((_text(row.get("actsen")),
                                     _text(row.get("actnmn")),
                                     _num(row.get("udtamt"))))
        for row in groups.get("자금의사용목적", []):
            name = _text(row.get("se"))
            if name:
                off.fund_uses.append((name, _num(row.get("amt"))))
        for row in groups.get("매출인에관한사항", []):
            if _num(row.get("slstk")):
                off.has_secondary = True
        for row in groups.get("일반청약자환매청구권", []):
            v = _text(row.get("exprc")) or _text(row.get("grtrs"))
            if v:
                off.putback = v

        if off.rcept_no or off.security or off.fund_uses:
            prof.items.append(off)

    if not prof.items:
        prof.note = "해당 기간 증권신고서 제출 내역이 없습니다."
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "475580"
    print(build(tk).render())
