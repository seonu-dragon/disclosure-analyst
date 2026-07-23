"""사업 개요 인덱스 — "이런 사업을 하는 회사 찾아줘" 에 답한다.

## 무엇을 푸는가

DART 는 **회사 단위 검색만** 된다. "D랩 하는 회사", "고체 전해질 만드는 회사",
"리츠 중 물류센터 비중 높은 곳" 같은 질문은 사업보고서를 하나씩 열어봐야 답이 나온다.
신규 커버리지 개시·테마 발굴에서 애널리스트가 실제로 하는 노동이다.

`company.json` 은 **업종코드(KSIC)만** 준다 — 264(전자부품) 같은 코드로는
"D랩" 을 찾을 수 없다. 실제 사업 설명은 **정기보고서의 「II. 사업의 내용」** 에 있다.

## 왜 인덱스가 필요한가

사업보고서 원문은 한 건이 **17만 자**다. 질의할 때마다 2,600개를 훑을 수 없다.
개요 섹션만 잘라 미리 쌓는다(전체 450MB → 개요만 약 8MB).

    법인 2,633개 · 수집 약 11분 · 저장 약 8MB

## 검색 방식과 한계

**1차는 키워드 검색이다.** 형태소 분석기 없이 부분 문자열 + 동의어 확장으로 시작한다.
- 장점: 의존성 0, 결정적, 근거(매칭된 문장)를 그대로 인용할 수 있다
- 한계: "이차전지" 와 "배터리" 를 같은 것으로 보려면 사전이 필요하다

**의미 검색(임베딩)은 규정상 자유롭게 쓸 수 있다**(대회는 생성 모델만 HCX 로 제한).
다만 키워드로 충분한지 먼저 재보고 붙인다 — 임베딩을 얹으면 "왜 이 회사가 나왔나" 를
설명하기 어려워지고, 그건 이 프로젝트가 지키려는 검증 가능성과 상충한다.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import config
import document
from dart_client import DartClient

DB_PATH = config.DATA_DIR / "business.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS business (
    corp_code  TEXT PRIMARY KEY,
    ticker     TEXT,
    company    TEXT NOT NULL,
    rcept_no   TEXT NOT NULL,
    file_date  TEXT,
    induty     TEXT,
    overview   TEXT NOT NULL,      -- 사업의 개요(잘라낸 본문)
    chars      INTEGER
);
CREATE INDEX IF NOT EXISTS ix_biz_ticker ON business(ticker);
CREATE TABLE IF NOT EXISTS build_log (
    corp_code TEXT PRIMARY KEY,
    status    TEXT,
    updated_at TEXT
);
"""

# 「사업의 내용」 진입점. 회사마다 표기가 흔들려 여러 앵커를 둔다.
# **구체적인 것부터** 나열한다. 넓은 앵커('사업의 내용')를 먼저 두면 목차를 집는다.
SECTION_ANCHORS = (
    "1. 사업의 개요", "가. 사업의 개요", "사업의 개요",
    "가. 업계의 현황",
    "II. 사업의 내용", "Ⅱ. 사업의 내용", "2. 사업의 내용", "사업의 내용",
)
# 개요가 끝나고 다음 장으로 넘어가는 지점.
SECTION_END = re.compile(
    r"(III\.\s*재무|Ⅲ\.\s*재무|3\.\s*재무에 관한 사항|재무제표\s*등|"
    r"IV\.\s*이사의|Ⅳ\.\s*이사의)")

MAX_OVERVIEW_CHARS = 6000


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def extract_overview(plain: str) -> str:
    """사업보고서 원문 → 「사업의 내용」 개요 부분.

    ⚠️ 앵커를 **목차가 먼저 잡는다.** 'II. 사업의 내용' 은 문서 앞쪽 목차에도 나오므로
    그걸 집으면 본문이 아니라 목차 뒤 잡다한 절이 걸린다(BYC 사례: 상장일·특례상장
    안내가 사업 설명 자리에 들어왔다).

    → **가장 구체적인 앵커('1. 사업의 개요')를 먼저** 찾고, 없을 때만 넓은 앵커로
      내려간다. 또한 같은 앵커가 여러 번 나오면 **가장 긴 본문이 이어지는 위치**를 고른다.
    """
    start = -1
    for anchor in SECTION_ANCHORS:
        positions = [m.start() for m in re.finditer(re.escape(anchor), plain)]
        if not positions:
            continue
        # 목차의 항목은 뒤에 본문이 거의 없다 — 뒤따르는 분량이 가장 큰 위치를 쓴다.
        start = max(positions, key=lambda i: min(len(plain) - i, 60000))
        break
    if start < 0:
        return ""

    tail = plain[start:start + 60000]
    end = SECTION_END.search(tail)
    if end:
        tail = tail[:end.start()]

    # 이미지 파일명·표 잔해가 많아 노이즈를 줄인다.
    tail = re.sub(r"\S+\.(jpg|jpeg|png|gif)\b", " ", tail, flags=re.I)
    tail = re.sub(r"\s+", " ", tail).strip()
    return tail[:MAX_OVERVIEW_CHARS]


def build(*, limit: int | None = None, force: bool = False,
          conn: sqlite3.Connection | None = None,
          client: DartClient | None = None, verbose: bool = True) -> dict:
    """인덱스의 사업보고서를 훑어 개요를 쌓는다. **증분** — 이미 받은 법인은 건너뛴다."""
    import index_store

    conn = conn or connect()
    client = client or DartClient()
    src = index_store.connect()

    rows = src.execute(
        "SELECT corp_code, ticker, company, rcept_no, file_date FROM disclosures "
        "WHERE title LIKE '%사업보고서%' AND title NOT LIKE '%정정%' "
        "GROUP BY corp_code HAVING MAX(file_date) ORDER BY company"
    ).fetchall()

    done = {r["corp_code"] for r in conn.execute("SELECT corp_code FROM build_log")}
    stats = {"대상": len(rows), "신규": 0, "건너뜀": 0, "개요없음": 0, "실패": 0}

    for i, r in enumerate(rows):
        if limit and stats["신규"] >= limit:
            break
        if not force and r["corp_code"] in done:
            stats["건너뜀"] += 1
            continue
        try:
            plain = document.fetch_plain(r["rcept_no"])
            overview = extract_overview(plain)
        except Exception:
            stats["실패"] += 1
            conn.execute("INSERT OR REPLACE INTO build_log VALUES (?,?,datetime('now'))",
                         (r["corp_code"], "fetch_error"))
            conn.commit()
            continue

        if not overview:
            stats["개요없음"] += 1
            conn.execute("INSERT OR REPLACE INTO build_log VALUES (?,?,datetime('now'))",
                         (r["corp_code"], "no_section"))
            conn.commit()
            continue

        conn.execute(
            "INSERT OR REPLACE INTO business "
            "(corp_code,ticker,company,rcept_no,file_date,induty,overview,chars) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (r["corp_code"], r["ticker"], r["company"], r["rcept_no"],
             r["file_date"], "", overview, len(overview)))
        conn.execute("INSERT OR REPLACE INTO build_log VALUES (?,?,datetime('now'))",
                     (r["corp_code"], "ok"))
        conn.commit()
        stats["신규"] += 1
        if verbose and stats["신규"] % 50 == 0:
            print(f"  {stats['신규']}건 ({r['company']})")

    return stats


# KSIC 중분류(상위 2자리) → 이름. 검색 필터·집계에 쓴다.
# ⚠️ `induty_code` 는 **자릿수가 제각각**이다(실측: 3자리 19 / 4자리 4 / 5자리 37).
#    그대로 비교하면 같은 업종이 다른 값으로 갈린다 — 상위 2자리로 정규화한다.
KSIC_MAJOR = {
    "10": "식료품", "11": "음료", "13": "섬유", "14": "의복", "17": "펄프·종이",
    "20": "화학", "21": "의약품", "22": "고무·플라스틱", "23": "비금속광물",
    "24": "1차금속", "25": "금속가공", "26": "전자부품·컴퓨터·통신장비",
    "27": "의료·정밀·광학기기", "28": "전기장비", "29": "기타 기계·장비",
    "30": "자동차·트레일러", "31": "기타 운송장비", "32": "가구·기타제조",
    "35": "전기·가스", "41": "종합건설", "42": "전문직별 공사",
    "45": "자동차 판매", "46": "도매·상품중개", "47": "소매",
    "49": "육상운송", "58": "출판", "59": "영상·오디오",
    "61": "통신", "62": "소프트웨어·정보서비스", "63": "정보서비스",
    "64": "금융업", "65": "보험·연금", "66": "금융지원서비스",
    "68": "부동산", "70": "연구개발", "71": "전문서비스", "72": "건축·엔지니어링",
    "73": "기타 전문·과학·기술", "76": "임대업",
    # 실측에서 미매핑으로 잡힌 중분류를 보강했다(빈도순).
    "60": "방송업", "91": "스포츠·오락", "75": "사업지원서비스",
    "50": "수상운송", "19": "코크스·석유정제", "01": "농업",
    "18": "인쇄·기록매체복제", "15": "가죽·가방·신발", "85": "교육서비스",
    "90": "창작·예술·여가", "33": "기타 제품 제조", "12": "담배",
    "16": "목재·나무제품", "34": "산업용 기계 수리", "36": "수도업",
    "37": "하수·폐기물처리", "38": "폐기물 수집·처리", "39": "환경 정화·복원",
    "51": "항공운송", "52": "창고·운송관련서비스", "55": "숙박업",
    "56": "음식점·주점", "69": "수의업", "74": "사업시설관리",
    "78": "고용알선·인력공급", "86": "보건업", "87": "사회복지서비스",
}


def industry_major(code: str | None) -> str:
    """업종코드 → 중분류 2자리. 자릿수 혼재를 흡수한다."""
    c = "".join(ch for ch in str(code or "") if ch.isdigit())
    return c[:2] if len(c) >= 2 else ""


def industry_name(code: str | None) -> str:
    return KSIC_MAJOR.get(industry_major(code), "")


def fill_industry(*, limit: int | None = None, conn: sqlite3.Connection | None = None,
                  client=None, verbose: bool = True) -> dict:
    """business 테이블에 업종코드를 채운다. 증분(이미 채워진 행은 건너뜀)."""
    from dart_client import DartClient

    conn = conn or connect()
    client = client or DartClient()
    rows = conn.execute(
        "SELECT corp_code, ticker, company FROM business "
        "WHERE induty IS NULL OR induty=''").fetchall()
    stats = {"대상": len(rows), "채움": 0, "실패": 0}

    for r in rows:
        if limit and stats["채움"] >= limit:
            break
        try:
            d = client.get("company.json", {"corp_code": r["corp_code"]})
            code = str(d.get("induty_code") or "").strip()
        except Exception:
            stats["실패"] += 1
            continue
        if not code:
            stats["실패"] += 1
            continue
        conn.execute("UPDATE business SET induty=? WHERE corp_code=?",
                     (code, r["corp_code"]))
        conn.commit()
        stats["채움"] += 1
        if verbose and stats["채움"] % 200 == 0:
            print(f"  {stats['채움']}건")
    return stats


def coverage(conn: sqlite3.Connection | None = None) -> dict:
    conn = conn or connect()
    n = conn.execute("SELECT COUNT(*) c FROM business").fetchone()["c"]
    ch = conn.execute("SELECT COALESCE(SUM(chars),0) c FROM business").fetchone()["c"]
    log = dict(conn.execute(
        "SELECT status, COUNT(*) FROM build_log GROUP BY status").fetchall())
    return {"수록 법인": n, "총 글자": ch, "상태": log}


# --------------------------------------------------------------------- 검색

# 표현이 갈리는 것들. 사용자가 쓰는 말과 공시가 쓰는 말이 다르다.
SYNONYMS: dict[str, tuple[str, ...]] = {
    # ★ 표기 갈림의 대표 사례. 같은 것을 묻는데 검색어에 따라 **다른 회사**가 나온다:
    #   'D램' → 4건 / 'DRAM' → 4건(겹치는 건 1곳뿐) / '디램' → 1건
    #   사전 없이는 사용자가 어떻게 쓰느냐에 따라 결과가 달라진다.
    "D램": ("D램", "DRAM", "디램", "D-RAM", "디렘"),
    "낸드": ("낸드", "NAND", "낸드플래시", "NAND Flash"),
    "메모리반도체": ("메모리반도체", "메모리 반도체", "D램", "DRAM", "낸드", "NAND"),
    "이차전지": ("이차전지", "2차전지", "배터리", "리튬이온"),
    "전고체": ("전고체", "고체 전해질", "고체전해질"),
    "반도체": ("반도체", "웨이퍼", "파운드리", "半導體"),
    "바이오시밀러": ("바이오시밀러", "바이오 시밀러", "biosimilar"),
    "신약": ("신약", "임상", "파이프라인", "후보물질"),
    "리츠": ("리츠", "REITs", "부동산투자회사"),
    "방산": ("방산", "방위산업", "국방", "무기체계", "K-방산"),
    "로봇": ("로봇", "로보틱스", "협동로봇", "휴머노이드"),
    "우주": ("우주", "위성", "발사체"),

    # --- 아래는 **공시 실측 빈도를 보고** 넣은 그룹이다(괄호 안은 등장 법인 수).
    #     추측으로 넣으면 검색되지 않는 표기를 사전에 쌓게 된다.
    "HBM": ("HBM", "고대역폭"),                                    # 24 / 16
    # ⚠️ 회사들은 상위 개념보다 **소재명**을 쓴다:
    #    '전력반도체'(16)·'전력 반도체'(8) < SiC(87)·GaN(116).
    #    상위어만 사전에 두면 정작 대부분을 놓친다.
    "전력반도체": ("전력반도체", "전력 반도체", "SiC", "실리콘카바이드",
                "GaN", "질화갈륨"),
    "CXL": ("CXL", "컴퓨트익스프레스링크"),                          # 4
    "비만치료제": ("비만치료제", "비만 치료제", "GLP-1", "위고비"),      # 11/10/7/1
    "전력기기": ("전력기기", "변압기", "초고압", "송배전"),             # 15/25/16/13
    "원전": ("원전", "원자력", "SMR", "소형모듈원자로"),               # 43/63/13
    "수소": ("수소", "연료전지", "그린수소", "수전해"),                # 146/66/2/7
    "AI반도체": ("AI반도체", "NPU", "뉴로모픽"),                     # 6/24/2
}


@dataclass
class BusinessHit:
    ticker: str
    company: str
    rcept_no: str
    file_date: str
    matched_terms: list[str] = field(default_factory=list)
    snippets: list[str] = field(default_factory=list)
    score: float = 0.0
    induty: str = ""

    @property
    def industry(self) -> str:
        return industry_name(self.induty)

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    def line(self) -> str:
        head = f"{self.company}({self.ticker})  적합도 {self.score:.2f}"
        if self.industry:
            head += f"  · {self.industry}"
        if self.matched_terms:
            head += f"  [{', '.join(self.matched_terms)}]"
        out = [head]
        for s in self.snippets[:2]:
            out.append(f"      …{s}…")
        out.append(f"      {self.url}")
        return "\n".join(out)


# 질의에서 걷어낼 말들. "위성 만드는 회사 리스트 알려줘" → "위성"
_QUERY_NOISE = (
    "하는 회사", "하는 기업", "만드는 회사", "만드는 기업", "생산하는 회사",
    "다루는 회사", "관련 회사", "관련 기업", "영위하는 회사", "영위하는 기업",
    "회사 리스트", "기업 리스트", "회사 목록", "기업 목록", "리스트", "목록",
    "알려줘", "알려주세요", "보여줘", "보여주세요", "찾아줘", "찾아주세요",
    "뭐야", "어디야", "있어", "궁금해", "테마",
    "회사들", "기업들", "종목들", "업체들",
    "회사", "기업", "종목", "업체",
)

# 토큰 끝의 조사·복수 접미. **명사 끝 글자와 겹치는 조사(이·가·의·과·로 등)는 뺐다** —
# '디스플레이'→'디스플레' 처럼 검색어 자체를 훼손한다. 여기 있는 것만 안전하게 뗀다.
_JOSA_SUFFIXES = ("들을", "들이", "들은", "들의", "에서", "으로",
                  "을", "를", "은", "는", "도", "만", "들")

# 노이즈 제거 후 남는 순수 조사 파편 — "생산하는 회사(들을)" 에서 명사부만 지워지면
# "들을" 이 토큰으로 남아 검색어를 오염시킨다. 토큰 전체가 이것이면 버린다.
_JOSA_RESIDUE = {"들", "들을", "들이", "들은", "들의", "을", "를", "은", "는",
                 "이", "가", "의", "에", "와", "과", "도", "만", "로", "등", "등등"}


def query_term(query: str) -> str:
    """자연어 질의 → 검색어.

    "D랩 회사 리스트 알려줘" → "D랩"
    "반도체 업종 중 HBM 하는 회사" → "HBM"   (업종은 필터로 따로 처리)

    조사·요청 표현을 걷어내는 얕은 처리다. **정밀 추출은 LLM 몫**이지만, 그 전에
    규칙으로 되는 만큼은 해둔다(LLM 이 죽어도 이 기능이 살아야 한다).
    """
    t = str(query or "").strip()
    # ⚠️ 업종 표현은 **필터로 따로 쓰이므로 검색어에서 걷어내야** 한다.
    #    안 걷어내면 "반도체 업종 중 HBM" 이 통째로 검색어가 되어 0건이 난다.
    t = re.sub(r"[가-힣A-Za-z·]+\s*(업종|산업)\s*(중에서|중에|중)?", " ", t)
    # ⚠️ **긴 표현부터** 지운다. "하는 회사" 가 "생산하는 회사들" 보다 먼저 걸리면
    #    "생산"·"들" 이 파편으로 남아 검색어를 오염시킨다
    #    (실측: "D램을 생산하는 회사들을 알려줘" → 'D램을 생산 들을 .' → 0건 오답).
    for noise in sorted(_QUERY_NOISE, key=len, reverse=True):
        t = t.replace(noise, " ")
    # 토큰별 구두점·조사 정리 — 문자열 끝 한 번으로는 중간 토큰("D램을")을 못 지운다.
    toks = []
    for tok in t.split():
        tok = tok.strip(".,!?~·'\"()[]")
        if tok in _JOSA_RESIDUE:
            continue
        for suf in _JOSA_SUFFIXES:
            if tok.endswith(suf) and len(tok) - len(suf) >= 2:
                tok = tok[: -len(suf)]
                break
        if tok:
            toks.append(tok)
    return " ".join(toks).strip()


def expand_terms(query: str, *, max_rounds: int = 3) -> list[str]:
    """질의어 → 검색어 목록(동의어 확장).

    ⚠️ **확장은 추이적이어야 한다.** 한 번만 훑으면 비대칭이 생긴다:

        'D램'  → D램 그룹 + (D램이 메모리반도체 그룹에도 있으므로) 메모리반도체 그룹
        '디램' → D램 그룹만 (메모리반도체 그룹의 어느 표기와도 안 맞음)

    같은 것을 묻는데 표기에 따라 결과가 갈렸다(교집합 2개). 새로 들어온 표기로 다시
    한 번 훑어 **고정점에 도달할 때까지** 확장한다.
    """
    q = query.strip()
    terms: list[str] = [q]

    for _ in range(max_rounds):
        before = len(terms)
        for key, syns in SYNONYMS.items():
            group = (key,) + tuple(syns)
            # ⚠️ **부분일치로 그룹을 편입하면 안 된다.** 'D램' → '메모리반도체' 그룹까지는
            #    맞지만, 그 다음 라운드에서 '메모리반도체' 가 '반도체' 와 부분일치해
            #    반도체 그룹 전체로 번졌다. 그 결과 **'반도체' 만 언급한 바이오 회사가
            #    D램 테마 1위**로 올라왔다(에이프로젠바이오로직스).
            #    편입 조건은 **정확 일치**로 제한한다.
            if any(t == g for t in terms for g in group):
                terms.extend(group)
        terms = list(dict.fromkeys(terms))
        if len(terms) == before:
            break                      # 더 늘지 않으면 고정점

    return [t for t in terms if len(t) >= 2]


def detect_industry(query: str) -> str | None:
    """질의에서 업종을 읽어낸다. "반도체 업종 중 ~" → 중분류 '26'.

    ⚠️ **업종 필터를 기본으로 켜면 안 된다.** KSIC 분류와 사용자의 산업 인식이 어긋난다.

    실측(HBM 테마 상위 30개사 업종 분포):

        기타 기계·장비(29)            11개사  ← 네오셈·와이씨·넥스틴·AP시스템
        전자부품·컴퓨터·통신장비(26)     8개사
        도매·상품중개(46)              1개사

    **반도체 장비 회사는 KSIC 상 '기타 기계·장비'(29)** 다. 사용자가 "반도체 업종" 이라
    하면 26 을 떠올리지만, HBM 관련 상위 회사 대부분이 29 에 있다. 필터를 걸면
    **가장 관련 깊은 회사들이 통째로 빠진다.**

    → 그래서 이 함수는 **질의에 '업종'·'산업' 이라는 말이 명시됐을 때만** 값을 돌려준다.
      기본 동작은 필터가 아니라 **분포 표시**다(어느 업종에 몰렸는지가 정보다).
    """
    q = str(query or "")
    if "업종" not in q and "산업" not in q:
        return None
    # 이름이 긴 것부터 맞춰야 '금융업' 이 '금융지원서비스' 를 가리지 않는다.
    for major, name in sorted(KSIC_MAJOR.items(), key=lambda kv: -len(kv[1])):
        if name in q:
            return major
    # 흔한 별칭
    ALIAS = {"반도체": "26", "제약": "21", "바이오": "21", "건설": "41",
             "화학": "20", "자동차": "30", "조선": "31", "금융": "64",
             "소프트웨어": "62", "게임": "58", "유통": "47"}
    for word, major in ALIAS.items():
        if word in q:
            return major
    return None


def search(query: str, *, limit: int = 20, conn: sqlite3.Connection | None = None,
           snippet_chars: int = 90, industry: str | None = None) -> list[BusinessHit]:
    """사업 개요 키워드 검색.

    **근거(매칭 문장)를 함께 돌려준다** — "왜 이 회사가 나왔는지" 를 사용자가 확인할 수
    없으면 목록은 신뢰할 수 없다.
    """
    conn = conn or connect()
    terms = expand_terms(query)
    if not terms:
        return []

    like = " OR ".join("overview LIKE ?" for _ in terms)
    args = [f"%{t}%" for t in terms]
    sql = (f"SELECT ticker, company, rcept_no, file_date, overview, induty "
           f"FROM business WHERE ({like})")
    if industry:
        # ⚠️ 업종코드는 자릿수가 제각각(3~5)이라 **앞 2자리 접두**로 걸러야 한다.
        #    완전일치로 비교하면 같은 업종이 코드 길이에 따라 갈린다.
        sql += " AND substr(induty,1,2)=?"
        args = args + [industry]
    rows = conn.execute(sql, args).fetchall()

    hits: list[BusinessHit] = []
    for r in rows:
        text = r["overview"]
        matched, snippets, count = [], [], 0
        for t in terms:
            n = text.count(t)
            if not n:
                continue
            count += n
            matched.append(t)
            if len(snippets) < 3:
                i = text.find(t)
                snippets.append(text[max(0, i - snippet_chars // 2):
                                     i + snippet_chars].strip())
        if not matched:
            continue
        # 등장 횟수를 길이로 정규화 — 긴 보고서가 무조건 이기지 않게.
        score = count / max(len(text), 1) * 1000
        hits.append(BusinessHit(
            ticker=r["ticker"], company=r["company"], rcept_no=r["rcept_no"],
            file_date=r["file_date"], matched_terms=matched[:4],
            snippets=snippets, score=round(score, 3),
            induty=r["induty"] if "induty" in r.keys() else ""))

    hits.sort(key=lambda h: -h.score)
    return hits[:limit]


def render(query: str, hits: list[BusinessHit], *, total_indexed: int = 0,
           industry: str | None = None, excluded: int = 0,
           detail_top: int = 15) -> str:
    """검색 결과 렌더. **전수를 보여준다** — 상위는 근거 문장까지, 나머지는 이름 목록.

    상위 N만 보여주고 침묵하면 "그게 전부" 로 읽힌다(부분 커버리지의 함정).
    'OO 하는 회사 다 알려줘' 는 목록 질의이므로 매칭 전체를 낸다.
    """
    lines = [f"[사업 개요 검색] '{query}' — {len(hits)}개사"]
    if industry:
        lines.append(f"  업종 필터: {KSIC_MAJOR.get(industry, industry)}")
        if excluded:
            # 조용히 빼면 사용자는 놓친 걸 모른다. KSIC 분류가 산업 인식과 어긋나는
            # 경우가 많아(반도체 장비 = '기타 기계·장비') 배제 규모를 반드시 알린다.
            lines.append(f"  ※ 업종이 다른 {excluded}개사가 제외됐습니다. "
                         f"KSIC 분류는 통념과 다를 수 있습니다"
                         f"(예: 반도체 장비 → '기타 기계·장비'). "
                         f"필터 없이 다시 보려면 '업종' 없이 질문해 주세요.")
    if total_indexed:
        lines.append(f"  (수록 법인 {total_indexed:,}개의 최신 사업보고서 기준)")
    if not hits:
        lines.append("  일치하는 회사를 찾지 못했습니다. "
                     "다른 표현으로 다시 시도해 보세요(예: 제품명·기술명).")
        return "\n".join(lines)
    lines.append("")
    for h in hits[:detail_top]:
        lines.append("  " + h.line())
    rest = hits[detail_top:]
    if rest:
        lines.append("")
        lines.append(f"  [그 외 {len(rest)}개사 — 언급 빈도순, 전수]")
        row: list[str] = []
        for h in rest:
            row.append(f"{h.company}({h.ticker})")
            if len(row) == 5:
                lines.append("    " + " · ".join(row))
                row = []
        if row:
            lines.append("    " + " · ".join(row))
    # 업종 분포 — 테마가 어느 산업에 몰려 있는지가 그 자체로 정보다.
    dist: dict[str, int] = {}
    for h in hits:
        if h.industry:
            dist[h.industry] = dist.get(h.industry, 0) + 1
    if len(dist) > 1:
        top = sorted(dist.items(), key=lambda kv: -kv[1])[:5]
        lines.insert(1, "  업종 분포: "
                     + ", ".join(f"{k} {v}개사" for k, v in top))

    lines.append("")
    lines.append("※ 사업보고서 「사업의 내용」 본문 키워드 검색 결과입니다. "
                 "표현이 다르면 누락될 수 있고, 단순 언급만으로도 포함될 수 있으니 "
                 "인용된 문장으로 확인해 주세요.")
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("query", nargs="*")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    if args.status:
        for k, v in coverage().items():
            print(f"  {k}: {v}")
    elif args.build:
        t = time.monotonic()
        print(build(limit=args.limit))
        print(f"  소요 {int(time.monotonic() - t)}초")
        for k, v in coverage().items():
            print(f"  {k}: {v}")
    else:
        q = " ".join(args.query) or "리츠"
        cov = coverage()
        print(render(q, search(q), total_indexed=cov["수록 법인"]))
