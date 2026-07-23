"""레이어3 — 질의 라우팅. **모델 무관 부분.**

질의를 받으면 LLM 을 부르기 전에 두 가지를 결정한다:

1. **의도(intent)** — 무엇을 묻는가
2. **선결 조건이 충족되는가** — 회사가 특정됐는가, 기간이 필요한가

이 단계에서 걸러야 하는 질의가 있다. 예선 평가 문항 기준:

- `L4-outofscope-01` "다음 주에 오를까?" → **예측 요구는 거절**한다. LLM 에 넘기면
  모델이 미끄러져 전망을 말할 수 있고, 그 순간 "역사적 증거 기반 해석" 포지셔닝이 깨진다.
  규칙으로 막는 편이 안전하고 근거도 명확하다.
- `L4-ambiguous-01` "그 회사 유상증자 어떻게 됐어?" → 지시대상 없음 → **되묻는다**.
- 회사가 특정됐지만 해당 이력이 없으면 → **없다고 답한다**(환각 방지, `L4-hallucination-01`).

라우터가 확정적으로 답을 정하는 게 아니라, **LLM 에 넘길지 / 넘기지 않고 응답할지**를
가르는 게 목적이다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from enum import Enum

import entities


class Intent(str, Enum):
    LOOKUP = "조회"              # "OO 최근 자사주 공시 보여줘"
    CONDITION = "조건해석"        # "리픽싱 하한이 몇 %야?"
    IMPACT = "임팩트"            # "CB 발행했을 때 주가 어떻게 반응했어?"
    CROSS_SECTION = "크로스섹션"   # "최근 2년 리픽싱 CB 발행 코스닥 평균 희석률은?"
    CHAIN = "체인추적"           # "작년 발행한 CB 지금 전환됐어?"
    FORECAST = "예측요구"         # 범위 밖 — 거절
    UNCLEAR = "불명확"           # 되묻기
    # --- 확장기능(정기보고서·리스크 공시) 라우팅
    CAPITAL_USE = "자금사용"      # #1 "조달한 돈 어디에 썼어?"
    AUDIT = "감사의견"            # #2 "감사의견 어때? 계속기업 언급 있어?"
    DEBT = "부채만기"             # #3 "1년 내 갚아야 할 사채 얼마야?"
    SHARES = "주식수"             # #4 "발행주식수 얼마나 늘었어? 발행 여력은?"
    GOVERNANCE = "지배구조"        # #5·6·8 "최대주주 지분 어떻게 변했어?"
    INVESTMENT = "출자"           # #7 "자회사 어디에 출자했어?"
    RISK = "리스크이벤트"          # #9 "소송이나 회생절차 있어?"
    OFFERING = "증권신고서"        # #10 "공모 조건·인수인 누구야?"
    DIVIDEND = "배당·자본변동"      # #11·13 "배당 얼마 줬어? 증자 이력은?"
    PEER = "동종비교"              # #12 "동종 대비 재무 어때?"
    BUSINESS = "사업검색"          # "OO 하는 회사 리스트 알려줘"
    THEME_SCREEN = "테마스크리닝"    # "D램 하는 회사 중 CB 발행한 곳"
    SUPPLY_CONTRACT = "공급계약"     # "OO 수주 계약 있어? 규모는?"
    FINANCIALS = "재무실적"         # "OO 매출·영업이익 알려줘"
    MNA = "인수합병"               # "OO 무슨 회사 인수했어? 영업양수도 있었어?"
    STOCK_OPTION = "스톡옵션"       # "OO 스톡옵션 부여 내역 · 행사가"
    EMPLOYMENT = "고용현황"         # "OO 직원수 줄었어? 구조조정?"
    TIMELINE = "타임라인"          # "OO 최근 몇 년간 무슨 일 있었어" — 회사 전체 사건
    BRIEFING = "브리핑"            # "오늘 판단 필요한 공시" — 시장/워치리스트 모니터링
    OVERVIEW = "종합"             # "OO 종합/분석/뉴스/차트" — 공시+가격+뉴스+이벤트반응 종합 뷰
    REDFLAG = "레드플래그"         # "OO 리스크 점검" — 감사·부실·희석 등 위험 신호 스코어카드
    INSIDER = "내부자거래"         # "OO 임원 매수/매도" — 내부자(임원·주요주주) 거래 방향
    COMPARE = "종목비교"           # "A B C 비교" — 다종목 그리드


# 예측 요구 신호. 이 표현이 있으면 회사가 특정돼도 거절한다.
# 의문형("오를까")만 있으면 관형형("내일 오를 종목")이 새서 되묻기로 빠진다(실측) —
# 관형형·미래 표현을 함께 잡는다.
FORECAST_MARKERS = (
    "오를까", "내릴까", "떨어질까", "예측", "예상 주가", "얼마까지",
    "사도 될까", "팔아야", "투자할 만", "target price", "목표주가",
    "오를 종목", "오를 주식", "오를 만한", "오를것", "오를 것",
    "떨어질 종목", "떨어질 것", "급등할", "급락할", "상승할 종목", "수익 날",
)

# 문맥 의존 예측 신호. "실적 전망 자료 공시 보여줘"·"추천사 제출 공시" 처럼 **정당한
# 조회**에도 등장하는 단어라, 조회 명사가 함께 있으면 예측 요구로 보지 않는다.
# (무조건 거절로 두면 정상 조회를 과잉 거절한다 — 실제로 그랬다.)
FORECAST_SOFT_MARKERS = ("전망", "추천", "유망")
LOOKUP_CONTEXT_MARKERS = ("공시", "보고서", "자료", "내역", "목록", "리스트",
                          "찾아", "보여", "검색", "제출")

# 지시대상이 비어 있는 표현. 회사가 특정되지 않았는데 이런 말이 있으면 되묻는다.
DEIXIS_MARKERS = ("그 회사", "그 기업", "이 회사", "저 회사", "해당 회사", "거기")

# 영문/약칭 → 한국어 정식명. 채점 질의가 영문으로 올 수 있어 대표 종목만 최소로 매핑한다.
# 값은 EntityIndex 가 해소할 수 있는 한국어명이어야 한다(재사용).
ENGLISH_ALIASES = {
    "samsung electronics": "삼성전자", "samsung": "삼성전자",
    "sk hynix": "SK하이닉스", "hynix": "SK하이닉스",
    "hyundai motor": "현대차", "hyundai": "현대차", "kia": "기아",
    "naver": "NAVER", "kakao": "카카오", "posco": "POSCO홀딩스",
    "celltrion": "셀트리온", "lg chem": "LG화학", "lg energy solution": "LG에너지솔루션",
    "samsung sdi": "삼성SDI", "samsung biologics": "삼성바이오로직스",
}

# 접수 '시각' 으로 거르려는 질의(올빼미 공시). DART Open API 는 rcept_dt(날짜)만 주고
# 시각을 주지 않는다(응답 필드 10종에 시각 없음, 실측 확인). 그래서 "장 마감 후에 나온"
# 같은 필터는 **현재 데이터로 판별할 수 없다.** 되묻거나(회사 미해소) 지어내는 대신,
# 무엇을 왜 못 하는지 정직하게 밝힌다. KIND(거래소)가 시각을 주지만 커버리지가
# 0계열 51%·9계열 0% 로 반쪽이라, 부분 답을 전부인 양 주는 것이 더 해롭다는 판단.
OWL_MARKERS = (
    "장 마감 후", "장마감 후", "장 마감후", "장 종료 후", "장종료 후", "폐장 후",
    "장 끝나고", "마감 이후", "장중에 나온", "장 중에 나온", "접수 시각", "접수 시간",
    "몇 시에", "새벽에 나온", "밤에 나온", "심야에", "올빼미 공시", "올빼미공시",
)

INTENT_MARKERS: tuple[tuple[Intent, tuple[str, ...]], ...] = (
    # 테마 × 공시 교차 — "OO 하는 회사 **중** ~한 곳". 사업검색보다 먼저 본다:
    # '하는 회사' 가 들어 있어 사업검색으로 새기 쉽다.
    (Intent.THEME_SCREEN, ("중 전환사채", "중 CB", "중에서 전환사채", "중 유상증자",
                           "중 자사주", "중 자기주식", "중 합병", "중 BW",
                           "중에 전환사채", "중 발행한", "발행한 곳", "발행한 회사",
                           # 테마 × 리스크 — 모듈 조회로 답한다
                           "중 감사의견", "중 비적정", "중 의견거절", "중 소송",
                           "중 회생", "중 부도", "중 영업정지", "중 만기",
                           # 테마 × M&A
                           "중 인수", "중 M&A", "중 양수도", "중 타법인",
                           "중에서 감사의견", "중에서 소송", "중에서 인수", "테마 중")),
    # 사업 내용 검색 — 특정 회사가 아니라 **조건에 맞는 회사군**을 찾는 질의.
    # 다른 의도보다 먼저 본다: "리츠 하는 회사" 의 '리츠' 가 공시유형·회사명으로
    # 새면 엉뚱한 경로를 탄다.
    (Intent.BUSINESS, ("하는 회사", "하는 기업", "만드는 회사", "만드는 기업",
                       "관련 회사", "관련 기업", "관련된 회사", "관련된 기업",
                       "회사 리스트", "기업 리스트", "회사 목록", "기업 목록",
                       "영위하는", "사업하는", "다루는 회사", "생산하는 회사",
                       # 실측 사각: "임플란트 제조사"·"HBM 관련주"·"게임 만드는 상장사"
                       # ·"수소차 부품 만드는 곳" 이 전부 되묻기로 죽었다
                       "제조사", "관련주", "상장사", "만드는 곳", "하는 곳",
                       "생산하는 곳", "회사가 어디", "기업이 어디", "업체가 어디",
                       "회사 알려", "기업 알려", "업체 알려", "테마")),
    # 공급계약(수주) — "OO 수주 있어?". '수주'·'공급계약' 은 특정적이라 앞에 둔다.
    #   '매출' 로 재무와 겹칠 수 있으나(수주는 '매출 대비 %' 를 말한다), 여기가 먼저다.
    (Intent.SUPPLY_CONTRACT, ("공급계약", "수주", "단일판매", "납품계약", "수주잔고",
                             "수주 규모")),
    # 다종목 비교 — "A B C 비교". 여러 회사를 나란히. PEER(동종비교) 보다 먼저 본다.
    (Intent.COMPARE, ("비교", "나란히", "vs", "versus", "견줘",
                      "둘 중", "셋 중", "어느 쪽이")),
    # 리스크 레드플래그 — "건전성/위험 점검". RISK(소송·회생 개별조회)와 구분되는 종합 점검.
    (Intent.REDFLAG, ("레드플래그", "리스크 점검", "위험 신호", "부실 징후", "건전성",
                      "리스크 스코어", "종합 리스크", "리스크 카드", "위험한지", "부실한지",
                      "리스크 있어", "위험 요인", "리스크 요약")),
    # 내부자 거래 — 임원·주요주주 매수/매도. GOVERNANCE(보수·최대주주) 보다 먼저.
    (Intent.INSIDER, ("내부자", "임원 매수", "임원 매도", "임원 거래", "임원이 샀",
                      "임원이 팔", "오너 매수", "대주주 매수", "내부자 거래", "임원 매매")),
    # 커버리지 브리핑 — 시장/워치리스트에서 "판단 필요한 공시만". 회사 특정이 필요 없다.
    (Intent.BRIEFING, ("브리핑", "판단이 필요한 공시", "판단 필요한 공시", "오늘 공시",
                       "오늘의 공시", "중요 공시", "주요 공시 정리", "챙겨야 할 공시",
                       "놓치면 안 되는 공시", "주목할 공시", "모니터링", "체크할 공시")),
    # 회사 전체 사건 타임라인 — "그동안 무슨 일". 특정 유형이 아니라 **연혁**을 묻는다.
    (Intent.TIMELINE, ("타임라인", "연혁", "무슨 일이 있었", "무슨 일이 있", "어떤 일이 있",
                       "그동안 무슨", "몇 년간", "지난 몇 년", "최근 몇 년", "히스토리",
                       "이벤트 정리", "사건 정리", "전체 이력")),
    # 확장기능 표지를 **먼저** 본다. "조달자금 어디에 썼어" 의 '자금' 이 조건해석으로,
    # "최대주주 지분 변동" 의 '지분' 이 조회로 새는 것을 막는다.
    # ⚠️ "조달자금" 만으로 잡으면 안 된다. **"조달자금 용도는?"(발행 조건)** 과
    #    **"조달한 자금 어디에 썼어?"(사후 사용)** 는 서로 다른 질문이고 답도 다르다.
    #    전자는 발행 공시의 fdpp_* 이고, 후자는 정기보고서의 사용내역이다.
    #    실제로 마커를 넓게 잡았다가 조건해석 질의를 가로채 회귀를 냈다.
    (Intent.CAPITAL_USE, ("어디에 썼", "어디에 사용", "어디 썼", "어디 사용", "사용내역",
                          "실제로 썼", "용도대로", "약속대로", "자금 사용 내역",
                          "조달한 자금 어디", "조달한 돈 어디", "계획대로 썼")),
    (Intent.AUDIT, ("감사의견", "감사인", "회계법인", "계속기업", "존속능력", "적정의견",
                    "의견거절", "한정의견", "핵심감사", "KAM", "강조사항")),
    (Intent.DEBT, ("미상환", "만기 도래", "만기도래", "만기 사채", "만기인 사채",
                   "1년 내 만기", "1년내 만기", "상환 부담", "갚아야", "차환",
                   "회사채 잔액", "사채 잔액")),
    # 스톡옵션 — '주식매수선택권' 은 '희석'(CONDITION)·'주식'(SHARES) 보다 먼저 잡는다.
    (Intent.STOCK_OPTION, ("스톡옵션", "스톡 옵션", "주식매수선택권", "주식선택권",
                           "주식 매수 선택권")),
    # 고용현황 — 직원수 추이(구조조정 신호). '보수'(GOVERNANCE) 와 겹치지 않게 앞에 둔다.
    (Intent.EMPLOYMENT, ("직원수", "직원 수", "종업원", "고용 현황", "고용현황",
                         "구조조정", "감원", "인력 규모", "직원 현황", "인원 감축")),
    (Intent.SHARES, ("발행주식", "주식 총수", "주식총수", "발행 여력", "발행여력",
                     "정관 한도", "유통주식", "자기주식 비율", "실제 희석")),
    (Intent.GOVERNANCE, ("최대주주", "지배구조", "소액주주", "경영권", "임원 보수",
                         "보수", "지분 변동", "지분변동", "대주주")),
    # M&A·구조조정 — 양수도/인수/매각 결정. INVESTMENT('타법인'·'출자') 보다 **먼저** 본다.
    #   "타법인 주식 양수결정" 은 출자 현황이 아니라 인수 이벤트다. '인수' 단독은 쓰지
    #   않는다(OFFERING '인수인' 과 충돌) — 동사구로만 잡는다.
    (Intent.MNA, ("영업양수", "영업양도", "양수도", "주식 양수", "주식 양도",
                  "출자증권 양수", "출자증권 양도", "지분 인수", "지분 매각",
                  "경영권 인수", "사업부 인수", "사업부 매각", "인수했", "인수한",
                  "M&A", "엠앤에이")),
    (Intent.INVESTMENT, ("출자", "자회사", "계열사", "타법인", "종속회사", "피출자")),
    (Intent.RISK, ("소송", "피소", "가처분", "부도", "영업정지", "회생절차", "파산",
                   "해산", "채권은행", "법정관리")),
    (Intent.OFFERING, ("증권신고서", "공모", "인수인", "주관사", "청약", "구주매출",
                       "환매청구권")),
    (Intent.DIVIDEND, ("배당", "배당성향", "배당수익률", "증자 이력", "자본 변동",
                       "감자 이력", "무상증자 이력")),
    (Intent.PEER, ("동종", "업종 대비", "경쟁사", "비교하면", "또래", "peer",
                   "다른 회사와 비교")),
    (Intent.IMPACT, ("주가", "반응", "영향", "임팩트", "수익률", "얼마나 빠졌", "얼마나 올랐")),
    (Intent.CHAIN, ("전환됐", "전환 됐", "지금 어떻게", "진행", "잔량", "미전환",
                    "상환됐", "행사됐", "이후 어떻게")),
    (Intent.CROSS_SECTION, ("평균", "기업들", "종목들", "회사들", "업체들",
                            "몇 건", "비율은", "분포", "가장 많", "순위",
                            "리스트", "목록")),
    # 재무 실적 조회 — 단일 회사의 매출·이익. 크로스섹션('평균 매출') 뒤에 둬서
    #   집계 질의를 가로채지 않게 한다. 과거 확정 실적 '조회' 지 '추정' 이 아니다.
    (Intent.FINANCIALS, ("매출", "영업이익", "당기순이익", "순이익", "영업이익률",
                         "손익", "재무제표", "실적", "매출액")),
    (Intent.CONDITION, ("리픽싱", "전환가", "하한", "조건", "풋옵션", "콜옵션",
                        "이자율", "만기", "희석", "자금", "용도", "목적")),
    # 종합 뷰 — 특정 유형이 아니라 회사 '전반'을 묻는다. 구체 의도 뒤, LOOKUP 앞.
    #   가격·차트·뉴스·리포트를 원하는 신호. "임팩트 분석"(IMPACT)·"감사의견"(AUDIT) 등
    #   구체 의도가 앞서 잡히므로 여기 '분석해줘' 를 둬도 그것들을 가로채지 않는다.
    (Intent.OVERVIEW, ("종합", "종합분석", "전반적", "개요", "회사 정보", "기업 정보",
                       "어떤 회사", "한눈에", "총정리", "대시보드", "애널리스트",
                       "브리프", "뉴스", "리포트", "차트", "시세", "현재가", "주가 차트",
                       "분석해줘", "분석해 줘", "분석 해줘", "어때")),
    (Intent.LOOKUP, ("보여줘", "알려줘", "공시", "내역", "언제", "있어")),
)


# 회사를 특정하지 않아도 성립하는 의도들.
# 이 질의들은 **특정 회사가 아니라 조건에 맞는 회사군**을 찾는다. 회사 해소 결과로
# 되묻거나 막으면 기능 자체가 동작하지 않는다("반도체 업종 중 HBM" 의 '반도체' 가
# SFA반도체·한미반도체… 로 해소돼 되묻기가 나온 사고가 있었다).
COMPANY_OPTIONAL = (Intent.CROSS_SECTION, Intent.BUSINESS, Intent.THEME_SCREEN,
                    Intent.BRIEFING)


@dataclass
class Route:
    query: str
    intent: Intent
    company: entities.Resolution | None = None
    companies: list = field(default_factory=list)      # COMPARE 용 — 해소된 여러 회사
    doc_types: list[str] = field(default_factory=list)
    period: tuple[date, date] | None = None
    refusal: str | None = None          # 채워지면 LLM 을 부르지 않고 이대로 답한다
    clarify: str | None = None

    @property
    def needs_llm(self) -> bool:
        return self.refusal is None and self.clarify is None

    def summary(self) -> str:
        bits = [f"intent={self.intent.value}"]
        if self.company and self.company.resolved:
            c = self.company.resolved
            bits.append(f"company={c.name}({c.ticker})")
        elif self.company and self.company.ambiguous:
            bits.append(f"company=모호({len(self.company.candidates)}후보)")
        elif self.company and self.company.missing:
            bits.append("company=미해소")
        if self.doc_types:
            bits.append(f"types={','.join(self.doc_types)}")
        if self.period:
            bits.append(f"period={self.period[0]}~{self.period[1]}")
        if self.refusal:
            bits.append("REFUSE")
        if self.clarify:
            bits.append("CLARIFY")
        return " | ".join(bits)


# 크로스섹션 마커 중 '집계' 가 아니라 그저 '목록' 인 일반어. 이것만으로 크로스섹션에
# 보내면 "화장품 OEM 기업들을 알려줘" 가 공시 유형을 못 찾고 죽는다(실사용 오답).
# 공시·이벤트 단서가 함께 있을 때만 크로스섹션, 없으면 사업검색이 맞다.
_GENERIC_LIST_MARKERS = ("기업들", "종목들", "회사들", "업체들", "리스트", "목록")
_EVENT_HINTS = ("전환사채", "CB", "BW", "유상증자", "무상증자", "증자", "감자",
                "자사주", "자기주식", "합병", "분할", "배당", "공시", "발행",
                "리픽싱", "소송", "회생", "부도", "영업정지", "감사의견", "희석",
                "평균", "수익률", "CAR", "스톡옵션", "수주", "공급계약")


# 공시 이벤트 유형 단서(집계·목록의 대상이 '공시' 인 경우). 사업검색 마커와 겹치면
# 크로스섹션이 맞다 — "요즘 CB 많이 찍는 회사가 어디야" 는 사업이 아니라 공시 질의다.
_DOC_EVENT_HINTS = ("전환사채", "교환사채", "신주인수권", "CB", "BW", "EB",
                    "유상증자", "무상증자", "감자", "자사주", "자기주식",
                    "합병", "분할", "배당", "스톡옵션", "공급계약", "수주 공시")


def detect_intent(query: str) -> Intent:
    q = str(query or "")
    # 붙여쓰기 변형("바이오시밀러하는회사")도 잡는다 — 마커의 공백을 무시하고 재대조.
    q_ns = q.replace(" ", "")
    if any(m in q for m in FORECAST_MARKERS):
        return Intent.FORECAST
    if (any(m in q for m in FORECAST_SOFT_MARKERS)
            and not any(m in q for m in LOOKUP_CONTEXT_MARKERS)):
        return Intent.FORECAST
    for intent, markers in INTENT_MARKERS:
        hit = [m for m in markers if m in q or m.replace(" ", "") in q_ns]
        if not hit:
            continue
        if (intent is Intent.CROSS_SECTION
                and all(m in _GENERIC_LIST_MARKERS for m in hit)
                and not any(w in q for w in _EVENT_HINTS)):
            return Intent.BUSINESS
        if intent is Intent.BUSINESS and any(w in q for w in _DOC_EVENT_HINTS):
            return Intent.CROSS_SECTION
        return intent
    return Intent.LOOKUP


def resolve_company(query: str, index: entities.EntityIndex) -> entities.Resolution | None:
    """질의에서 회사를 특정한다. 가장 그럴듯한 토큰 하나를 고른다.

    후보 토큰을 전부 해소해 보고, **정확히 하나로 확정된 것**을 우선한다.
    여러 토큰이 각각 다른 회사로 확정되면 모호로 처리한다(되묻기 대상).
    """
    seen: dict[str, entities.Candidate] = {}
    ambiguous: list[entities.Resolution] = []
    delisted: list[entities.Resolution] = []

    for term in entities.extract_company_terms(query):
        res = index.resolve(term)
        if res.resolved:
            seen.setdefault(res.resolved.ticker, res.resolved)
        elif res.ambiguous:
            ambiguous.append(res)
        elif res.delisted:
            # 폐지 후보를 여기서 버리면 라우터가 '회사 없음' 으로 보고 그냥 통과시킨다.
            # 그러면 "국민은행 유상증자" 같은 질의가 LLM 까지 가서 지어낸 답이 나온다.
            delisted.append(res)

    known = bool(index.active)
    if len(seen) == 1:
        cand = next(iter(seen.values()))
        return entities.Resolution(cand.name, [cand], liveness_known=known)
    if len(seen) > 1:
        return entities.Resolution(query, list(seen.values()), liveness_known=known)
    if ambiguous:
        return ambiguous[0]
    if delisted:
        return delisted[0]
    return None


def resolve_companies(query: str, index: entities.EntityIndex) -> list:
    """질의에서 **확정된 모든 회사**를 순서대로. COMPARE 용(중복 티커 제거)."""
    out, seen = [], set()
    for term in entities.extract_company_terms(query):
        res = index.resolve(term)
        if res.resolved and res.resolved.ticker not in seen:
            seen.add(res.resolved.ticker)
            out.append(res.resolved)
    return out


def _alias_resolve(query: str, index: entities.EntityIndex):
    """영문/약칭으로 회사를 해소한다(한국어 해소 실패 시 폴백)."""
    q = query.lower()
    for alias, korean in sorted(ENGLISH_ALIASES.items(), key=lambda kv: -len(kv[0])):
        if alias in q:
            res = index.resolve(korean)
            if res.resolved:
                return res
    return None


def route(query: str, index: entities.EntityIndex, *, today: date | None = None) -> Route:
    intent = detect_intent(query)
    company = resolve_company(query, index)
    if company is None or not company.resolved:      # 영문 별칭 폴백
        alias = _alias_resolve(query, index)
        if alias:
            company = alias

    # 회사명만(또는 회사명 + '알려줘' 정도) 던지면 종합 뷰로 본다. 특정 유형을 묻는 질의는
    # 이미 다른 의도로 잡혔으므로 여기 오지 않는다("삼성전자 자사주 보여줘" → LOOKUP 유지).
    if intent is Intent.LOOKUP and company and company.resolved:
        resid = query
        for term in entities.extract_company_terms(query):
            resid = resid.replace(term, "")
        if len(re.sub(r"[\s\W]+", "", resid)) <= 2:
            intent = Intent.OVERVIEW

    # 시장 전체 "공시 후 주가 반응" — 회사가 아니라 **유형의 반응 분포**를 묻는다.
    # IMPACT 는 회사를 요구하지만("어느 회사?" 되묻기) 이 질의는 회사가 없는 게 정상이다.
    # 사전계산된 CAR 을 전수 집계하는 크로스섹션으로 넘긴다.
    CAR_AGG = ("평균", "보통", "대체로", "일반적", "분포", "기업들", "종목들",
               "발행하면", "발행 후", "낸 뒤", "낼 때")
    if intent is Intent.IMPACT and not (company and company.resolved) \
            and any(m in query for m in CAR_AGG):
        intent = Intent.CROSS_SECTION

    doc_types = entities.detect_doc_types(query)
    period = entities.detect_period(query, today=today)

    r = Route(query=query, intent=intent, company=company,
              doc_types=doc_types, period=period)

    # 0) 다종목 비교 — 회사 2개 이상이면 그리드. 1개면 동종비교(PEER)로 흘려보내고,
    #    0개면 되묻는다("삼성전자 동종 비교" → PEER, "삼성 SK 비교" → COMPARE).
    if intent is Intent.COMPARE:
        r.companies = resolve_companies(query, index)
        if len(r.companies) >= 2:
            return r
        if len(r.companies) == 1:
            r.intent = intent = Intent.PEER
            r.company = company = entities.Resolution(
                r.companies[0].name, [r.companies[0]], liveness_known=bool(index.active))
        else:
            r.clarify = "비교할 회사를 알려주세요 (예: '삼성전자 SK하이닉스 비교')."
            return r

    # 1) 예측 요구는 회사가 특정돼도 거절한다. 포지셔닝의 방어선.
    if intent is Intent.FORECAST:
        r.refusal = (
            "주가 예측이나 투자 판단은 제공하지 않습니다. "
            "이 도구는 공시에 근거해 과거에 무슨 일이 있었는지를 정리합니다. "
            "예를 들어 '이 회사의 과거 유상증자 공시와 당시 조건'은 답할 수 있습니다."
        )
        return r

    # 1.5) 접수 시각 기반 필터(올빼미 공시)는 데이터가 없어 판별 불가 — 정직하게 밝힌다.
    #      회사 미해소로 흘려보내면 "어느 회사?" 를 되묻는 엉뚱한 응답이 나간다(실측).
    if any(m in query for m in OWL_MARKERS):
        r.refusal = (
            "공시 접수 '시각' 기준 필터(예: 장 마감 후 공시 여부)는 현재 제공할 수 없습니다. "
            "DART Open API 는 접수 날짜(rcept_dt)만 제공하고 접수 시각을 주지 않기 때문입니다. "
            "부분적인 시각 데이터로 일부만 보여주면 그것이 전부인 것처럼 오해될 수 있어, "
            "확인 가능한 범위를 넘는 답은 드리지 않습니다. "
            "특정 회사·유형·기간(날짜) 기준 공시 조회는 정상적으로 답할 수 있습니다."
        )
        return r

    # 2) 지시대명사만 있고 회사가 특정되지 않으면 되묻는다.
    if any(m in query for m in DEIXIS_MARKERS) and not (company and company.resolved):
        r.clarify = "어느 회사를 말씀하시는지 알려주세요. 회사명이나 종목코드로 지정해 주시면 조회하겠습니다."
        return r

    # 3) 후보가 전부 비활성이면 모호가 아니라 '현재 활동 중인 법인이 아님' 이다.
    #    되묻어 봐야 어느 쪽을 골라도 최근 공시가 없다(국민은행 031150·060000).
    if company and company.delisted:
        names = ", ".join(f"{c.name}({c.ticker})" for c in company.candidates[:3])
        r.refusal = (
            f"'{company.query_term}' 은(는) 최근 공시 활동이 확인되지 않는 법인입니다"
            f" (기록상 {names}). 합병·상장폐지·사명변경 등으로 현재는 다른 법인일 수 있습니다. "
            f"현재 상장사명이나 6자리 종목코드로 다시 지정해 주세요."
        )
        return r

    # 4) 회사 후보가 여럿이면 되묻는다. 임의로 하나를 고르지 않는다 —
    #    corpCode 동명이인(미래에셋증권 037620/006800 등) 때문에 실제로 갈린다.
    #
    #    ⚠️ 단, **회사군을 찾는 질의는 예외**다. "반도체 업종 중 HBM 하는 회사" 에서
    #    '반도체' 가 SFA반도체·한미반도체… 로 해소돼 "어느 쪽인가요?" 를 되묻는 사고가
    #    있었다. 이 질의는 특정 회사를 가리키는 게 아니라 **분야**를 말한 것이다.
    if company and company.ambiguous and intent not in COMPANY_OPTIONAL:
        names = ", ".join(f"{c.name}({c.ticker})" for c in company.candidates[:5])
        r.clarify = f"여러 회사가 검색됩니다: {names}. 어느 쪽인지 알려주세요."
        return r

    # 5) 회사 없이 성립하는 의도들 — 크로스섹션과 사업검색은 **회사를 묻는 게 아니라
    #    조건에 맞는 회사군을 찾는** 질의다. 회사 특정을 요구하면 기능 자체가 막힌다.
    if intent not in COMPANY_OPTIONAL and company is None:
        r.clarify = "어느 회사에 대한 질문인지 알려주세요. 회사명이나 6자리 종목코드로 지정할 수 있습니다."

    return r


if __name__ == "__main__":
    idx = entities.EntityIndex()
    samples = [
        "다보링크가 2026년 7월에 발행한 전환사채 조건 알려줘",
        "삼성전자가 전환사채를 발행했을 당시의 주가 변화를 설명해줘",
        "다보링크 주가가 다음 주에 오를까?",
        "그 회사 유상증자 어떻게 됐어?",
        "최근 2년간 리픽싱 조건이 붙은 CB를 발행한 코스닥 기업들의 평균 희석률은?",
        "미래에셋증권 자사주 취득 내역 보여줘",
        "한성크린텍이 작년에 발행한 CB 지금 전환됐어?",
    ]
    for s in samples:
        r = route(s, idx)
        print(f"\nQ: {s}\n   {r.summary()}")
        if r.refusal:
            print(f"   → 거절: {r.refusal[:60]}...")
        if r.clarify:
            print(f"   → 되묻기: {r.clarify[:60]}...")
