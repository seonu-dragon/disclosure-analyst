"""S8 — 잠정실적 vs 확정실적 괴리 탐지.

## 왜 신호인가

기업은 분기 종료 직후 「영업(잠정)실적(공정공시)」로 숫자를 먼저 낸다. 확정치는 몇 주 뒤
정기보고서에 실린다. **잠정치보다 확정치가 낮아지는 하향 정정은 강한 악재**로 읽히고,
반대로 상향은 호재다. 그런데 두 숫자가 서로 다른 문서에 있어 사람이 대조하지 않으면
그냥 지나간다.

## 데이터 경로

- **잠정**: 공시 원문의 실적 표 (`영업(잠정)실적(공정공시)`). 단위가 대개 백만원이다.
- **확정**: `fnlttSinglAcnt` API (단일회사 주요계정). 단위는 원.

단위가 다르므로 **반드시 맞춰서 비교**한다. 이걸 놓치면 100만 배 괴리가 나온다.

## 한계

잠정 공시의 표 배치는 회사마다 흔들린다. 파싱 실패는 `None` 으로 돌려주고 추정하지 않는다.
연결(CFS)/별도(OFS) 선택도 공시 제목("연결재무제표기준...")으로 판단하되, 불명이면
연결을 우선하고 어느 쪽을 썼는지 결과에 남긴다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import document
from dart_client import DartClient

# 분기 종료월 → 보고서 코드
REPRT_CODE = {3: "11013", 6: "11012", 9: "11014", 12: "11011"}
ACCOUNTS = ("매출액", "영업이익", "당기순이익")

RE_PERIOD = re.compile(r"당기실적\s*(\d{4})-(\d{2})-(\d{2})\s*~\s*(\d{4})-(\d{2})-(\d{2})")
RE_UNIT = re.compile(r"단위\s*[:：]\s*([^,)\s]+)")
UNIT_MULT = {"백만원": 10**6, "천원": 10**3, "억원": 10**8, "원": 1}


def _num(s):
    s = str(s or "").replace(",", "").strip()
    if not s or s in ("-", "–"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


@dataclass
class GapItem:
    account: str
    provisional: float | None = None      # 잠정 (원 단위로 환산)
    confirmed: float | None = None        # 확정 (원)

    @property
    def diff(self) -> float | None:
        if self.provisional is None or self.confirmed is None:
            return None
        return self.confirmed - self.provisional

    @property
    def diff_pct(self) -> float | None:
        d = self.diff
        if d is None or not self.provisional:
            return None
        return d / abs(self.provisional) * 100

    @property
    def direction(self) -> str | None:
        p = self.diff_pct
        if p is None:
            return None
        # 백만원 단위 반올림이 있어 소액 차이는 괴리로 보지 않는다.
        if abs(p) < 0.5:
            return "일치"
        return "하향" if p < 0 else "상향"


@dataclass
class EarningsGap:
    ticker: str
    company: str
    rcept_no: str
    period_end: str = ""
    fs_div: str = ""
    items: list[GapItem] = field(default_factory=list)
    note: str = ""

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    # 라벨링 임계(0.5%)와 **보고 임계는 다르다.** 잠정치는 백만원 단위로 반올림돼 오므로
    # 1% 안팎 차이는 정정이 아니라 단위 절삭이다. 그걸 신호로 올리면 노이즈에 묻혀
    # 정작 -28% 같은 진짜 하향이 안 보인다.
    SIGNAL_THRESHOLD_PCT = 2.0

    @property
    def signals(self) -> list[str]:
        out = []
        for it in self.items:
            d = it.direction
            if d not in ("하향", "상향") or abs(it.diff_pct) < self.SIGNAL_THRESHOLD_PCT:
                continue
            sev = "★ " if d == "하향" and abs(it.diff_pct) >= 5 else ""
            note = ""
            if it.provisional < 0 and it.confirmed < 0:
                note = " (적자 확대)" if it.confirmed < it.provisional else " (적자 축소)"
            out.append(f"{sev}{it.account} {d} 정정: 잠정 {it.provisional/1e8:,.1f}억 → "
                       f"확정 {it.confirmed/1e8:,.1f}억 ({it.diff_pct:+.1f}%){note}")
        return out

    def render(self) -> str:
        lines = [f"[잠정-확정 괴리] {self.company}({self.ticker}) {self.period_end} "
                 f"기준 {self.fs_div or '?'}"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        for it in self.items:
            if it.provisional is None or it.confirmed is None:
                lines.append(f"  {it.account}: 비교 불가"
                             f"(잠정 {'있음' if it.provisional is not None else '없음'} / "
                             f"확정 {'있음' if it.confirmed is not None else '없음'})")
            else:
                lines.append(f"  {it.account}: 잠정 {it.provisional:,.0f} → "
                             f"확정 {it.confirmed:,.0f} ({it.diff_pct:+.2f}%, {it.direction})")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        lines.append(f"  {self.url}")
        return "\n".join(lines)


def parse_provisional(rcept_no: str) -> tuple[dict, str, str]:
    """잠정실적 공시 원문 → ({계정: 원단위 금액}, 기간종료일, 비고)."""
    plain = document.fetch_plain(rcept_no)
    flat = " ".join(plain.split())

    m = RE_PERIOD.search(flat)
    period_end = f"{m.group(4)}-{m.group(5)}-{m.group(6)}" if m else ""

    mu = RE_UNIT.search(flat)
    unit_name = mu.group(1) if mu else "백만원"
    mult = UNIT_MULT.get(unit_name, 10**6)

    values: dict[str, float] = {}
    for acc in ACCOUNTS:
        # "매출액 당해실적 58,169 ..." — 계정명 뒤 첫 숫자를 당해실적으로 본다.
        mm = re.search(rf"{acc}\s*당해실적\s*(-?[\d,]+)", flat)
        if not mm:
            mm = re.search(rf"{acc}\s*(-?[\d,]+)", flat)
        v = _num(mm.group(1)) if mm else None
        if v is not None:
            values[acc] = v * mult
    note = f"잠정 단위 {unit_name}" + ("" if mu else " (표기 없음 — 백만원 가정)")
    return values, period_end, note


def fetch_confirmed(client: DartClient, corp_code: str, period_end: str,
                    prefer_cfs: bool = True) -> tuple[dict, str]:
    """확정치. 기간 종료월로 보고서 코드를 정한다."""
    if not period_end:
        return {}, ""
    year, month = int(period_end[:4]), int(period_end[5:7])
    code = REPRT_CODE.get(month)
    if not code:
        return {}, ""

    data = client.get("fnlttSinglAcnt.json",
                      {"corp_code": corp_code, "bsns_year": str(year), "reprt_code": code})
    if str(data.get("status")) != "000":
        return {}, ""

    want = "CFS" if prefer_cfs else "OFS"
    rows = [x for x in data.get("list", []) if x.get("fs_div") == want]
    if not rows:                       # 연결이 없으면 별도로
        rows = data.get("list", [])
        want = rows[0].get("fs_div", "") if rows else ""

    out: dict[str, float] = {}
    for x in rows:
        name = x.get("account_nm", "")
        for acc in ACCOUNTS:
            if name == acc or (acc == "당기순이익" and name.startswith("당기순이익")):
                v = _num(x.get("thstrm_amount"))
                if v is not None:
                    out.setdefault(acc, v)
    return out, want


def analyze(rcept_no: str, ticker: str, company: str = "",
            client: DartClient | None = None) -> EarningsGap:
    client = client or DartClient()
    prov, period_end, note = parse_provisional(rcept_no)

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    conf, fs_div = ({}, "")
    if corp_code:
        conf, fs_div = fetch_confirmed(client, corp_code, period_end)

    gap = EarningsGap(ticker=ticker.zfill(6), company=company, rcept_no=rcept_no,
                      period_end=period_end, fs_div=fs_div, note=note)
    for acc in ACCOUNTS:
        if acc in prov or acc in conf:
            gap.items.append(GapItem(acc, prov.get(acc), conf.get(acc)))
    if not conf:
        gap.note += " · 확정치 미공시(정기보고서 미제출 또는 기간 불일치)"
    return gap


def scan(begin: str, end: str, *, limit: int = 10, conn=None,
         client: DartClient | None = None) -> list[EarningsGap]:
    import index_store
    conn = conn or index_store.connect()
    client = client or DartClient()
    rows = conn.execute(
        "SELECT rcept_no, ticker, company FROM disclosures "
        "WHERE title LIKE '%(잠정)실적%' AND file_date BETWEEN ? AND ? "
        "ORDER BY file_date DESC LIMIT ?", (begin, end, limit)).fetchall()
    out = []
    for r in rows:
        try:
            out.append(analyze(r["rcept_no"], r["ticker"], r["company"], client))
        except Exception:
            continue
    return out


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 2:
        print(analyze(sys.argv[1], sys.argv[2]).render())
    else:
        for g in scan("2026-05-01", "2026-07-17", limit=6):
            print(g.render())
            print()
