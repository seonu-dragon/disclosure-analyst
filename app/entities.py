"""레이어3 전처리 — 기업·공시유형·기간 해소. **모델 무관, LLM 불필요.**

질의를 LLM 에 넘기기 전에 결정적으로 풀 수 있는 것은 여기서 푼다. 이유가 셋 있다:

1. **정확도** — "삼성전자" → 005930 은 추론할 문제가 아니라 조회할 문제다. LLM 에 맡기면
   틀릴 수 있고, 틀렸을 때 왜 틀렸는지 알 수 없다.
2. **비용·지연** — 평가 서버 지연 예산을 여기서 아낀다.
3. **모호성 처리** — 후보가 여럿이면 되묻고, 없으면 없다고 답해야 한다. 이 판정을
   규칙으로 내려야 근거를 댈 수 있다(평가 문항 `L4-ambiguous-01`).

## corpCode 의 함정 (실측)

`corpCode.xml` 은 **과거 법인명을 그대로 들고 있다.** 3,977개 중 32개 이름이 중복이다:

    미래에셋증권 → ['037620', '006800']
    국민은행     → ['031150', '060000']
    우리금융지주  → ['053000', '316140']

상장폐지·사명변경된 옛 법인이 같은 이름으로 남아 있어서다. 이름만 보고 첫 번째를 집으면
엉뚱한 종목으로 조회한다. → **최근 공시 활동을 생존 신호로 써서** 활성 법인을 우선한다.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

import config

# --------------------------------------------------------------------- 정규화

# 법인 접두·접미어. "주식회사 삼성전자" / "삼성전자(주)" / "㈜삼성전자" 를 같게 본다.
RE_CORP_AFFIX = re.compile(r"(주식회사|\(주\)|㈜|주\)|Co\.,?\s*Ltd\.?|Inc\.?)", re.I)
RE_NON_WORD = re.compile(r"[\s\-_·,.]+")


def normalize_name(name: str) -> str:
    s = RE_CORP_AFFIX.sub("", str(name or ""))
    s = RE_NON_WORD.sub("", s)
    return s.strip().lower()


# 흔히 쓰는 약칭. 사용자가 실제로 치는 말이라 사전으로 둔다.
# (LLM 에 맡기면 "삼전" 을 다른 회사로 붙이는 사고가 난다.)
ALIASES = {
    "삼전": "005930", "삼성전자": "005930",
    "하닉": "000660", "sk하이닉스": "000660",
    "네이버": "035420", "naver": "035420",
    "카톡": "035720", "카카오": "035720",
    "엘지엔솔": "373220", "lg에너지솔루션": "373220",
    "현차": "005380", "현대차": "005380",
    "기아차": "000270",
    "셀트": "068270", "셀트리온": "068270",
    "포스코": "005490",
}

# 영문 등록명의 한글 발음 표기 — DART 등록명이 "POSCO홀딩스"·"LG화학"·"SK하이닉스"라서
# 사용자가 치는 "포스코홀딩스"·"엘지화학"·"에스케이하이닉스"가 통째로 해소 실패했다
# (실측 2026-07-23: 4개사 전부 미해소). 접두를 영문으로 치환해 재조회한다.
KOR_PREFIX_TO_ENG = (
    ("에스케이", "sk"), ("엘지", "lg"), ("포스코", "posco"), ("케이티앤지", "kt&g"),
    ("케이티", "kt"), ("지에스", "gs"), ("씨제이", "cj"), ("케이비", "kb"),
    ("엔에이치", "nh"), ("디비", "db"), ("에이치디", "hd"), ("엘에스", "ls"),
    ("엘엑스", "lx"), ("오씨아이", "oci"), ("에이치엘", "hl"), ("디엘", "dl"),
    ("비지에프", "bgf"), ("에이치엠엠", "hmm"), ("에스오일", "s-oil"),
    ("아이비케이", "ibk"), ("제이비", "jb"), ("비엔케이", "bnk"), ("디지비", "dgb"),
)


# --------------------------------------------------------------------- 공시유형

# 사용자 표현 → 공시 제목에서 찾을 키워드. 한 유형이 여러 제목으로 나타난다.
DOC_TYPE_SYNONYMS = {
    "전환사채": ("전환사채", "CB", "컨버터블", "전환사채권발행결정"),
    "신주인수권부사채": ("신주인수권부사채", "BW", "워런트"),
    "교환사채": ("교환사채", "EB"),
    "유상증자": ("유상증자", "유증", "증자"),
    "무상증자": ("무상증자", "무증"),
    "자기주식": ("자기주식", "자사주", "자기주식취득", "자사주 매입"),
    "합병": ("합병", "인수합병", "M&A"),
    "분할": ("분할", "인적분할", "물적분할"),
    "감자": ("감자", "자본감소"),
    "배당": ("배당", "현금배당", "주식배당"),
    "소송": ("소송", "송사", "제소", "피소"),
    "공급계약": ("공급계약", "수주", "단일판매"),
    "실적": ("실적", "잠정실적", "영업실적", "어닝"),
    "감사보고서": ("감사보고서", "감사의견", "적정의견", "의견거절"),
    "대량보유": ("대량보유", "5%룰", "지분공시"),
    "전환청구": ("전환청구", "전환권 행사", "전환됐"),
    "전환가액조정": ("전환가액", "리픽싱", "전환가 조정"),
}

# 질의어 → 유형. 긴 표현이 먼저 걸리도록 길이 역순으로 훑는다
# ("전환사채" 가 "사채" 보다 먼저 맞아야 한다).
_SYNONYM_INDEX: list[tuple[str, str]] = sorted(
    ((syn.lower(), kind) for kind, syns in DOC_TYPE_SYNONYMS.items() for syn in syns),
    key=lambda x: -len(x[0]),
)


def detect_doc_types(query: str) -> list[str]:
    """질의에서 공시유형을 뽑는다. 중복 없이 등장 순서 유지."""
    q = str(query or "").lower()
    out: list[str] = []
    for syn, kind in _SYNONYM_INDEX:
        if syn in q and kind not in out:
            out.append(kind)
    return out


# --------------------------------------------------------------------- 기간

RE_YEAR = re.compile(r"(20\d{2})\s*년")
RE_YEAR_MONTH = re.compile(r"(20\d{2})\s*년\s*(\d{1,2})\s*월")
RE_RECENT_N = re.compile(r"(?:최근|지난)\s*(\d+)\s*(년|개월|달|주|일)")
UNIT_DAYS = {"년": 365, "개월": 30, "달": 30, "주": 7, "일": 1}


def detect_period(query: str, *, today: date | None = None) -> tuple[date, date] | None:
    """'최근 2년', '2024년' 같은 기간 표현 → (시작, 끝). 없으면 None."""
    today = today or date.today()
    q = str(query or "")

    m = RE_RECENT_N.search(q)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        return today - timedelta(days=n * UNIT_DAYS[unit]), today

    # '2026년 7월' 은 연도만 보면 12개월로 뭉개진다 — 월이 있으면 그 달로 좁힌다.
    m = RE_YEAR_MONTH.search(q)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            last = (date(y + (mo == 12), (mo % 12) + 1, 1) - timedelta(days=1)).day
            return date(y, mo, 1), date(y, mo, last)

    m = RE_YEAR.search(q)
    if m:
        y = int(m.group(1))
        return date(y, 1, 1), date(y, 12, 31)

    if "올해" in q:
        return date(today.year, 1, 1), today
    if "작년" in q or "지난해" in q:
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    return None


# --------------------------------------------------------------------- 기업 해소

@dataclass
class Candidate:
    ticker: str
    name: str
    active: bool = False


@dataclass
class Resolution:
    """해소 결과. **모호와 부재를 구분해서 담는다** — 응답 태도가 달라야 한다."""
    query_term: str
    candidates: list[Candidate] = field(default_factory=list)
    # 생존 데이터(active_tickers.json)가 있었는가. 없으면 active=False 는 '비활성' 이 아니라
    # '모름' 이다 — 이걸 구분하지 않으면 필터가 꺼진 환경에서 전 종목을 폐지로 오판한다.
    liveness_known: bool = True

    @property
    def resolved(self) -> Candidate | None:
        return self.candidates[0] if len(self.candidates) == 1 else None

    @property
    def ambiguous(self) -> bool:
        if len(self.candidates) <= 1:
            return False
        if not self.liveness_known:
            return True              # 생존을 모르면 고르지 말고 되묻는다
        return any(c.active for c in self.candidates)

    @property
    def missing(self) -> bool:
        return not self.candidates

    @property
    def delisted(self) -> bool:
        """후보는 있는데 **전부 비활성**. 모호와는 다른 상태다.

        국민은행(031150·060000)처럼 합병·폐지된 법인이 corpCode 에 이름으로 남은 경우다.
        이걸 '모호' 로 처리하면 "둘 중 어느 쪽인가요?" 라고 되묻게 되는데, 사용자가 뭘
        고르든 최근 공시는 없다. 정직한 답은 "현재 활동 중인 법인이 아니다" 쪽이다.
        """
        if not self.liveness_known:
            return False             # 모르면 폐지라고 단정하지 않는다
        return bool(self.candidates) and not any(c.active for c in self.candidates)


class EntityIndex:
    """기업명 색인. corpCode 캐시 + 최근 공시 활동(생존 신호)."""

    def __init__(self, names: dict[str, str] | None = None,
                 active: set[str] | None = None):
        self.names = names if names is not None else self._load_names()
        self.active = active if active is not None else self._load_active()
        self._by_norm: dict[str, list[str]] = {}
        for ticker, name in self.names.items():
            self._by_norm.setdefault(normalize_name(name), []).append(ticker)

    @property
    def _liveness_known(self) -> bool:
        """생존 데이터를 실제로 갖고 있는가. 비어 있으면 판단을 유보해야 한다."""
        return bool(self.active)

    @staticmethod
    def _load_names() -> dict[str, str]:
        path = config.CACHE_DIR / "corp_names.json"
        if not path.exists():
            raise SystemExit(
                "[entities] corp_names.json 이 없다. DartClient().corp_map() 을 한 번 돌릴 것."
            )
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _load_active() -> set[str]:
        """최근 공시를 낸 종목 = 활성. 없으면 빈 집합(그러면 생존 필터가 꺼진다)."""
        path = config.CACHE_DIR / "active_tickers.json"
        if path.exists():
            return set(json.loads(path.read_text(encoding="utf-8")))
        return set()

    def _rank(self, tickers: list[str], term: str) -> list[Candidate]:
        cands = [Candidate(t, self.names.get(t, ""), t in self.active) for t in tickers]
        # 활성 법인을 앞으로. 동명이인 32건이 전부 '폐지 법인 vs 현존 법인' 구도다.
        cands.sort(key=lambda c: (not c.active, c.ticker))
        live = [c for c in cands if c.active]
        # 활성이 정확히 하나면 그것으로 확정한다. 나머지는 옛 법인이다.
        return live if len(live) == 1 else cands

    def resolve(self, term: str, *, fuzzy: bool = True) -> Resolution:
        raw = str(term or "").strip()
        norm = normalize_name(raw)
        if not norm:
            return Resolution(raw, liveness_known=self._liveness_known)

        # 1) 약칭 사전
        if norm in ALIASES:
            t = ALIASES[norm]
            return Resolution(raw, [Candidate(t, self.names.get(t, raw), t in self.active)],
                              liveness_known=self._liveness_known)

        # 2) 6자리 종목코드를 직접 친 경우
        if re.fullmatch(r"\d{6}", raw):
            return Resolution(raw, [Candidate(raw, self.names.get(raw, ""), raw in self.active)],
                              liveness_known=self._liveness_known)

        # 3) 정확 일치(정규화 후)
        if norm in self._by_norm:
            return Resolution(raw, self._rank(self._by_norm[norm], raw),
                              liveness_known=self._liveness_known)

        # 3.5) 한글 발음 표기 → 영문 등록명 접두 치환 ("포스코홀딩스" → "posco홀딩스").
        #      영문 접두도 정규화(소문자·특수문자 제거: S-OIL → soil)해 키 형식을 맞춘다.
        for kor, eng in KOR_PREFIX_TO_ENG:
            if norm.startswith(kor):
                alt = normalize_name(eng) + norm[len(kor):]
                if alt in self._by_norm:
                    return Resolution(raw, self._rank(self._by_norm[alt], raw),
                                      liveness_known=self._liveness_known)

        # 4) 부분 일치 — 활성 법인만 대상으로 한다. 폐지 법인까지 넣으면 후보가 폭발한다.
        if fuzzy and len(norm) >= MIN_FUZZY_LEN and norm not in STOPWORDS:
            hits = [t for n, ts in self._by_norm.items() if norm in n
                    for t in ts if (not self.active or t in self.active)]
            if hits:
                return Resolution(raw, self._rank(hits, raw)[:5],
                                  liveness_known=self._liveness_known)

        return Resolution(raw, liveness_known=self._liveness_known)

    # ------------------------------------------------------------------ 갱신
    def rebuild_active(self, days: int = 90) -> set[str]:
        """최근 공시를 낸 종목을 모아 활성 집합을 다시 만든다."""
        from dart_client import DartClient

        client = DartClient()
        end = date.today()
        rows, _ = client.list_disclosures(end - timedelta(days=days), end)
        active = {r["ticker"] for r in rows if r["ticker"] and r["ticker"] != "000000"}
        path = config.CACHE_DIR / "active_tickers.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sorted(active), ensure_ascii=False), encoding="utf-8")
        self.active = active
        return active


# 질의에 흔히 섞이는 말. 회사명 후보에서 뺀다.
# 이걸 안 걸면 "주가", "유상증자", "어떻게" 가 부분일치로 엉뚱한 법인을 물어온다
# (3,977개 중에는 별별 이름이 다 있다).
STOPWORDS = {
    "주가", "주식", "공시", "내역", "조건", "발행", "당시", "지금", "최근", "지난",
    "어떻게", "얼마나", "무엇", "언제", "누가", "어디", "왜", "설명", "알려줘",
    "보여줘", "찾아줘", "정리", "분석", "비교", "평균", "기업", "회사", "종목",
    "코스닥", "코스피", "시장", "이번", "다음", "이후", "이전", "관련", "사항",
    "변화", "반응", "영향", "결과", "현재", "기준", "경우", "가능", "여부",
}
# 공시유형 동의어도 회사명이 될 수 없다.
STOPWORDS |= {s.lower() for syns in DOC_TYPE_SYNONYMS.values() for s in syns}

MIN_FUZZY_LEN = 3          # 2글자 부분일치는 오검출이 너무 많다


def extract_company_terms(query: str) -> list[str]:
    """질의에서 기업명 후보 토큰을 뽑는다.

    조사·서술어를 떼는 정도의 얕은 처리다. 정밀 추출은 LLM 몫이고, 여기서는
    **확실히 회사명인 것만** 건져 결정적으로 해소하는 게 목적이다.
    """
    q = str(query or "")
    # 종목코드 직접 표기
    codes = re.findall(r"\b\d{6}\b", q)
    # 한글/영문 덩어리에서 조사 제거
    tokens = re.findall(r"[가-힣A-Za-z][가-힣A-Za-z0-9&]*", q)
    PARTICLES = ("가", "이", "은", "는", "을", "를", "의", "에", "와", "과", "도", "만")
    cleaned: list[str] = []
    for t in tokens:
        if len(t) < 2:
            continue
        variants = [t]
        for p in PARTICLES:
            if t.endswith(p) and len(t) > 2:
                variants.append(t[:-len(p)])
                break
        for v in variants:
            if v.lower() in STOPWORDS:
                continue
            if v not in cleaned:
                cleaned.append(v)
    return codes + cleaned
