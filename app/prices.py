"""주가 어댑터 — 레이어2(이벤트 스터디)의 `PriceSource` 구현 + 대시보드용 스냅샷.

## 위치

기획서 레이어2는 "주가 소스는 어댑터 뒤에 숨긴다"고 했다(`event_study.py` 참조).
이 파일이 그 어댑터다. 지금은 **FinanceDataReader**(무료, 이 환경 실동작 확인)로 붙이고,
07.27 주최 제공 데이터셋이 오거나 외부 수집이 불허되면 **이 파일만 교체**한다.

## 왜 분리하나 (예선 리스크)

외부 데이터 수집 허용 여부는 08.06 확정이다. 불허 시 가격 결합을 통째로 꺼야 하는데,
어댑터로 격리해 두면 `event_study`·`overview` 는 그대로 두고 여기만 NoPriceSource 로
바꾸면 된다. 그래서 **엔진은 소스를 모른다.**

## 정직성 규칙

조회 실패를 조용히 빈 dict/0 으로 돌려주면 "반응 없음" 이라는 그럴듯한 오답이 된다.
실패는 빈 dict 로 두되, 이벤트 스터디 쪽은 유효 표본 0 을 '계산 불가'로 보고한다.
"""

from __future__ import annotations

import warnings
from datetime import date, timedelta

warnings.filterwarnings("ignore")

# KOSPI=Y → KS11, KOSDAQ=K → KQ11 (FinanceDataReader 지수 심볼)
_MARKET_INDEX = {"Y": "KS11", "K": "KQ11"}


def _fdr():
    import FinanceDataReader as fdr
    return fdr


def _closes_ohlcv(ticker: str, begin: date, end: date):
    """FDR 일봉. 실패하면 None."""
    try:
        df = _fdr().DataReader(ticker, begin.isoformat(), end.isoformat())
        return df if len(df) else None
    except Exception:
        return None


def _to_returns(closes: dict[str, float]) -> dict[str, float]:
    """{날짜:종가} → {날짜:일간수익률}. 첫 거래일은 직전값이 없어 제외된다."""
    out: dict[str, float] = {}
    prev = None
    for d in sorted(closes):
        c = closes[d]
        if prev not in (None, 0):
            out[d] = (c - prev) / prev
        prev = c
    return out


def market_of(ticker: str) -> str:
    """종목의 시장 구분(Y=코스피 / K=코스닥). 인덱스 DB 에서 최근 공시의 corp_cls 로 판정."""
    t = ticker.zfill(6)
    try:
        import index_store
        conn = index_store.connect()
        row = conn.execute(
            "SELECT corp_cls FROM disclosures WHERE ticker=? AND corp_cls IN ('Y','K') "
            "ORDER BY file_date DESC LIMIT 1", (t,)).fetchone()
        if row and row["corp_cls"] in ("Y", "K"):
            return row["corp_cls"]
    except Exception:
        pass
    return "Y"


class FdrPriceSource:
    """`event_study.PriceSource` 구현. **심볼별 광역 캐시.**

    ⚠️ `market_returns` 는 종목을 인자로 받지 않는다(엔진 프로토콜). 그래서 바로 앞
    `daily_returns` 호출에서 본 종목의 시장을 기억해 그 지수를 쓴다. 이벤트 스터디가
    종목→시장 순으로 부르므로 성립한다.

    이벤트가 여러 건이면 이벤트마다 좁은 창을 각각 조회하게 되는데(다보링크 6건 → 12+회),
    심볼별로 **요청 구간의 합집합을 한 번에 받아 재사용**한다. 겹치는 요청은 슬라이스만
    한다 → 회사당 사실상 1~2회 조회로 준다. 수익률은 합집합 위에서 계산해 경계일 손실도 없다.
    """

    available = True

    def __init__(self) -> None:
        self._px: dict = {}       # ticker → (lo_iso, hi_iso, {날짜:종가})
        self._ix: dict = {}       # index  → (lo_iso, hi_iso, {날짜:종가})
        self._last_market = "Y"

    def _ranged(self, store: dict, symbol: str, begin: date, end: date):
        """(합집합 종가 dict, b_iso, e_iso). 캐시가 구간을 덮으면 조회 없이 슬라이스."""
        b, e = begin.isoformat(), end.isoformat()
        lo, hi, closes = store.get(symbol, (None, None, None))
        if lo is not None and lo <= b and hi >= e:
            return closes, b, e
        nb = min(begin, date.fromisoformat(lo)) if lo else begin
        ne = max(end, date.fromisoformat(hi)) if hi else end
        merged = dict(closes) if closes else {}
        df = _closes_ohlcv(symbol, nb, ne)
        if df is not None:
            for d, c in df["Close"].items():
                merged[d.date().isoformat()] = float(c)
        store[symbol] = (nb.isoformat(), ne.isoformat(), merged)
        return merged, b, e

    def daily_returns(self, ticker: str, begin: date, end: date) -> dict[str, float]:
        self._last_market = market_of(ticker)
        merged, b, e = self._ranged(self._px, ticker.zfill(6), begin, end)
        return {d: r for d, r in _to_returns(merged).items() if b <= d <= e}

    def market_returns(self, begin: date, end: date, *, market: str = "") -> dict[str, float]:
        idx = _MARKET_INDEX.get(self._last_market, "KS11")
        merged, b, e = self._ranged(self._ix, idx, begin, end)
        return {d: r for d, r in _to_returns(merged).items() if b <= d <= e}


# --------------------------------------------------------------------- 시장 지수 수익률

_MKT_CACHE: dict = {}


def market_daily_returns(ticker: str, begin: date, end: date) -> dict[str, float]:
    """종목이 속한 시장 지수(KS11/KQ11)의 일간수익률 {날짜: 수익률}. 급변 원인의 시장보정용."""
    idx = _MARKET_INDEX.get(market_of(ticker), "KS11")
    key = (idx, begin.isoformat(), end.isoformat())
    if key not in _MKT_CACHE:
        df = _closes_ohlcv(idx, begin, end)
        closes = ({d.date().isoformat(): float(c) for d, c in df["Close"].items()}
                  if df is not None else {})
        _MKT_CACHE[key] = _to_returns(closes)
    return _MKT_CACHE[key]


# --------------------------------------------------------------------- 대시보드 스냅샷

_SNAP_CACHE: dict = {}


def snapshot(ticker: str, *, days: int = 120) -> dict | None:
    """헤더·차트용 스냅샷. {last, prevClose, changePct, asOf, market, series[{d,c}], hi, lo, volume}.

    `days` 는 **거래일 수** 목표. 달력일로 넉넉히 받아 뒤에서 자른다. 실패하면 None.
    """
    t = ticker.zfill(6)
    ck = (t, days, date.today().isoformat())
    if ck in _SNAP_CACHE:
        return _SNAP_CACHE[ck]

    end = date.today()
    begin = end - timedelta(days=int(days * 1.7) + 14)
    df = _closes_ohlcv(t, begin, end)
    if df is None:
        return None                       # 일시적 실패는 캐시하지 않는다.

    df = df.tail(days)
    series = [{"d": idx.date().isoformat(), "c": round(float(c), 2)}
              for idx, c in df["Close"].items()]
    if len(series) < 2:
        return None

    last = series[-1]["c"]
    prev = series[-2]["c"]
    change_pct = round((last - prev) / prev * 100, 2) if prev else None
    closes = [p["c"] for p in series]
    out = {
        "ticker": t,
        "market": "코스피" if market_of(t) == "Y" else "코스닥",
        "last": last,
        "prevClose": prev,
        "changePct": change_pct,
        "asOf": series[-1]["d"],
        "series": series,
        "hi": round(max(closes), 2),
        "lo": round(min(closes), 2),
        "volume": int(df["Volume"].iloc[-1]) if "Volume" in df else None,
    }
    _SNAP_CACHE[ck] = out
    return out


if __name__ == "__main__":
    src = FdrPriceSource()
    print("삼성전자 스냅샷:", {k: v for k, v in (snapshot("005930") or {}).items() if k != "series"})
    r = src.daily_returns("005930", date(2026, 6, 20), date(2026, 7, 20))
    print("일수익률 일수:", len(r))
    m = src.market_returns(date(2026, 6, 20), date(2026, 7, 20))
    print("시장수익률 일수:", len(m))
