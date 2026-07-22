"""확장기능 #12 — 다중회사 재무 비교 (동종 비교).

`fnlttMultiAcnt` 는 **corp_code 를 쉼표로 여러 개** 넘겨 한 번에 주요계정을 받는다.
"이 회사 희석률은 업종에서 몇 분위인가" 같은 상대 평가의 재료다.

## 비교군을 어떻게 고르는가

DART 는 업종 분류를 이 API 로 주지 않는다. 그래서 비교군은 **호출자가 지정**하거나,
인덱스에서 **같은 이벤트를 낸 기업들**을 쓴다(예: 같은 분기에 CB 를 발행한 코스닥 기업).

후자가 실제로 유용하다 — "CB 를 발행한 회사들 중 이 회사의 재무 체력은 어디쯤인가" 는
애널리스트가 실제로 던지는 질문이다.

## ⚠️ 비교의 함정

- **연결(CFS)과 별도(OFS)를 섞으면 안 된다.** 한쪽만 있는 회사가 있어 기본은 CFS,
  없으면 OFS 로 떨어지되 **어느 기준인지 표시**한다.
- 결산월이 다른 회사가 섞일 수 있다. 같은 `bsns_year` 라도 기간이 다르면 비교가 흔들린다.
- 규모가 크게 다른 회사를 절대금액으로 견주면 의미가 없다 → **비율 위주로 제시**한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

REPRT_ANNUAL = "11011"
MAX_PEERS = 12          # API 인자 길이·지연 방어

# ⚠️ 계정명이 정확히 일치하지 않는다 — 당기순이익은 **'당기순이익(손실)'** 로 온다.
#    완전일치로 잡으면 순이익률이 전 종목 미산출된다(실제로 그랬다).
WANT_ACCOUNTS = ("자산총계", "부채총계", "자본총계", "매출액", "영업이익", "당기순이익")


def _match_account(name: str) -> str | None:
    """응답 계정명 → 표준 계정명. 접두 일치로 잡는다."""
    n = (name or "").replace(" ", "")
    for want in WANT_ACCOUNTS:
        if n.startswith(want):
            return want
    return None


def _num(v):
    t = str(v if v is not None else "").replace(",", "").strip()
    if not t or t == "-":
        return None
    try:
        return float(t)
    except ValueError:
        return None


@dataclass
class PeerFinancials:
    corp_code: str
    company: str = ""
    fs_div: str = ""
    accounts: dict[str, float] = field(default_factory=dict)

    @property
    def debt_ratio(self) -> float | None:
        d, e = self.accounts.get("부채총계"), self.accounts.get("자본총계")
        return round(d / e * 100, 1) if d is not None and e else None

    @property
    def operating_margin(self) -> float | None:
        op, sales = self.accounts.get("영업이익"), self.accounts.get("매출액")
        return round(op / sales * 100, 1) if op is not None and sales else None

    @property
    def net_margin(self) -> float | None:
        ni, sales = self.accounts.get("당기순이익"), self.accounts.get("매출액")
        return round(ni / sales * 100, 1) if ni is not None and sales else None


@dataclass
class PeerComparison:
    target: str
    year: str
    peers: list[PeerFinancials] = field(default_factory=list)
    note: str = ""

    @property
    def focus(self) -> PeerFinancials | None:
        return next((p for p in self.peers if p.corp_code == self.target), None)

    def _rank(self, metric: str) -> tuple[int, int] | None:
        """대상 기업의 순위(작은 값이 1위가 아니라, 지표별로 방향이 다르므로
        **높은 값 기준 내림차순 순위**만 돌려주고 해석은 호출자가 한다."""
        vals = [(p, getattr(p, metric)) for p in self.peers]
        vals = [(p, v) for p, v in vals if v is not None]
        if len(vals) < 2 or self.focus is None:
            return None
        vals.sort(key=lambda x: -x[1])
        for i, (p, _) in enumerate(vals, 1):
            if p.corp_code == self.target:
                return i, len(vals)
        return None

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        f = self.focus
        if not f:
            return ["대상 기업의 재무 데이터를 찾지 못했습니다."]

        out.append(f"비교군 {len(self.peers)}개사 · {f.fs_div or '기준 미상'} 기준")
        for metric, label, direction in (
                ("debt_ratio", "부채비율", "낮을수록 안정"),
                ("operating_margin", "영업이익률", "높을수록 양호"),
                ("net_margin", "순이익률", "높을수록 양호")):
            v = getattr(f, metric)
            if v is None:
                continue
            r = self._rank(metric)
            pos = f" — 비교군 {r[1]}개 중 {r[0]}위(높은 순)" if r else ""
            out.append(f"{label} {v:,.1f}%{pos} ({direction})")
        return out

    def render(self, limit: int = 10) -> str:
        lines = [f"[동종 비교] {self.year}년 · 대상 {self.target}"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        if not self.peers:
            return "\n".join(lines + ["  비교 데이터가 없습니다."])

        lines.append(f"  {'회사':<16}{'기준':<6}{'부채비율':>10}{'영업이익률':>12}{'순이익률':>10}")
        for p in self.peers[:limit]:
            mark = "▶ " if p.corp_code == self.target else "  "
            def f(v):
                return f"{v:,.1f}%" if v is not None else "-"
            lines.append(f"  {mark}{p.company[:14]:<14}{p.fs_div:<6}"
                         f"{f(p.debt_ratio):>10}{f(p.operating_margin):>12}"
                         f"{f(p.net_margin):>10}")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        lines.append("")
        lines.append("※ 결산월이 다른 회사가 섞이면 같은 사업연도라도 기간이 어긋납니다. "
                     "연결/별도 기준이 회사마다 다를 수 있어 기준을 함께 표기했습니다.")
        return "\n".join(lines)


def build(ticker: str, peer_tickers: list[str], *, year: str | None = None,
          client: DartClient | None = None) -> PeerComparison:
    client = client or DartClient()
    year = year or str(date.today().year - 1)
    cmap = client.corp_map()

    target = cmap.get(ticker.zfill(6), "")
    codes = [target] + [cmap.get(t.zfill(6), "") for t in peer_tickers]
    codes = [c for c in dict.fromkeys(codes) if c][:MAX_PEERS]

    cmp_ = PeerComparison(target=target, year=year)
    if not target:
        cmp_.note = "대상 기업의 DART 법인코드를 찾지 못했습니다."
        return cmp_
    if len(codes) < 2:
        cmp_.note = "비교군이 없습니다. 비교할 종목을 지정해 주세요."
        return cmp_

    data = client.get("fnlttMultiAcnt.json",
                      {"corp_code": ",".join(codes), "bsns_year": year,
                       "reprt_code": REPRT_ANNUAL})
    if str(data.get("status")) != "000":
        cmp_.note = f"다중회사 재무 조회 실패 (status={data.get('status')})"
        return cmp_

    # 연결(CFS) 우선, 없으면 별도(OFS). 섞으면 비교가 무의미하므로 회사별로 하나만 고른다.
    # 이 API 응답에는 **corp_name 이 없다.** stock_code 는 있으므로 이름은 캐시에서 채운다.
    import json as _json
    import config as _config
    try:
        names = _json.loads((_config.CACHE_DIR / "corp_names.json").read_text(encoding="utf-8"))
    except Exception:
        names = {}

    by_corp: dict[str, dict[str, PeerFinancials]] = {}
    for row in data.get("list") or []:
        code = str(row.get("corp_code") or "").strip()
        div = str(row.get("fs_div") or "").strip()
        stock = str(row.get("stock_code") or "").strip().zfill(6)
        acc = _match_account(row.get("account_nm"))
        if not acc:
            continue
        slot = by_corp.setdefault(code, {})
        pf = slot.setdefault(div, PeerFinancials(
            corp_code=code, company=names.get(stock, stock or code), fs_div=div))
        v = _num(row.get("thstrm_amount"))
        if v is not None:
            pf.accounts.setdefault(acc, v)

    for code, divs in by_corp.items():
        pick = divs.get("CFS") or divs.get("OFS") or next(iter(divs.values()), None)
        if pick:
            cmp_.peers.append(pick)

    # 대상 기업을 맨 앞으로.
    cmp_.peers.sort(key=lambda p: (p.corp_code != target, p.company))
    return cmp_


def peers_from_index(ticker: str, *, api: str = "cvbdIsDecsn", limit: int = 8,
                     conn=None) -> list[str]:
    """인덱스에서 **같은 유형 이벤트를 낸 기업**을 비교군으로 뽑는다.

    업종 분류가 없으므로 '같은 행동을 한 기업' 을 대용 비교군으로 쓴다 —
    "CB 를 발행한 회사들 중 이 회사 재무 체력은 어디쯤인가" 는 실제로 던지는 질문이다.
    """
    import index_store
    conn = conn or index_store.connect()
    rows = conn.execute(
        "SELECT DISTINCT ticker FROM events WHERE api=? AND ticker!=? LIMIT ?",
        (api, ticker.zfill(6), limit)).fetchall()
    return [r["ticker"] for r in rows]


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "340360"
    peers = peers_from_index(tk)
    print(build(tk, peers).render())
