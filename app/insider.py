"""내부자(임원·주요주주) 거래 신호 — DART 임원ㆍ주요주주 특정증권등 소유상황보고서.

edgar 의 Form4 대응. `ownership.py` 가 이미 elestock(임원·주요주주) 이벤트를 뽑으므로
그 위에서 **최근 매수/매도 방향**을 정리한다. 내부자 매수는 통상 긍정, 매도는 부정 신호로
읽히지만 — 여기서는 **사실(누가·언제·얼마 매매했나)**만 보여주고 판단은 사람 몫이다.
증자·전환으로 발행주식수가 바뀌면 비율만 변할 수 있어, **주식수 증감이 있는 건**만 매매로 센다.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class InsiderProfile:
    ticker: str
    name: str
    trades: list = field(default_factory=list)   # 원시 [{date,reporter,position,dir,shares}]
    persons: list = field(default_factory=list)  # 인물별 집계 [{reporter,position,net,buys,sells,lastDate}]
    net: float = 0.0
    buys: int = 0
    sells: int = 0
    note: str = ""
    rcept_nos: list = field(default_factory=list)

    @property
    def signals(self):
        out = []
        if self.trades:
            direction = ("순매수" if self.net > 0 else "순매도" if self.net < 0 else "중립")
            out.append(f"내부자 {len(self.persons)}인 거래 {len(self.trades)}건 — "
                       f"순 {self.net:+,.0f}주({direction})")
        return out

    def to_dict(self) -> dict:
        buyers = sum(1 for p in self.persons if p["net"] > 0)
        sellers = sum(1 for p in self.persons if p["net"] < 0)
        return {
            "type": "insider", "name": self.name, "ticker": self.ticker,
            "summary": {"net": self.net, "reports": len(self.trades),
                        "people": len(self.persons), "buyers": buyers, "sellers": sellers},
            "persons": self.persons[:14], "note": self.note, "text": self.render(),
        }

    def render(self) -> str:
        parts = [f"{self.name}({self.ticker}) 내부자(임원·주요주주) 거래"]
        if not self.trades:
            parts.append("  최근 임원·주요주주의 특정증권 소유상황(매매) 보고가 없습니다."
                         + (f" ({self.note})" if self.note else ""))
            return "\n".join(parts)
        direction = ("순매수" if self.net > 0 else "순매도" if self.net < 0 else "중립")
        parts.append(f"  최근 {len(self.trades)}건 보고 · 인물 {len(self.persons)}명 · "
                     f"순 {self.net:+,.0f}주 ({direction})")
        parts.append("  [인물별 순증감]")
        for p in self.persons[:10]:
            arrow = "▲순매수" if p["net"] > 0 else "▼순매도" if p["net"] < 0 else "―보합"
            pos = f"({p['position']})" if p.get("position") else ""
            parts.append(f"  {p['reporter']}{pos} {arrow} {p['net']:+,.0f}주 "
                         f"(매수 {p['buys']}·매도 {p['sells']}, ~{p['lastDate']})")
        parts.append("  ※ 주식수 증감이 있는 보고만 매매로 집계합니다(증자·전환에 의한 비율 변동 제외).")
        return "\n".join(parts)


def build(ticker: str, name: str, client=None) -> InsiderProfile:
    tk = ticker.zfill(6)
    prof = InsiderProfile(ticker=tk, name=name)
    try:
        import ownership
        tl = ownership.build(tk, client=client, company=name)
    except Exception as exc:
        prof.note = f"조회 오류({type(exc).__name__})"
        return prof

    for e in tl.events:
        if e.source != "임원·주요주주" or not e.shares_delta:
            continue
        prof.trades.append({
            "date": e.date, "reporter": e.reporter.replace(" ", ""),
            "position": e.position or "",
            "dir": "buy" if e.shares_delta > 0 else "sell",
            "shares": e.shares_delta,
        })
        if e.rcept_no:
            prof.rcept_nos.append(e.rcept_no)

    prof.trades.sort(key=lambda t: t["date"], reverse=True)
    prof.buys = sum(1 for t in prof.trades if t["dir"] == "buy")
    prof.sells = sum(1 for t in prof.trades if t["dir"] == "sell")
    prof.net = sum(t["shares"] for t in prof.trades)
    prof.rcept_nos = list(dict.fromkeys(prof.rcept_nos))

    # 인물별 집계 — 삼성처럼 임원 보고가 수천 건이면 raw 나열은 노이즈다. Form4 처럼
    # **누가 순매수/순매도했나**로 접는다. 순증감 절대값이 큰 사람부터.
    agg: dict = {}
    for t in prof.trades:
        key = (t["reporter"], t["position"])
        p = agg.setdefault(key, {"reporter": t["reporter"], "position": t["position"],
                                 "net": 0.0, "buys": 0, "sells": 0, "lastDate": t["date"]})
        p["net"] += t["shares"]
        p["buys" if t["dir"] == "buy" else "sells"] += 1
        p["lastDate"] = max(p["lastDate"], t["date"])
    prof.persons = sorted(agg.values(), key=lambda p: -abs(p["net"]))
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "005930"
    nm = sys.argv[2] if len(sys.argv) > 2 else "삼성전자"
    print(build(tk, nm).render())
