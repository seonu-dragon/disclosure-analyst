"""확장기능 — 재무 실적 조회 (매출·영업이익·당기순이익 추이).

## 왜 필요한가

"삼성전자 매출이랑 영업이익 알려줘" 는 종전에 답을 못 하고 임원 소유보고서 50건을
원시 덤프했다(재무 조회 intent 부재). 데이터 경로(`fnlttSinglAcnt`)는 이미
`earnings_gap`(S8 잠정-확정 괴리)이 쓰고 있었는데, 일반 조회로 도달할 길이 없었다.

## 스코프 — '조회' 지 '추정' 이 아니다

이 도구의 경계는 "실적 **추정**·밸류에이션은 범위 밖" 이다. 여기서 답하는 것은
정기보고서에 **이미 확정 공시된 과거 실적**이다 — 추정이 아니라 공시 조회다.
전망·목표주가·투자의견은 여전히 라우터가 거절한다.

## 데이터

`fnlttSinglAcnt.json` (단일회사 주요계정) 한 번 호출로 당기·전기·전전기 **3개 연도**를
준다(연결 우선, 없으면 별도). 사업보고서(reprt_code 11011) 기준. 숫자는 LLM 을 거치지
않는다 — 경로 A.

## 신호

- **YoY 증감** — 매출·영업이익·순이익 전년 대비.
- **적자 전환 / 흑자 전환** — 부호가 바뀌면 1급 신호.
- **영업이익률·순이익률 추이** — 마진 개선/악화.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

ACCOUNTS = ("매출액", "영업이익", "당기순이익")
REPRT_ANNUAL = "11011"          # 사업보고서(연간)


def _num(v):
    s = str(v if v is not None else "").replace(",", "").strip()
    if s in ("", "-"):
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return None if f != f else f


def _won(v) -> str:
    if v is None:
        return "-"
    n = float(v)
    if abs(n) >= 1e12:
        return f"{n/1e12:,.2f}조원"
    if abs(n) >= 1e8:
        return f"{n/1e8:,.0f}억원"
    return f"{n:,.0f}원"


def _pct(cur, prev):
    """전년 대비 증감률. 부호 전환은 %로 표현하지 않는다(의미가 왜곡된다)."""
    if cur is None or prev is None or prev == 0:
        return None
    if (cur < 0) != (prev < 0):
        return None                # 흑↔적 전환은 별도 신호로 다룬다
    return (cur - prev) / abs(prev) * 100


@dataclass
class YearFinancials:
    year: str
    label: str = ""              # 당기/전기/전전기 (보고서 표기)
    revenue: float | None = None
    operating: float | None = None
    net: float | None = None

    @property
    def op_margin(self):
        if self.revenue and self.operating is not None and self.revenue != 0:
            return self.operating / self.revenue * 100
        return None

    @property
    def net_margin(self):
        if self.revenue and self.net is not None and self.revenue != 0:
            return self.net / self.revenue * 100
        return None


@dataclass
class FinancialsProfile:
    ticker: str
    company: str = ""
    fs_div: str = ""             # CFS(연결) / OFS(별도)
    rcept_no: str = ""
    years: list[YearFinancials] = field(default_factory=list)  # 최신 → 과거
    note: str = ""

    @property
    def rcept_nos(self) -> list[str]:
        return [self.rcept_no] if self.rcept_no else []

    @property
    def records(self):
        return self.years        # retrieval.fetch_extension 의 has_body 판정용

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        if len(self.years) < 2:
            return out
        cur, prev = self.years[0], self.years[1]
        basis = "연결" if self.fs_div == "CFS" else ("별도" if self.fs_div == "OFS" else "")
        pairs = (("매출액", cur.revenue, prev.revenue),
                 ("영업이익", cur.operating, prev.operating),
                 ("당기순이익", cur.net, prev.net))
        for name, c, p in pairs:
            if c is None or p is None:
                continue
            if (c < 0) != (p < 0):
                out.append(f"★ {name} {'적자 전환' if c < 0 else '흑자 전환'} "
                           f"({_won(p)} → {_won(c)}, {cur.year}년)")
                continue
            if c < 0 and p < 0:
                # 둘 다 적자 — '순이익 급증' 이 아니라 손실의 확대/축소다.
                if abs(c) >= abs(p) * 1.2:
                    out.append(f"{name} 적자 지속·손실 확대 ({_won(p)} → {_won(c)})")
                elif abs(c) <= abs(p) * 0.8:
                    out.append(f"{name} 적자 지속·손실 축소 ({_won(p)} → {_won(c)})")
                continue
            r = _pct(c, p)
            if r is not None and abs(r) >= 20:
                arrow = "급증" if r > 0 else "급감"
                out.append(f"{name} 전년 대비 {r:+.1f}% {arrow} "
                           f"({_won(p)} → {_won(c)})")
        if cur.op_margin is not None and prev.op_margin is not None:
            d = cur.op_margin - prev.op_margin
            if abs(d) >= 3:
                out.append(f"영업이익률 {prev.op_margin:.1f}% → {cur.op_margin:.1f}% "
                           f"({d:+.1f}%p)")
        if basis and out:
            out[0] = f"[{basis} 기준] " + out[0]
        return out

    def render(self) -> str:
        head = f"[재무 실적] {self.company}({self.ticker})"
        if self.fs_div:
            head += f" · {'연결' if self.fs_div == 'CFS' else '별도'} 기준"
        lines = [head]
        if self.note:
            lines.append(f"  ※ {self.note}")
        if not self.years:
            lines.append("  정기보고서 주요계정을 조회하지 못했습니다.")
            return "\n".join(lines)
        lines.append(f"  {'연도':<8}{'매출액':>14}{'영업이익':>14}"
                     f"{'순이익':>14}{'영업이익률':>10}")
        for y in self.years:
            om = f"{y.op_margin:.1f}%" if y.op_margin is not None else "-"
            lines.append(f"  {y.year+'년':<8}{_won(y.revenue):>14}"
                         f"{_won(y.operating):>14}{_won(y.net):>14}{om:>10}")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        if self.rcept_no:
            lines.append(f"  근거: https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}")
        return "\n".join(lines)


def _extract(rows: list[dict], fs_div: str) -> dict[str, dict[str, float]]:
    """계정별로 (당기/전기/전전기) 금액을 뽑는다. 연도 라벨은 dt 로 판별."""
    picked = [x for x in rows if x.get("fs_div") == fs_div]
    if not picked:
        return {}
    out: dict[str, dict[str, float]] = {}
    for x in picked:
        name = x.get("account_nm", "")
        acc = next((a for a in ACCOUNTS
                    if name == a or (a == "당기순이익" and name.startswith("당기순이익"))), None)
        if not acc or acc in out:
            continue
        out[acc] = {
            "당기": (_num(x.get("thstrm_amount")), x.get("thstrm_dt", "")),
            "전기": (_num(x.get("frmtrm_amount")), x.get("frmtrm_dt", "")),
            "전전기": (_num(x.get("bfefrmtrm_amount")), x.get("bfefrmtrm_dt", "")),
        }
    return out


def _year_of(dt_str: str, fallback: int) -> str:
    digits = "".join(ch for ch in str(dt_str or "") if ch.isdigit())
    # thstrm_dt 는 "2025.01.01 ~ 2025.12.31" 형태 — 끝 연도를 쓴다(회계연도 종료).
    if len(digits) >= 12:
        return digits[8:12]
    if len(digits) >= 4:
        return digits[:4]
    return str(fallback)


def build(ticker: str, *, client: DartClient | None = None,
          company: str = "", year: int | None = None) -> FinancialsProfile:
    client = client or DartClient()
    prof = FinancialsProfile(ticker=ticker.zfill(6), company=company)

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    # 사업보고서는 연초에 전년도분이 올라온다. 최신 확정 연도부터 내려가며 찾는다.
    base = year or date.today().year - 1
    data = None
    for y in (base, base - 1):
        d = client.get("fnlttSinglAcnt.json", {"corp_code": corp_code,
                                               "bsns_year": str(y),
                                               "reprt_code": REPRT_ANNUAL})
        if str(d.get("status")) == "000" and d.get("list"):
            data = d
            break
    if data is None:
        prof.note = ("정기보고서(사업보고서) 주요계정이 조회되지 않습니다. "
                     "신규 상장·결산월 변경 등으로 아직 없을 수 있습니다.")
        return prof

    rows = data["list"]
    prof.rcept_no = str(rows[0].get("rcept_no", ""))
    # 연결(CFS) 우선, 없으면 별도(OFS).
    for fs in ("CFS", "OFS"):
        acc = _extract(rows, fs)
        if acc:
            prof.fs_div = fs
            break
    else:
        prof.note = "주요계정(매출·영업이익·순이익)을 찾지 못했습니다."
        return prof

    # 세 계정의 (당기/전기/전전기)를 연도축으로 재조립한다.
    order = ["당기", "전기", "전전기"]
    for slot in order:
        yr = None
        rev = op = net = None
        for name, key in (("매출액", "revenue"), ("영업이익", "operating"),
                          ("당기순이익", "net")):
            cell = acc.get(name, {}).get(slot)
            if not cell:
                continue
            val, dt = cell
            yr = yr or _year_of(dt, base - order.index(slot))
            if name == "매출액":
                rev = val
            elif name == "영업이익":
                op = val
            else:
                net = val
        if rev is None and op is None and net is None:
            continue
        prof.years.append(YearFinancials(year=yr or "?", label=slot,
                                         revenue=rev, operating=op, net=net))
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "005930"
    print(build(tk).render())
